"""AC1/AC3: daily reconciliation with Relay ``dtc-newsletter`` and ops-only alerts."""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock, patch

from community_base.jobs.models import JobIntent
from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from accounts.models import NewsletterReconcileRun, User
from accounts.services import newsletter_sync_health as health
from accounts.services.newsletter_reconcile import reconcile
from accounts.tests.relay_fixtures import (
    CONTACTS_URL,
    NEWSLETTER_KEY,
    NO_OPT_OUT,
    RELAY_SETTINGS,
    TRANSPORT,
)
from courses.models import CourseRegistration
from event_registrants.tests.test_registrant_mail import RegistrantMailTestCase

OPS = "ops-bot@ops.example.invalid"
CSV_HEADER = (
    "email,audience,client,tags,subscription_status,verified,verified_at,email_validation_status,"
    "email_validation_reason,email_validated_at,global_unsubscribed,hard_bounced,complained,"
    "unsubscribed,unsubscribed_at,unsubscribe_reason,updated_at"
)


def csv_row(email, status="subscribed", *, global_unsubscribed=False, hard_bounced=False):
    return (
        f"{email},dtc,dtc-newsletter,,{status},True,,valid,,,{global_unsubscribed},{hard_bounced},"
        f"False,{status == 'unsubscribed'},,,"
    )


def export_response(rows):
    response = Mock(status_code=200)
    response.iter_lines.return_value = [CSV_HEADER, *rows]
    return response


BATCH_URL = f"{CONTACTS_URL}/preferences/batch"


def relay(opt_outs=None):
    """Batch preference states and successful contact upserts."""

    opt_outs = opt_outs or {}

    def reply(method, url, **kwargs):
        response = Mock(status_code=200)
        if url == BATCH_URL:
            response.json.return_value = {
                "results": [
                    {
                        **NO_OPT_OUT,
                        "email": email.casefold(),
                        "audience": "dtc",
                        "client": "dtc-newsletter",
                        "categories": [{"tag": "newsletter", "enabled": True}],
                        **opt_outs.get(email, {}),
                    }
                    for email in kwargs["json"]["emails"]
                ]
            }
        else:
            response.json.return_value = {
                "contact_id": 1,
                "exists": True,
                "verified": True,
                "verified_at": None,
                "email_validation": {},
                "global_unsubscribed": False,
                "hard_bounced": False,
                "complained": False,
                "audience": {},
                "client": {},
                "can_send_marketing": True,
                "can_send_transactional": True,
                "tags": [],
            }
        return response

    return reply


