"""Pin the course registration POST latency fix.

Prod VictoriaLogs showed ``POST /courses/register/<slug>/`` at p95 ~2s
(p50 434ms): the form's MX check did a synchronous DNS lookup with a
3-second timeout on every new-visitor submit, and the view resolved the
hosting family (one LIKE scan plus per-family reads) twice per POST on
top of an un-joined campaign fetch.

These tests pin the fix while preserving behavior (consent, validation,
throttling, idempotency, mail):
* MX verdicts are cached per process and the DNS bound is short;
* a slow nameserver delays one submit per TTL window, not every submit;
* warm member and new-visitor POSTs stay within a query budget and keep
  their mail, idempotency and approval semantics.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import dns.resolver
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.email_validation import (
    DNS_LOOKUP_TIMEOUT_SECONDS,
    clear_mx_cache,
    domain_has_mx,
)
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.services.registration_contacts import HANDLER as CONTACTS_HANDLER
from courses.services.registration_flow import REGISTRATION_CREATED_HANDLER


def _fake_mx(host="mx.example.net.", preference=10):
    return [SimpleNamespace(exchange=host, preference=preference)]


class MxCacheTests(TestCase):
    def setUp(self):
        clear_mx_cache()
        self.addCleanup(clear_mx_cache)

    def test_dns_bound_is_short(self):
        self.assertLessEqual(DNS_LOOKUP_TIMEOUT_SECONDS, 1.5)

    def test_second_lookup_for_same_domain_hits_cache(self):
        calls = []

        def _fake(domain):
            calls.append(domain)
            return _fake_mx()

        with patch("courses.email_validation._mx_records_for_domain", side_effect=_fake):
            self.assertTrue(domain_has_mx("Example.COM "))
            self.assertTrue(domain_has_mx("example.com"))
        self.assertEqual(calls, ["example.com"])

    def test_slow_nameserver_delays_one_submit_per_window(self):
        calls = []

        def _slow(domain):
            calls.append(domain)
            raise dns.resolver.LifetimeTimeout()

        with patch("courses.email_validation._mx_records_for_domain", side_effect=_slow):
            self.assertIsNone(domain_has_mx("slow-only.example"))
            self.assertIsNone(domain_has_mx("slow-only.example"))
        self.assertEqual(calls, ["slow-only.example"])

    def test_rejects_still_reject_and_allow_still_allows(self):
        with patch(
            "courses.email_validation._mx_records_for_domain",
            side_effect=dns.resolver.NXDOMAIN(),
        ):
            self.assertFalse(domain_has_mx("gone-nowhere.example"))
        clear_mx_cache()
        with patch(
            "courses.email_validation._mx_records_for_domain",
            side_effect=Exception("dns down"),
        ):
            self.assertIsNone(domain_has_mx("flaky-new.example"))


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationPostBudgetTests(TestCase):
    def setUp(self):
        clear_mx_cache()
        self.addCleanup(clear_mx_cache)
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=_fake_mx(),
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.family = Course.objects.create(slug="latfix-zoomcamp", title="Latfix Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="latfix-zoomcamp-2027",
            title="Latfix Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="latfix-zoomcamp",
            title="Latfix Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        self.page = reverse("course_family", args=[self.family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])

    def _member(self, email="latfix@example.com"):
        from allauth.account.models import EmailAddress

        account = User.objects.create_user(
            username=email, email=email, password="pw", newsletter_subscribed=True
        )
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
        LearnerProfile.objects.update_or_create(
            user=account,
            defaults={
                "certificate_name": "Latfix Member",
                "country": "Canada",
                "region": "North America",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                "profile_confirmed_at": timezone.now() - timedelta(days=1),
            },
        )
        return account

    def _relay(self):
        return {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}

    def _run(self, intent):
        """Run a durable intent as the Relay callback would, its own commits included."""

        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            JobIntent.objects.filter(pk=intent.pk).update(status=JobIntent.Status.PENDING)
            run_intent(intent.pk, worker_id="test")

    def test_warm_member_post_stays_within_budget_and_sends_confirmation(self):
        account = self._member()
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            client = Client()
            client.force_login(account)
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        # Mail context, delivery row and the contacts intent left the request
        # (intake 488a5ac3): it writes one durable intent with the row.
        # The token rides in the INSERT and the profile read by the form is
        # reused, so the row is one INSERT with no follow-up UPDATE or second
        # profile SELECT (intake 488a5ac3).
        self.assertLessEqual(len(ctx), 23, msg=f"Expected <= 23 queries, got {len(ctx)}")
        sqls = [q["sql"] for q in ctx.captured_queries]
        self.assertFalse([q for q in sqls if q.startswith('UPDATE "courses_courseregistration"')])
        self.assertEqual(
            len([q for q in sqls if q.startswith("SELECT") and '"courses_learnerprofile"' in q]),
            1,
        )
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.email_confirmation_resend_count, 1)
        self.assertIsNotNone(registration.email_confirmation_sent_at)
        self.assertEqual(registration.user, account)
        self.assertFalse(registration.email_confirmed)
        self.assertTrue(registration.email_confirmation_token)
        created = JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER)
        self.assertEqual(
            created.payload, {"registration_id": registration.pk, "kind": "confirmation"}
        )
        self.assertFalse(EmailDelivery.objects.exists())
        # The job sends the same confirmation email and queues the push.
        self._run(created)
        self._run(created)  # a Relay retry sends nothing twice
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="course-registration-confirmation",
                recipient_email="latfix@example.com",
            ).count(),
            1,
        )
        self.assertEqual(JobIntent.objects.filter(handler=CONTACTS_HANDLER).count(), 1)
        # Idempotent repeat: no duplicate, cheap.
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with CaptureQueriesContext(connection) as repeat_ctx:
                repeat = client.post(self.action, {"page": self.page})
        self.assertEqual(repeat.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertLess(len(repeat_ctx), len(ctx))

    def test_warm_new_visitor_post_stays_within_budget_and_keeps_pending(self):
        from courses.models.pending_registration import PendingCourseRegistration

        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = Client().post(
                    self.action,
                    {
                        "page": self.page,
                        "email": "latfix-new@example.com",
                        "name": "Latfix New",
                        "country": "Germany",
                        "role": CourseRegistration.Role.DATA_ENGINEER,
                        "accepted_newsletter": "on",
                    },
                )
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(ctx), 35, msg=f"Expected <= 35 queries, got {len(ctx)}")
        self.assertTrue(
            PendingCourseRegistration.objects.filter(
                email_normalized="latfix-new@example.com"
            ).exists()
        )
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registration-pending",
                recipient_email="latfix-new@example.com",
            ).exists()
        )

    def test_application_campaign_still_waits_for_approval(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        account = self._member(email="latfix-app@example.com")
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            client = Client()
            client.force_login(account)
            with self.captureOnCommitCallbacks(execute=True):
                response = client.post(
                    self.action,
                    {
                        "page": self.page,
                        "experience": "Five years of Python.",
                        "motivation": "Build agents.",
                        "accepted_nebius_sharing": "on",
                    },
                )
        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self._run(JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER))
        delivery = EmailDelivery.objects.get(template_key="course-registration-confirmation")
        self.assertTrue(delivery.context_data.get("requires_approval"))
        registration.refresh_from_db()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)

    def test_failed_intent_write_falls_back_to_after_commit_send(self):
        account = self._member(email="latfix-fallback@example.com")
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch(
                "community_base.jobs.dispatch_after_commit",
                side_effect=RuntimeError("queue down"),
            ),
        ):
            client = Client()
            client.force_login(account)
            with (
                self.assertLogs("courses.services.registration_flow", level="ERROR"),
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertFalse(JobIntent.objects.filter(handler=REGISTRATION_CREATED_HANDLER).exists())
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registration-confirmation",
                recipient_email="latfix-fallback@example.com",
            ).exists()
        )

    def test_job_skips_confirmation_once_confirmed_and_missing_rows(self):
        from courses.services.registration_flow import run_registration_created

        account = self._member(email="latfix-confirmed@example.com")
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=account,
            email=account.email,
            email_normalized=account.email,
            email_confirmed=True,
        )
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(run_registration_created(registration.pk, "confirmation"), "sent")
            missing = registration.pk + 999
            self.assertEqual(run_registration_created(missing, "registered"), "skipped")
            with self.assertRaises(ValueError):
                run_registration_created(registration.pk, "other")
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertEqual(JobIntent.objects.filter(handler=CONTACTS_HANDLER).count(), 1)

    def test_member_post_reads_only_configuration_through_the_replica(self):
        """Campaign/family reads use the standby; the viewer's rows stay on the primary."""

        from contextlib import contextmanager

        from core import db_router

        inside: list[str] = []
        real = db_router.replica_reads

        @contextmanager
        def spy():
            with real(), CaptureQueriesContext(connection) as block:
                yield
            inside.extend(q["sql"] for q in block.captured_queries)

        account = self._member(email="latfix-replica@example.com")
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("courses.views.registration.replica_reads", spy),
        ):
            client = Client()
            client.force_login(account)
            with self.captureOnCommitCallbacks(execute=True):
                response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertTrue(inside)
        allowed = ('"courses_registrationcampaign"', '"courses_course"', '"courses_course_family"')
        for sql in inside:
            self.assertTrue(sql.startswith("SELECT"), sql)
            self.assertFalse(
                any(
                    table in sql
                    for table in (
                        '"courses_courseregistration"',
                        '"courses_learnerprofile"',
                        '"django_session"',
                        '"accounts_user"',
                    )
                ),
                sql,
            )
            self.assertTrue(any(table in sql for table in allowed), sql)

    def test_member_post_logs_its_phases_without_identifying_data(self):
        account = self._member(email="latfix-phases@example.com")
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            client = Client()
            client.force_login(account)
            with (
                self.assertLogs("accounts.signin_phases", level="INFO") as logs,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(logs.records), 1)
        message = logs.records[0].getMessage()
        self.assertTrue(
            message.startswith(
                "registration_phases route=/courses/register/<slug:campaign_slug>/ "
                "method=POST status=302 "
            ),
            message,
        )
        for name in ("total_ms=", "db_ms=", "db_n=", "replica_n=", "commit_ms=", "other_ms="):
            self.assertIn(name, message)
        for secret in ("latfix-phases", "example.com", self.campaign.slug, str(account.pk)):
            self.assertNotIn(secret, message.replace("<slug:campaign_slug>", ""))
