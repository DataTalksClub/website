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
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    EmailVerification,
    RegistrationCampaign,
)
from courses.models.learner_profile import LearnerProfile
from courses.services.registration_contacts import HANDLER as CONTACTS_HANDLER
from courses.services.registration_flow import REGISTRATION_CREATED_HANDLER
from onboarding.tests.helpers import answered_member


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
class _RegistrationPostCase(TestCase):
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


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationPostBudgetTests(_RegistrationPostCase):
    def _post_once_to_warm_the_campaign_cache(self, account):
        """A first POST fills the shared campaign cache; its row is removed."""

        other = Client()
        other.force_login(answered_member(account))
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertEqual(other.post(self.action, {"page": self.page}).status_code, 302)
        JobIntent.objects.all().delete()
        CourseRegistration.objects.all().delete()
        # The measured POST is the address's first contact again.
        EmailVerification.objects.all().delete()

    def test_confirmed_member_post_registers_at_once_within_budget(self):
        """A confirmed address registers at once, with no follow-up writes.

        The member's second course (or any address an earlier link confirmed)
        takes the CONFIRMED branch of ``save_member_registration``: the
        heaviest registration POST (opt-in write, signup-event intent,
        registered mail).  Two of its primary statements were redundant and
        are pinned away here:

        * the row was INSERTed unconfirmed and flipped with an UPDATE; the
          flags now ride in the INSERT, as the onboarding confirm path's
          rows already do (``register_confirmed_address``);
        * the newsletter check re-read ``account_emailaddress`` although the
          POST's questionnaire check (``member_state``, memoized on the user)
          already proved the address verified.  The social-account rule
          still runs, since ``member_state`` does not cover it.
        """

        from courses.services import email_verification

        account = self._member(email="latfix-confirmed2@example.com")
        self._post_once_to_warm_the_campaign_cache(account)
        # The member never decided on the newsletter: the box is required
        # and ticked below, so the POST records the opt-in.
        account.newsletter_subscribed = False
        account.save(update_fields=["newsletter_subscribed"])
        email_verification.confirm_address(
            "latfix-confirmed2@example.com",
            method=email_verification.EmailVerification.Method.PENDING_LINK,
        )
        client = Client()
        client.force_login(answered_member(account))
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(
                    self.action, {"page": self.page, "accepted_newsletter": "on"}
                )
        self.assertEqual(response.status_code, 302)
        # Two primary statements fewer than before the fix: the confirmed
        # flags ride in the INSERT (no follow-up UPDATE) and the newsletter
        # check reuses the questionnaire check's verified-address read.
        self.assertLessEqual(len(ctx), 20, msg=f"Expected <= 20 queries, got {len(ctx)}")
        sqls = [q["sql"] for q in ctx.captured_queries]
        # The confirmed flags ride in the INSERT: no follow-up UPDATE.
        self.assertFalse([q for q in sqls if q.startswith('UPDATE "courses_courseregistration"')])
        # One verified-address read (the questionnaire check's): the
        # newsletter opt-in reuses it instead of reading the table again.
        self.assertEqual(
            len([q for q in sqls if '"account_emailaddress"' in q]),
            1,
            msg=[q for q in sqls if '"account_emailaddress"' in q],
        )
        # The social-account rule still runs -- a social-only account is not
        # activated by a ticked box -- on the questionnaire check's
        # already-joined read, not a second round trip (intake 28d500c6):
        # one mention (member_state's EXISTS subquery), no standalone read.
        social = [q for q in sqls if '"socialaccount_socialaccount"' in q]
        self.assertEqual(len(social), 1, msg=social)
        self.assertFalse(
            [q for q in social if q.startswith('SELECT 1 AS "a"')],
            msg=social,
        )
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, account)
        self.assertTrue(registration.email_confirmed)
        self.assertIsNotNone(registration.email_confirmation_confirmed_at)
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)
        account.refresh_from_db()
        # An email + password account with a verified address is active at
        # once (the 2026-11-26 rule).
        self.assertTrue(account.newsletter_subscribed)
        created = JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER)
        self.assertEqual(
            created.payload, {"registration_id": registration.pk, "kind": "registered"}
        )
        self._run(created)
        self._run(created)  # a Relay retry sends nothing twice
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="course-registered",
                recipient_email="latfix-confirmed2@example.com",
            ).count(),
            1,
        )
        self.assertEqual(JobIntent.objects.filter(handler=CONTACTS_HANDLER).count(), 1)

    def test_warm_member_post_stays_within_budget_and_sends_confirmation(self):
        account = self._member()
        client = Client()
        client.force_login(answered_member(account))
        # Mail context, delivery row and the contacts intent left the request
        # (intake 488a5ac3): it writes one durable intent with the row.
        # The token rides in the INSERT and the profile read by the form is
        # reused, so the row is one INSERT with no follow-up UPDATE or second
        # profile SELECT (intake 488a5ac3).
        # Intake 86f46b12: the session's user, identity state and learner
        # profile are one joined read; the campaign and its hosting page come
        # from the shared cache once warm; the duplicate check reuses the
        # viewer's registrations.  Warm: session, user, registrations, the
        # INSERT, the intent (get_or_create in its savepoints), the session.
        # Intake 196ce58e: plus the address's verification row, claimed and
        # locked in two statements (insert-or-nothing, locked read), so two
        # registrations for one address never both mail.
        self._post_once_to_warm_the_campaign_cache(account)
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        self.assertLessEqual(len(ctx), 17, msg=f"Expected <= 17 queries, got {len(ctx)}")
        sqls = [q["sql"] for q in ctx.captured_queries]
        for table in (
            '"accounts_ext_identitystate"',
            '"courses_registrationcampaign"',
            '"courses_course"',
            '"courses_course_family"',
        ):
            self.assertFalse(
                [q for q in sqls if q.startswith("SELECT") and f"FROM {table}" in q], table
            )
        self.assertFalse([q for q in sqls if q.startswith('SELECT 1 AS "a"')])
        self.assertFalse([q for q in sqls if q.startswith('UPDATE "courses_courseregistration"')])
        self.assertFalse(
            [q for q in sqls if q.startswith("SELECT") and 'FROM "courses_learnerprofile"' in q]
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
        # The visitor's answers go to the onboarding questionnaire (issue
        # #670): nothing is stored or mailed for the course before its link.
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/onboarding/course/")
        self.assertLessEqual(len(ctx), 35, msg=f"Expected <= 35 queries, got {len(ctx)}")
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertFalse(EmailDelivery.objects.exists())

    def test_application_campaign_still_waits_for_approval(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        account = self._member(email="latfix-app@example.com")
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            client = Client()
            client.force_login(answered_member(account))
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
                "courses.services.registration_flow.insert_job_intent_once",
                side_effect=RuntimeError("queue down"),
            ),
        ):
            client = Client()
            client.force_login(answered_member(account))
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
            client.force_login(answered_member(account))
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
            client.force_login(answered_member(account))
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
        # Intake 28d500c6: the tail attributes to app phases and statements.
        for name in ("form_ms=", "save_ms=", "slow_ms=", "slow_fp="):
            self.assertIn(name, message)
        sanitized = message.replace("<slug:campaign_slug>", "")
        for secret in ("latfix-phases", "example.com", self.campaign.slug, "user=", "user_id="):
            self.assertNotIn(secret, sanitized)
        # Table names in slow_fp (e.g. select.accounts_user) legitimately
        # contain "user"; nowhere else in the log line may "user" appear.
        without_slow_fp = " ".join(
            part for part in sanitized.split() if not part.startswith("slow_fp=")
        )
        self.assertNotIn("user", without_slow_fp)
        # Only the named counters carry numbers, plus the fingerprint list
        # (operation.table shapes, never literals): no user id anywhere.
        for field in message.split()[3:]:
            if field.startswith("slow_fp="):
                self.assertRegex(field, r"^[a-z_]+=[a-z0-9_.|]*$")
                continue
            if field.startswith("slow_ms="):
                self.assertRegex(field, r"^[a-z_]+=[\d.,]*$")
                continue
            self.assertRegex(field, r"^[a-z_]+=\d+(\.\d+)?$")


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationPostSharedConfigTests(_RegistrationPostCase):
    """Intake 86f46b12: the shared campaign cache, joined user read, link source."""

    def _post(self, account, data=None):
        client = Client()
        client.force_login(answered_member(account))
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            CaptureQueriesContext(connection) as ctx,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = client.post(self.action, data or {"page": self.page})
        return response, [q["sql"] for q in ctx.captured_queries]

    def test_deactivated_campaign_is_seen_by_the_next_post(self):
        first = self._member(email="latfix-a@example.com")
        self.assertEqual(self._post(first)[0].status_code, 302)
        self.campaign.is_active = False
        self.campaign.save(update_fields=["is_active"])
        second = self._member(email="latfix-b@example.com")
        response, _sqls = self._post(second)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_approval_flag_change_is_seen_by_the_next_post(self):
        first = self._member(email="latfix-c@example.com")
        self.assertEqual(self._post(first)[0].status_code, 302)
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        second = self._member(email="latfix-d@example.com")
        response, _sqls = self._post(
            second,
            {
                "page": self.page,
                "experience": "Five years of Python.",
                "motivation": "Build agents.",
                "accepted_nebius_sharing": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get(user=second)
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)

    def test_moved_cohort_changes_the_redirect_page(self):
        first = self._member(email="latfix-e@example.com")
        response, _sqls = self._post(first)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith(self.page), response["Location"])
        self.family.visible = False
        self.family.save(update_fields=["visible"])
        second = self._member(email="latfix-f@example.com")
        response, _sqls = self._post(second, {"page": "/elsewhere/"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(response["Location"].startswith(self.page), response["Location"])

    def test_member_without_profile_or_identity_rows_reads_them_as_absent(self):
        from accounts_ext.models import IdentityState

        account = self._member(email="latfix-bare@example.com")
        LearnerProfile.objects.filter(user=account).delete()
        IdentityState.objects.filter(user=account).delete()
        response, sqls = self._post(account)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(
            [q for q in sqls if q.startswith("SELECT") and 'FROM "accounts_ext_identitystate"' in q]
        )
        self.assertFalse(
            [q for q in sqls if q.startswith("SELECT") and 'FROM "courses_learnerprofile"' in q]
        )

    def test_member_already_registered_by_address_is_not_registered_twice(self):
        account = self._member(email="latfix-dup@example.com")
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            email="Latfix-Dup@example.com",
            email_normalized="latfix-dup@example.com",
        )
        response, _sqls = self._post(account)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_link_source_rides_in_the_insert(self):
        from courses.services import cross_sell

        account = self._member(email="latfix-src@example.com")
        client = Client()
        client.force_login(answered_member(account))
        session = client.session
        source = next(iter(cross_sell.LINK_SOURCES.values()))
        session[cross_sell.SESSION_SOURCE_KEY] = {str(self.campaign.pk): source}
        session.save()
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            CaptureQueriesContext(connection) as ctx,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 302)
        sqls = [q["sql"] for q in ctx.captured_queries]
        self.assertFalse([q for q in sqls if q.startswith('UPDATE "courses_courseregistration"')])
        self.assertEqual(CourseRegistration.objects.get().source, source)
        self.assertNotIn(
            str(self.campaign.pk), client.session.get(cross_sell.SESSION_SOURCE_KEY, {})
        )