@override_settings(
    COMMUNITY_BASE=RELAY_SETTINGS,
    RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY,
    OPS_ALERT_EMAIL=OPS,
    APPLICATION_NOTIFICATION_OPERATORS=["owner@example.invalid"],
    NEWSLETTER_RECONCILE_APPLY=False,
    NEWSLETTER_RECONCILE_CALL_INTERVAL=0,
)
class NewsletterReconcileTests(RegistrantMailTestCase):
    def setUp(self):
        super().setUp()
        from courses.models import Cohort, RegistrationCampaign

        cohort = Cohort.objects.create(slug="de-2026", title="DE 2026", description="d")
        self.campaign = RegistrationCampaign.objects.create(
            slug="de", title="DE", edition_label="2026", current_course=cohort
        )
        old = timezone.now() - timedelta(days=3)
        # Opted in, confirmed, not on the list: three gaps (two stale).
        self.registration("gap-course@example.invalid", created=old)
        self.seat("gap-event@example.invalid", newsletter_consent=True, verified_at=old)
        User.objects.create_user(
            username="fresh", email="gap-account@example.invalid", newsletter_subscribed=True
        )
        # Opted in and already subscribed / opted out in Relay.
        self.registration("on-list@example.invalid")
        self.registration("client-unsub@example.invalid")
        self.registration("bounced@example.invalid")
        self.registration("audience-unsub@example.invalid")
        # Not opted in / not confirmed: never counted, never pushed.
        self.registration("no-box@example.invalid", ticked=False)
        self.registration("unconfirmed@example.invalid", confirmed=False)
        self.seat("event-import@example.invalid", newsletter_consent=None)
        # Ticked, then turned the newsletter off on the site later.
        user = User.objects.create_user(username="later-no", email="later-no@example.invalid")
        User.objects.filter(pk=user.pk).update(newsletter_preference_changed_at=timezone.now())
        self.registration("later-no@example.invalid", created=old, user=user)
        self.export = export_response(
            [
                csv_row("on-list@example.invalid"),
                csv_row("client-unsub@example.invalid", "unsubscribed"),
                csv_row("bounced@example.invalid", hard_bounced=True),
            ]
        )
        self.opt_outs: dict[str, dict[str, object]] = {
            "audience-unsub@example.invalid": {"audience_unsubscribed": True},
        }

    def registration(self, email, *, ticked=True, confirmed=True, created=None, user=None):
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            user=user,
            email=email,
            name="N",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            accepted_newsletter=ticked,
            email_confirmed=confirmed,
        )
        if created is not None:
            CourseRegistration.objects.filter(pk=registration.pk).update(created_at=created)
        return registration

    def run_reconcile(self, **kwargs):
        with (
            patch(
                "accounts.services.newsletter_reconcile.requests.get", return_value=self.export
            ) as get,
            patch(TRANSPORT, side_effect=relay(self.opt_outs)) as request,
        ):
            run = reconcile(**kwargs)
        return run, get, request

    def test_unconfirmed_social_account_registration_is_never_backfilled(self):
        from allauth.socialaccount.models import SocialAccount

        social = User.objects.create_user(
            username="social-pending",
            email="social-pending@example.invalid",
            newsletter_subscribed=False,
            newsletter_confirmation_sent_at=timezone.now() - timedelta(days=2),
        )
        SocialAccount.objects.create(user=social, provider="google", uid="g-reconcile")
        self.registration("social-pending@example.invalid", user=social)
        self.seat(
            "social-pending@example.invalid",
            user=social,
            newsletter_consent=True,
            verified_at=timezone.now() - timedelta(days=2),
        )

        run, _, request = self.run_reconcile(apply=True)

        self.assertEqual(run.counts["excluded_unconfirmed_account"], 2)
        pushed_emails = {
            c.kwargs["json"]["email"] for c in request.call_args_list if c.args[1] == CONTACTS_URL
        }
        self.assertNotIn("social-pending@example.invalid", pushed_emails)

    def test_report_only_counts_gaps_and_pushes_nothing(self):
        run, get, request = self.run_reconcile()

        self.assertFalse(run.applied)
        self.assertEqual(run.status, NewsletterReconcileRun.Status.FINISHED)
        counts = run.counts
        self.assertEqual(counts["opted_in"], 7)
        self.assertEqual(counts["on_list"], 1)
        self.assertEqual(counts["excluded_client_unsubscribe"], 1)
        self.assertEqual(counts["excluded_hard_bounce"], 1)
        self.assertEqual(counts["excluded_audience_unsubscribe"], 1)
        self.assertEqual(counts["excluded_site_opt_out"], 1)
        self.assertEqual(counts["preference_batches"], 1)
        self.assertEqual(counts["gaps"], 3)
        self.assertEqual(counts["gaps_stale"], 2)
        self.assertEqual(counts["remaining_gaps"], 3)
        self.assertEqual(counts["remaining_stale"], 2)
        request.assert_called_once()
        args, kwargs = request.call_args
        self.assertEqual(args, ("POST", BATCH_URL))
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {NEWSLETTER_KEY}")
        self.assertEqual(kwargs["json"]["audience"], "dtc")
        self.assertEqual(kwargs["json"]["client"], "dtc-newsletter")
        self.assertEqual(kwargs["json"]["category_tags"], ["newsletter"])
        self.assertEqual(len(kwargs["json"]["emails"]), 4)
        self.assertEqual(
            get.call_args.kwargs["headers"]["Authorization"], f"Bearer {NEWSLETTER_KEY}"
        )
        self.assertEqual(get.call_args.kwargs["params"]["client"], "dtc-newsletter")
        self.assertNotIn("@", json.dumps(counts))

    def test_apply_pushes_each_gap_with_consent_source_and_date_tags(self):
        with self.assertLogs("accounts.services.newsletter_reconcile", level="INFO") as logs:
            run, _, request = self.run_reconcile(apply=True)

        posts = {
            c.kwargs["json"]["email"]: c.kwargs["json"]
            for c in request.call_args_list
            if c.args[1] == CONTACTS_URL
        }
        self.assertEqual(
            set(posts),
            {
                "gap-course@example.invalid",
                "gap-event@example.invalid",
                "gap-account@example.invalid",
            },
        )
        course = posts["gap-course@example.invalid"]
        self.assertEqual(course["status"], "subscribed")
        day = timezone.now().date().isoformat()
        self.assertEqual(course["tags"][:2], ["consent-site", "consent-course-registration"])
        self.assertTrue(course["tags"][2].startswith("consent-date-"))
        self.assertEqual(course["tags"][3], f"newsletter-reconcile-{day}")
        self.assertEqual(
            posts["gap-event@example.invalid"]["tags"][1], "consent-event-registration"
        )
        self.assertEqual(posts["gap-account@example.invalid"]["tags"][1], "consent-account")
        self.assertEqual(run.counts["pushed"], 3)
        self.assertEqual(run.counts["remaining_gaps"], 0)
        self.assertNotIn("@", "\n".join(logs.output))

    def test_push_failure_is_a_remaining_gap(self):
        def failing(method, url, **kwargs):
            if url == CONTACTS_URL:
                raise RuntimeError("private provider text")
            return relay(self.opt_outs)(method, url, **kwargs)

        with (
            patch("accounts.services.newsletter_reconcile.requests.get", return_value=self.export),
            patch(TRANSPORT, side_effect=failing),
        ):
            run = reconcile(apply=True)
        self.assertEqual(run.counts["push_failed"], 3)
        self.assertEqual(run.counts["remaining_gaps"], 3)
        self.assertEqual(run.counts["remaining_stale"], 2)

    def test_edge_403_halts_the_run_and_defers_the_rest(self):
        calls = []

        def refused(method, url, **kwargs):
            calls.append(method)
            return Mock(status_code=403, json=Mock(side_effect=ValueError))

        with (
            patch("accounts.services.newsletter_reconcile.requests.get", return_value=self.export),
            patch(TRANSPORT, side_effect=refused),
        ):
            run = reconcile(apply=True)
        self.assertEqual(len(calls), 1)
        self.assertEqual(run.counts["halted"], 1)
        self.assertEqual(run.counts["deferred"], 4)
        self.assertEqual(run.counts["remaining_gaps"], 4)
        self.assertNotIn("pushed", run.counts)

    def test_429_backs_off_then_halts(self):
        calls = []

        def limited(method, url, **kwargs):
            calls.append(method)
            return Mock(status_code=429, headers={"Retry-After": "55"})

        with (
            patch("accounts.services.newsletter_reconcile.requests.get", return_value=self.export),
            patch(TRANSPORT, side_effect=limited),
            patch("accounts.services.newsletter_reconcile.time.sleep") as sleep,
        ):
            run = reconcile(apply=True)
        self.assertEqual(len(calls), 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list if c.args[0] >= 20], [55.0] * 3)
        self.assertEqual(run.counts["halted"], 1)
        self.assertEqual(run.counts["halt_http_429"], 1)
        self.assertEqual(run.counts["remaining_gaps"], 4)

    def test_calls_are_paced(self):
        with (
            override_settings(NEWSLETTER_RECONCILE_CALL_INTERVAL=0.5),
            patch("accounts.services.newsletter_reconcile.time.sleep") as sleep,
        ):
            run, _, request = self.run_reconcile(apply=True)
        self.assertEqual(run.counts["pushed"], 3)
        self.assertEqual(request.call_count, 4)
        # The export opens the budget; with sleep mocked every later call waits.
        self.assertEqual(run.counts["relay_calls"], 5)
        self.assertEqual(sleep.call_count, 4)

    def test_default_pacing_keeps_a_third_of_the_relay_edge_budget(self):
        from accounts.services import newsletter_reconcile as module

        # Relay's edge blocks an IP above 300 requests per 5 minutes; the site
        # shares that address with live consent pushes and transactional mail.
        per_window = module.EDGE_WINDOW_SECONDS / module.CALL_INTERVAL_SECONDS
        self.assertEqual(module.EDGE_REQUESTS_PER_WINDOW, 300)
        self.assertLessEqual(per_window, module.EDGE_REQUESTS_PER_WINDOW / 3)

    def test_batches_are_bounded_and_category_opt_out_blocks_writes(self):
        self.opt_outs["gap-event@example.invalid"] = {
            "categories": [{"tag": "newsletter", "enabled": False}],
        }
        # The pacer's clock only moves when it sleeps, so the wait it asks for
        # does not shrink with the wall time a loaded test runner spends
        # between the two batch reads.
        clock = [1000.0]
        sleep = Mock(side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds))
        fake_time = Mock(monotonic=lambda: clock[0], sleep=sleep)
        with (
            patch("accounts.services.newsletter_reconcile.APPLY_BATCH_SIZE", 2),
            patch("accounts.services.newsletter_reconcile.time", fake_time),
        ):
            run, _, request = self.run_reconcile(apply=True)
        self.assertEqual(run.counts["excluded_newsletter_category_opt_out"], 1)
        self.assertEqual(run.counts["pushed"], 2)
        self.assertEqual(run.counts["remaining_gaps"], 0)
        reads = [
            c.kwargs["json"]["emails"] for c in request.call_args_list if c.args[1] == BATCH_URL
        ]
        self.assertEqual([len(batch) for batch in reads], [2, 2])
        self.assertGreater(sleep.call_args.args[0], 3)

    def test_incomplete_or_misaligned_batch_never_authorizes_a_write(self):
        for result in ([], [{"email": "wrong@example.invalid"}] * 4):
            with (
                self.subTest(result=result),
                patch(
                    "accounts.services.newsletter_reconcile.requests.get", return_value=self.export
                ),
                patch(
                    TRANSPORT,
                    return_value=Mock(status_code=200, json=Mock(return_value={"results": result})),
                ) as request,
            ):
                run = reconcile(apply=True)
            request.assert_called_once()
            self.assertEqual(run.counts["remaining_gaps"], 4)
            self.assertEqual(run.counts["check_failed"], 4)
            self.assertNotIn("pushed", run.counts)

    def test_invalid_address_does_not_block_the_batch(self):
        self.registration("bad@-domain.invalid")
        run, _, request = self.run_reconcile(apply=True)
        self.assertEqual(run.counts["invalid_address"], 1)
        self.assertEqual(run.counts["pushed"], 3)
        self.assertEqual(run.counts["remaining_gaps"], 1)
        self.assertNotIn("bad@", str(request.call_args_list))

    def test_export_failure_marks_the_run_failed(self):
        self.export = Mock(status_code=503)
        run, _, request = self.run_reconcile(apply=True)
        self.assertEqual(run.status, NewsletterReconcileRun.Status.FAILED)
        request.assert_not_called()

    def test_edge_403_on_the_export_halts_for_a_delayed_continuation(self):
        self.export = Mock(status_code=403)
        run, _, request = self.run_reconcile(apply=True)
        self.assertEqual(run.status, NewsletterReconcileRun.Status.FAILED)
        self.assertEqual(run.counts["halted"], 1)
        self.assertEqual(run.counts["halt_http_403"], 1)
        request.assert_not_called()

    def continuation(self, counts, payload, *, applied=True):
        from accounts.newsletter_jobs import dispatch_newsletter_reconcile

        run = NewsletterReconcileRun.objects.create(applied=applied, counts=counts)
        with (
            patch("accounts.services.newsletter_reconcile.reconcile", return_value=run),
            patch("accounts.newsletter_jobs.dispatch_after_commit") as dispatch,
        ):
            dispatch_newsletter_reconcile(Mock(), payload)
        return dispatch

    def test_continuations_resume_without_a_human(self):
        from accounts.newsletter_jobs import CONTINUE_DELAY, HALT_DELAY

        cases = [
            ("deferred", {"deferred": 5, "remaining_gaps": 5}, CONTINUE_DELAY),
            ("push halted", {"deferred": 5, "halted": 1, "halt_http_403": 1}, HALT_DELAY),
            ("export halted", {"error": 1, "halted": 1, "halt_http_403": 1}, HALT_DELAY),
        ]
        for name, counts, delay in cases:
            with self.subTest(name):
                before = timezone.now()
                dispatch = self.continuation(counts, {"part": 3})
                dispatch.assert_called_once()
                payload = dispatch.call_args.args[2]
                self.assertEqual(payload["part"], 4)
                self.assertIsNotNone(payload["chain_started"])
                available_at = dispatch.call_args.kwargs["available_at"]
                self.assertGreaterEqual(available_at, before + delay)
                self.assertLess(available_at, timezone.now() + delay + timedelta(seconds=5))

    def test_a_chain_stops_before_the_next_daily_start(self):
        old = (timezone.now() - timedelta(hours=21)).isoformat()
        young = (timezone.now() - timedelta(hours=1)).isoformat()
        deferred = {"deferred": 5}
        self.continuation(deferred, {"part": 4, "chain_started": old}).assert_not_called()
        dispatch = self.continuation(deferred, {"part": 4, "chain_started": young})
        self.assertEqual(dispatch.call_args.args[2]["chain_started"], young)
        self.continuation(deferred, {"part": 300}).assert_not_called()
        self.continuation({}, {"part": 1}).assert_not_called()
        self.continuation(deferred, {}, applied=False).assert_not_called()

    def test_command_prints_counts_only(self):
        output = StringIO()
        with (
            patch("accounts.services.newsletter_reconcile.requests.get", return_value=self.export),
            patch(TRANSPORT, side_effect=relay(self.opt_outs)),
        ):
            call_command("newsletter_reconcile", "--report-only", stdout=output)
        printed = json.loads(output.getvalue())
        self.assertFalse(printed["applied"])
        self.assertEqual(printed["counts"]["remaining_gaps"], 3)
        self.assertNotIn("@example", output.getvalue())

    # -- AC3: ops-only alerts ------------------------------------------------

    def alerts(self):
        return EmailDelivery.objects.filter(purpose=health.PURPOSE_OPS_ALERT)

    def test_unsynced_opted_in_older_than_24h_alerts_only_ops(self):
        self.run_reconcile()  # report-only: two stale gaps remain
        problems = health.check_and_alert()

        self.assertEqual(problems, {"unsynced_opted_in_older_than_24h": 2})
        alert = self.alerts().get()
        self.assertEqual(alert.recipient_email, OPS)
        self.assertNotIn("@example.invalid", json.dumps(alert.context_data))
        # Paced: a second check the same day sends nothing new.
        health.check_and_alert()
        self.assertEqual(self.alerts().count(), 1)

    def test_health_run_survives_a_failing_operator_alert_resend(self):
        from unittest.mock import patch as _patch

        from accounts.newsletter_jobs import dispatch_newsletter_sync_health

        with (
            _patch("core.operator_alerts.resend_dead_notices", side_effect=RuntimeError("x")),
            _patch.object(health, "check_and_alert") as newsletter,
            _patch.object(health, "check_and_alert_transactional") as transactional,
            self.assertLogs("accounts.newsletter_jobs", level="ERROR") as logs,
        ):
            dispatch_newsletter_sync_health(None, {})  # type: ignore[arg-type]
        newsletter.assert_called_once()
        transactional.assert_called_once()
        self.assertIn("operator_alert_resend_failed", logs.output[0])

    def test_changed_counts_in_the_same_period_do_not_crash_the_health_run(self):
        # Production 7-9 Dec 2026 (intake a7543ac4): the daily gap count
        # changed between runs, the period key collided with a new context,
        # MailConflict killed every health run and the transactional check
        # after it.
        first = health.send_ops_alert(health.ALERT_KIND, {"gaps": 2}, period="gaps-20261209")
        again = health.send_ops_alert(health.ALERT_KIND, {"gaps": 7}, period="gaps-20261209")
        self.assertEqual(getattr(again, "pk", None), getattr(first, "pk", object()))
        self.assertEqual(self.alerts().count(), 1)

    def test_push_job_failed_or_pending_over_30_minutes_alerts_ops(self):
        self.run_reconcile(apply=True)
        for status in (JobIntent.Status.FAILED, JobIntent.Status.PENDING):
            JobIntent.objects.create(
                handler="courses.registration_contacts",
                key_hash=f"k-{status}",
                payload={"registration_id": 1},
                payload_hash="h",
                status=status,
                available_at=timezone.now(),
            )
        # A fresh job is not stuck yet.
        self.assertEqual(health.sync_problems(), {})
        JobIntent.objects.update(created_at=timezone.now() - timedelta(minutes=31))

        problems = health.check_and_alert()
        self.assertEqual(problems, {"stuck_push_jobs": 2})
        self.assertEqual(list(self.alerts().values_list("recipient_email", flat=True)), [OPS])

    def test_missing_reconciliation_alerts_ops_and_healthy_sync_does_not(self):
        self.assertEqual(health.sync_problems(), {"reconcile_missing": 1})
        self.run_reconcile(apply=True)
        self.assertEqual(health.check_and_alert(), {})
        self.assertFalse(self.alerts().exists())

    def test_test_firing_goes_only_to_the_ops_mailbox(self):
        output = StringIO()
        call_command("newsletter_sync_health", "--test-alert", stdout=output)

        alert = self.alerts().get()
        self.assertEqual(alert.recipient_email, OPS)
        self.assertEqual(alert.context_data["alert_kind"], health.TEST_KIND)
        self.assertEqual(EmailDelivery.objects.exclude(recipient_email=OPS).count(), 0)
        self.assertEqual(json.loads(output.getvalue())["ops_domain"], "ops.example.invalid")

    def test_a_persons_address_is_refused_as_the_ops_channel(self):
        for recipient in ("owner@example.invalid", "", "not-an-address"):
            with self.subTest(recipient=recipient), override_settings(OPS_ALERT_EMAIL=recipient):
                with self.assertRaises(health.OpsAlertRecipientError):
                    health.send_test_alert()
        self.assertFalse(self.alerts().exists())