class MemberStateSocialTests(TestCase):
    """Intake 28d500c6: the linked-provider flag rides in the member-state read."""

    def test_social_flag_comes_from_the_same_single_read(self):
        from allauth.socialaccount.models import SocialAccount

        from onboarding.services import forget_member_state, member_state

        account = User.objects.create_user(
            username="mstate@example.com", email="mstate@example.com", password="pw"
        )
        with self.assertNumQueries(1):
            state = member_state(account)
        self.assertFalse(state.has_social)
        # A cached state answers without touching the database again.
        with self.assertNumQueries(0):
            self.assertFalse(member_state(account).has_social)
        SocialAccount.objects.create(user=account, provider="github", uid="mstate-1")
        forget_member_state(account)
        with self.assertNumQueries(1):
            state = member_state(account)
        self.assertTrue(state.has_social)


class DurableBackendJoinedUserTests(TestCase):
    def test_get_user_joins_identity_and_profile(self):
        from accounts.backends import DurableAccountBackend
        from accounts_ext.models import identity_state_of
        from courses.models.learner_profile import learner_profile_for

        account = User.objects.create_user(
            username="joined@example.com", email="joined@example.com", password="pw"
        )
        LearnerProfile.objects.update_or_create(
            user=account, defaults={"certificate_name": "Joined"}
        )
        with self.assertNumQueries(1):
            user = DurableAccountBackend().get_user(account.pk)
            identity_state_of(user)
            profile = learner_profile_for(user)
            assert profile is not None
            self.assertEqual(profile.certificate_name, "Joined")
        self.assertIsNone(DurableAccountBackend().get_user(account.pk + 999))

    def test_ensure_learner_profile_refreshes_the_joined_absence(self):
        from accounts.backends import DurableAccountBackend
        from courses.models.learner_profile import ensure_learner_profile, learner_profile_for

        account = User.objects.create_user(
            username="fresh@example.com", email="fresh@example.com", password="pw"
        )
        LearnerProfile.objects.filter(user=account).delete()
        user = DurableAccountBackend().get_user(account.pk)
        self.assertIsNone(learner_profile_for(user))
        profile = ensure_learner_profile(user)
        self.assertEqual(learner_profile_for(user), profile)


class ResendConfirmationJobTests(_RegistrationPostCase):
    """Resend/fix-email/recovery mail leaves the request (intake 1c6399a0)."""

    def _pending(self, email="latfix-resend@example.com"):
        from courses.registration_confirmation import issue_confirmation_token

        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            email=email,
            email_normalized=email,
            name="Latfix Resend",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
        )
        issue_confirmation_token(registration)
        CourseRegistration.objects.filter(pk=registration.pk).update(
            email_confirmation_sent_at=timezone.now() - timedelta(minutes=5)
        )
        registration.refresh_from_db()
        return registration

    def _resend(self, registration):
        from courses.registration_confirmation import management_token

        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = Client().post(
                    reverse("registration_confirmation_resend"),
                    {"token": management_token(registration)},
                )
        return response, ctx

    def test_resend_writes_one_intent_and_the_job_sends_the_same_mail_once(self):
        from courses.registration_confirmation import (
            CONFIRMATION_SEND_HANDLER,
            confirmation_token_generation,
        )

        registration = self._pending()
        response, ctx = self._resend(registration)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Check your inbox")
        sqls = [q["sql"] for q in ctx.captured_queries]
        # No mail context, delivery row or its deliver intent in the request.
        self.assertFalse([q for q in sqls if '"cb_mail_emaildelivery"' in q])
        self.assertFalse([q for q in sqls if '"courses_course"' in q])
        # The registration lock + token UPDATE, the intent (get_or_create in
        # its savepoint) and the cold page-chrome reads a warm worker caches.
        self.assertLessEqual(len(ctx), 11, msg=f"Expected <= 11 queries, got {len(ctx)}")
        self.assertFalse(EmailDelivery.objects.exists())
        registration.refresh_from_db()
        generation = confirmation_token_generation(registration.email_confirmation_token)
        intent = JobIntent.objects.get(handler=CONFIRMATION_SEND_HANDLER)
        self.assertEqual(
            intent.payload, {"registration_id": registration.pk, "generation": generation}
        )
        self._run(intent)
        self._run(intent)  # a retried job reuses the mail key: still one email
        delivery = EmailDelivery.objects.get()
        self.assertEqual(delivery.template_key, "course-registration-confirmation")
        self.assertEqual(delivery.recipient_email, "latfix-resend@example.com")
        self.assertEqual(
            delivery.idempotency_key,
            f"registration-confirmation:{registration.pk}:{generation}",
        )
        self.assertIn(
            registration.email_confirmation_token, delivery.context_data["confirmation_url"]
        )

    def test_job_skips_superseded_tokens_confirmed_and_missing_rows(self):
        from courses.registration_confirmation import (
            CONFIRMATION_SEND_HANDLER,
            issue_confirmation_token,
            run_confirmation_send,
        )

        registration = self._pending(email="latfix-superseded@example.com")
        self._resend(registration)
        first = JobIntent.objects.get(handler=CONFIRMATION_SEND_HANDLER)
        registration.refresh_from_db()
        issue_confirmation_token(registration)  # a later resend rotated the token
        self._run(first)
        self.assertFalse(EmailDelivery.objects.exists())
        registration.email_confirmed = True
        registration.save(update_fields=["email_confirmed"])
        self.assertEqual(run_confirmation_send(registration.pk, "0" * 24), "skipped")
        self.assertEqual(run_confirmation_send(registration.pk + 999, "0" * 24), "skipped")

    def test_failed_intent_write_falls_back_to_after_commit_send(self):
        registration = self._pending(email="latfix-resend-fallback@example.com")
        with (
            patch(
                "community_base.jobs.dispatch_after_commit",
                side_effect=RuntimeError("queue down"),
            ),
            self.assertLogs("courses.registration_confirmation", level="ERROR"),
        ):
            response, _ = self._resend(registration)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registration-confirmation",
                recipient_email="latfix-resend-fallback@example.com",
            ).exists()
        )


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class FinishPostBudgetTests(_RegistrationPostCase):
    """``POST /courses/register/finish/<token>/`` (intake 59a84e14).

    Production logged 61 primary statements for a click that creates the
    account and 43 for an existing account: the "you're registered" email
    and the contacts push ran in ``on_commit`` on the request thread.  They
    now ride in the ``courses.registration_created`` job, as the member
    path's do, with the same per-registration idempotency keys.
    """

    def _pending_link(self, email, *, name="Finish Learner"):
        from courses.models.pending_registration import PendingCourseRegistration
        from courses.services.registration_flow import PENDING_TTL, _issue_pending_token

        now = timezone.now()
        pending = PendingCourseRegistration(
            campaign=self.campaign,
            email=email,
            email_normalized=email,
            payload={
                "name": name,
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
            expires_at=now + PENDING_TTL,
        )
        token = _issue_pending_token(pending, now)
        pending.save()
        return reverse("registration_pending_confirm", args=[token])

    def _finish(self, url, client=None):
        client = client or Client()
        with (
            override_settings(COMMUNITY_BASE=self._relay()),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            with (
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(url)
        return response, ctx

    def _warm(self):
        """A first finish click fills the shared caches; its rows stay."""

        response, _ = self._finish(self._pending_link("finish-warm@example.com"))
        self.assertEqual(response.status_code, 302)

    def _assert_effects_once(self, email, registration):
        """The job sends the "you're registered" email and queues the push, once."""

        self.assertFalse(EmailDelivery.objects.filter(recipient_email=email).exists())
        self.assertFalse(
            JobIntent.objects.filter(
                handler=CONTACTS_HANDLER, payload__registration_id=registration.pk
            ).exists()
        )
        created = JobIntent.objects.get(
            handler=REGISTRATION_CREATED_HANDLER, payload__registration_id=registration.pk
        )
        self.assertEqual(
            created.payload, {"registration_id": registration.pk, "kind": "registered"}
        )
        self._run(created)
        self._run(created)  # a Relay retry sends nothing twice
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="course-registered", recipient_email=email
            ).count(),
            1,
        )
        self.assertEqual(
            JobIntent.objects.filter(
                handler=CONTACTS_HANDLER, payload__registration_id=registration.pk
            ).count(),
            1,
        )

    def _assert_no_request_side_effects(self, ctx):
        sqls = [q["sql"] for q in ctx.captured_queries]
        # No mail context, delivery row or family read for the host page.
        for table in ('"cb_mail_emaildelivery"', '"courses_course_family"'):
            self.assertFalse([q for q in sqls if f"FROM {table}" in q or f"INTO {table}" in q])
        self.assertEqual(len([q for q in sqls if 'FROM "courses_learnerprofile"' in q]), 0)

    def test_new_account_click_runs_effects_in_the_job_within_budget(self):
        self._warm()
        email = "finish-new@example.com"
        response, ctx = self._finish(self._pending_link(email))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{self.page}#register")
        # Before intake 59a84e14: 70 statements here (61 on production).
        self.assertLessEqual(len(ctx), 55, msg=f"Expected <= 55 queries, got {len(ctx)}")
        self._assert_no_request_side_effects(ctx)
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertTrue(registration.email_confirmed)
        profile = LearnerProfile.objects.get(user=registration.user)
        self.assertEqual(profile.certificate_name, "Finish Learner")
        self.assertEqual(profile.country, "Germany")
        self.assertIsNotNone(profile.profile_confirmed_at)
        self._assert_effects_once(email, registration)

    def test_existing_account_click_runs_effects_in_the_job_within_budget(self):
        self._warm()
        email = "finish-old@example.com"
        account = self._member(email=email)
        response, ctx = self._finish(self._pending_link(email, name="Other Name"))
        self.assertEqual(response.status_code, 302)
        # Before intake 59a84e14: 43 statements here.
        self.assertLessEqual(len(ctx), 28, msg=f"Expected <= 28 queries, got {len(ctx)}")
        self._assert_no_request_side_effects(ctx)
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertEqual(registration.user, account)
        # An existing profile is only filled, never overwritten.
        self.assertEqual(LearnerProfile.objects.get(user=account).certificate_name, "Latfix Member")
        self._assert_effects_once(email, registration)
        # A second click on the used link changes nothing and sends nothing.
        response, _ = self._finish(self._pending_link(email))
        self.assertEqual(CourseRegistration.objects.filter(email_normalized=email).count(), 1)
        self.assertEqual(EmailDelivery.objects.filter(recipient_email=email).count(), 1)

    def test_failed_intent_write_falls_back_to_after_commit_effects(self):
        email = "finish-fallback@example.com"
        url = self._pending_link(email)
        with (
            patch(
                "courses.services.registration_flow.insert_job_intent_once",
                side_effect=RuntimeError("queue down"),
            ),
            self.assertLogs("courses.services.registration_flow", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = Client().post(url)
        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get(email_normalized=email)
        self.assertEqual(
            EmailDelivery.objects.filter(
                template_key="course-registered", recipient_email=email
            ).count(),
            1,
        )
        self.assertTrue(
            JobIntent.objects.filter(
                handler=CONTACTS_HANDLER, payload__registration_id=registration.pk
            ).exists()
        )

    def test_recovery_completion_queues_the_push_without_the_registered_email(self):
        from courses.models.pending_registration import PendingCourseRegistration
        from courses.services.registration_flow import (
            AWAITING_KIND,
            complete_pending_registration,
        )

        email = "finish-recovery@example.com"
        self._pending_link(email)
        pending = PendingCourseRegistration.objects.get(email_normalized=email)
        with self.captureOnCommitCallbacks(execute=True):
            completion = complete_pending_registration(pending, send_registered=False)
        created = JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER)
        self.assertEqual(
            created.payload, {"registration_id": completion.registration.pk, "kind": AWAITING_KIND}
        )
        self._run(created)
        self.assertFalse(EmailDelivery.objects.filter(recipient_email=email).exists())
        self.assertTrue(
            JobIntent.objects.filter(
                handler=CONTACTS_HANDLER, payload__registration_id=completion.registration.pk
            ).exists()
        )

    def test_public_count_mark_moves_from_the_click_to_the_job(self):
        email = "finish-count@example.com"
        url = self._pending_link(email)
        with (
            patch("core.page_cache._enabled", return_value=True),
            patch("core.page_cache.invalidate_anonymous_page_cache"),
            patch("core.page_cache.mark_public_counts_changed") as mark,
        ):
            response, _ = self._finish(url)
            self.assertEqual(response.status_code, 302)
            mark.assert_not_called()
            self._run(JobIntent.objects.get(handler=REGISTRATION_CREATED_HANDLER))
            mark.assert_called()
