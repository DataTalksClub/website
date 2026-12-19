"""The confirm link writes only what the page depends on (intake 8fe34533).

``GET /courses/register/confirm/<token>/`` used to run a dozen sequential
primary statements inside the confirm transaction (row lock, cascade lookup,
event-seat queueing, newsletter consent) plus two after-commit transactions
(account consent and contacts push).  Now a repeat click is settled by the
standby read alone, and a first click writes the registration, its cascade
and one durable follow-up intent; the job does the rest.  Enrollment,
consent, idempotency and the page result stay the same.
"""

from __future__ import annotations

from contextlib import nullcontext
from unittest.mock import patch

from community_base.jobs.models import JobIntent
from django.db import connection
from django.db.models.signals import post_save
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from courses.models import CourseRegistration
from courses.registration_confirmation import (
    CONFIRMED_FOLLOWUPS_HANDLER,
    _confirm_seen,
    confirm_registration_by_token,
    generate_confirmation_token,
    issue_confirmation_token,
    run_confirmed_followups,
)
from event_registrants.tests.test_signup_events import SignupEventsBase


def _writes(queries):
    return [
        q["sql"]
        for q in queries
        if q["sql"].lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
    ]


class ConfirmLinkLatencyTests(SignupEventsBase):
    def pending_member_registration(self, email="member@example.com"):
        from allauth.account.models import EmailAddress

        account = self.member(email, newsletter_subscribed=False)
        EmailAddress.objects.filter(user=account).update(verified=False)
        self.client.force_login(account)
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=account,
            email=email,
            name="Member Person",
            accepted_newsletter=True,
            status=CourseRegistration.Status.APPROVED,
        )
        issue_confirmation_token(registration)
        return account, registration

    def confirm_url(self, registration):
        return reverse("registration_confirm", args=[registration.email_confirmation_token])

    def test_first_click_writes_registration_and_one_followup_intent(self):
        account, registration = self.pending_member_registration()
        with CaptureQueriesContext(connection) as queries:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.client.get(self.confirm_url(registration))
        self.assertContains(response, "Your email is confirmed")
        writes = _writes(queries.captured_queries)
        # The registration, its cascade, and the follow-up intent; no row
        # lock, no seat/consent/account write before the response.
        self.assertEqual(len(writes), 3, writes)
        self.assertFalse(any("FOR UPDATE" in q["sql"] for q in queries.captured_queries))
        self.assertFalse(any("accounts_user" in sql for sql in writes))
        registration_reads = [
            q
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT") and 'FROM "courses_courseregistration"' in q["sql"]
        ]
        self.assertEqual(len(registration_reads), 1)
        intent = JobIntent.objects.get(handler=CONFIRMED_FOLLOWUPS_HANDLER)
        self.assertEqual(intent.payload, {"registration_id": registration.pk})
        account.refresh_from_db()
        self.assertFalse(account.newsletter_subscribed)
        self.assertEqual(self.seat_events(account), set())

        with self.captureOnCommitCallbacks(execute=True):
            for callback in callbacks:
                callback()
        account.refresh_from_db()
        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertTrue(account.newsletter_subscribed)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})

    def test_repeat_click_reads_once_and_writes_nothing(self):
        account, registration = self.pending_member_registration()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(self.confirm_url(registration))
        with CaptureQueriesContext(connection) as queries:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.client.get(self.confirm_url(registration))
        self.assertContains(response, "already confirmed")
        self.assertEqual(_writes(queries.captured_queries), [])
        self.assertEqual(callbacks, [])
        self.assertNotIn("_dtc_rw", response.cookies)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRMED_FOLLOWUPS_HANDLER).count(), 1)

    def test_signed_in_click_builds_the_invite_link_without_a_cohort_read(self):
        """Intake 59a84e14: the standby lookup joins the cohort and its family.

        The signed-in owner's page links the cohort's "Invite friends" page;
        that link used to cost one more primary read of the cohort.
        """

        _account, registration = self.pending_member_registration()
        with CaptureQueriesContext(connection) as queries:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.get(self.confirm_url(registration))
        self.assertContains(response, "Your email is confirmed")
        self.assertContains(
            response, reverse("cohort_referrals", args=[self.family.slug, self.cohort.identifier])
        )
        cohort_reads = [
            q["sql"]
            for q in queries.captured_queries
            if q["sql"].startswith("SELECT") and 'FROM "courses_cohort"' in q["sql"]
        ]
        self.assertEqual(cohort_reads, [])

        # A repeat click (settled by the standby read alone) links it too.
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.confirm_url(registration))
        self.assertContains(
            response, reverse("cohort_referrals", args=[self.family.slug, self.cohort.identifier])
        )
        self.assertFalse(
            [q for q in queries.captured_queries if 'FROM "courses_cohort"' in q["sql"]]
        )

    def test_registration_on_another_cohort_still_links_its_own_cohort(self):
        from courses.models import Cohort

        _account, registration = self.pending_member_registration()
        other = Cohort.objects.create(
            course=self.family,
            slug="flow-zoomcamp-2026",
            title="Flow Zoomcamp 2026",
            description="x",
            year=2026,
        )
        CourseRegistration.objects.filter(pk=registration.pk).update(course=other)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(self.confirm_url(registration))
        self.assertContains(
            response, reverse("cohort_referrals", args=[self.family.slug, other.identifier])
        )

    def test_stale_standby_row_falls_back_to_the_locked_decision(self):
        _account, registration = self.pending_member_registration()
        stale = CourseRegistration.objects.get(pk=registration.pk)
        token = registration.email_confirmation_token
        # Another click confirmed it after the standby read.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(
                confirm_registration_by_token(CourseRegistration, token)[1], "confirmed"
            )
        self.assertFalse(stale.email_confirmed)
        self.assertFalse(_confirm_seen(CourseRegistration, stale, token, stale.created_at))
        with patch("courses.registration_confirmation._standby_lookup", return_value=stale):
            outcome = confirm_registration_by_token(CourseRegistration, token)[1]
        self.assertEqual(outcome, "already_confirmed")
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRMED_FOLLOWUPS_HANDLER).count(), 1)

    def test_rotated_token_is_not_confirmed_from_the_standby_copy(self):
        _account, registration = self.pending_member_registration()
        old_token = registration.email_confirmation_token
        stale = CourseRegistration.objects.get(pk=registration.pk)
        CourseRegistration.objects.filter(pk=registration.pk).update(
            email_confirmation_token=generate_confirmation_token()
        )
        self.assertFalse(_confirm_seen(CourseRegistration, stale, old_token, stale.created_at))
        registration.refresh_from_db()
        self.assertFalse(registration.email_confirmed)
        self.assertEqual(confirm_registration_by_token(CourseRegistration, old_token)[1], "invalid")

    def test_ttl_caches_cleared_inline_and_count_mark_left_to_the_job(self):
        _account, registration = self.pending_member_registration()
        with (
            patch("core.ttl_cache.invalidate_ttl_caches_for_model") as invalidate,
            patch("core.page_cache.note_model_write") as note,
        ):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.client.get(self.confirm_url(registration))
            invalidate.assert_called_once_with(CourseRegistration)
            note.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                for callback in callbacks:
                    callback()
            note.assert_called_with(CourseRegistration)

    def test_confirm_without_account_or_newsletter_still_confirms_the_address_in_the_job(self):
        # Intake 196ce58e: every first click writes the follow-up intent, which
        # confirms the address; the job carries the count mark as before.
        _account, registration = self.pending_member_registration()
        CourseRegistration.objects.filter(pk=registration.pk).update(
            user=None, accepted_newsletter=False
        )
        with patch("core.page_cache.note_model_write") as note:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.client.get(self.confirm_url(registration))
            self.assertContains(response, "Your email is confirmed")
            note.assert_not_called()
            intent = JobIntent.objects.get(handler=CONFIRMED_FOLLOWUPS_HANDLER)
            self.assertEqual(intent.payload, {"registration_id": registration.pk})
            with self.captureOnCommitCallbacks(execute=True):
                for callback in callbacks:
                    callback()
            note.assert_called_with(CourseRegistration)
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRMED_FOLLOWUPS_HANDLER).count(), 1)
        from courses.services.email_verification import is_confirmed

        self.assertTrue(is_confirmed(registration.email_normalized))

    def test_locked_fallback_sends_no_save_signal_and_defers_the_count_mark(self):
        """A click the standby cannot settle confirms on the locked path.

        Same outcome, enrollment and follow-up job as the fast path, and the
        same request-thread work: no ``save()`` (whose ``post_save`` queued
        the count mark after commit on the request thread), TTL caches
        cleared inline, count mark in the job.
        """

        account, registration = self.pending_member_registration()
        token = registration.email_confirmation_token
        sent = []

        def receiver(sender, **kwargs):
            sent.append(sender)

        post_save.connect(receiver, sender=CourseRegistration, weak=False)
        self.addCleanup(post_save.disconnect, receiver, sender=CourseRegistration)
        with (
            patch("courses.registration_confirmation._standby_lookup", return_value=None),
            patch("core.ttl_cache.invalidate_ttl_caches_for_model") as invalidate,
            patch("core.page_cache.note_model_write") as note,
        ):
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                response = self.client.get(self.confirm_url(registration))
            self.assertContains(response, "Your email is confirmed")
            self.assertEqual(sent, [])
            invalidate.assert_called_once_with(CourseRegistration)
            note.assert_not_called()
            with self.captureOnCommitCallbacks(execute=True):
                for callback in callbacks:
                    callback()
            note.assert_called_with(CourseRegistration)
        registration.refresh_from_db()
        account.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertIsNotNone(registration.email_confirmation_confirmed_at)
        self.assertTrue(account.newsletter_subscribed)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        self.assertEqual(JobIntent.objects.filter(handler=CONFIRMED_FOLLOWUPS_HANDLER).count(), 1)
        with patch("courses.registration_confirmation._standby_lookup", return_value=None):
            self.assertEqual(
                confirm_registration_by_token(CourseRegistration, token)[1], "already_confirmed"
            )

    def _seed_member_home(self, *accounts):
        from courses.services.member_home_cache import _backend, member_home_key

        backend = _backend()
        for account in accounts:
            backend.set(member_home_key(account.pk), {"user": account.pk}, 45)
        return lambda account: backend.get(member_home_key(account.pk))

    def test_confirm_clears_the_members_cached_home_inline_and_after_commit(self):
        """Intake 7e1c92f6: no post_save on the flip, so both paths drop it by hand."""

        stranger = self.member("stranger@example.com")
        for standby in (True, False):
            with self.subTest(standby_path=standby):
                CourseRegistration.objects.all().delete()
                account, registration = self.pending_member_registration(
                    f"member-{standby}@example.com"
                )
                entry = self._seed_member_home(account, stranger)
                lookup = (
                    patch("courses.registration_confirmation._standby_lookup", return_value=None)
                    if not standby
                    else nullcontext()
                )
                with lookup:
                    with self.captureOnCommitCallbacks(execute=False) as callbacks:
                        response = self.client.get(self.confirm_url(registration))
                self.assertContains(response, "Your email is confirmed")
                self.assertIsNone(entry(account))
                # An entry a concurrent request rebuilt before commit is
                # dropped again once the confirmation commits.
                self._seed_member_home(account)
                with self.captureOnCommitCallbacks(execute=True):
                    for callback in callbacks:
                        callback()
                self.assertIsNone(entry(account))
                self.assertIsNotNone(entry(stranger))

    def test_address_cascade_clears_the_members_cached_home(self):
        from django.utils import timezone

        from courses.services import email_verification

        account, registration = self.pending_member_registration()
        CourseRegistration.objects.filter(pk=registration.pk).update(
            email_confirmation_sent_at=timezone.now()
        )
        stranger = self.member("stranger@example.com")
        entry = self._seed_member_home(account, stranger)
        # Checked before the commit callbacks run: the follow-up job's account
        # write would clear the entry later anyway, and hide a missing drop.
        with self.captureOnCommitCallbacks(execute=False):
            done = email_verification.confirm_address(
                registration.email, method="registration_link"
            )
            self.assertEqual(done["registrations"], [registration.pk])
            self.assertIsNone(entry(account))
            self.assertIsNotNone(entry(stranger))

    def test_registration_save_clears_the_members_cached_home(self):
        account, registration = self.pending_member_registration()
        stranger = self.member("stranger@example.com")
        entry = self._seed_member_home(account, stranger)
        registration.status = CourseRegistration.Status.REJECTED
        registration.save(update_fields=["status"])
        self.assertIsNone(entry(account))
        self.assertIsNotNone(entry(stranger))

    def test_registration_save_receivers_are_only_the_global_caches(self):
        """Both confirm paths replace ``save()``'s ``post_save`` by hand.

        They clear the TTL caches and the member's cached home and leave the
        count mark to the job; a new receiver for registrations must be added
        there too.
        """

        sync_receivers, async_receivers = post_save._live_receivers(CourseRegistration)
        names = sorted(
            f"{r.__module__}.{r.__qualname__}" for r in [*sync_receivers, *async_receivers]
        )
        self.assertEqual(
            names,
            [
                "core.apps.CoreConfig.ready.<locals>._handle_ttl_cache_write",
                "core.page_cache._handle_model_write",
                "courses.services.learner_state._on_learner_row_write",
                "courses.services.member_home_cache._on_member_row_write",
            ],
        )

    def test_dispatch_failure_runs_followups_after_commit(self):
        account, registration = self.pending_member_registration()
        with patch("community_base.jobs.dispatch_after_commit", side_effect=RuntimeError("down")):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.get(self.confirm_url(registration))
        self.assertContains(response, "Your email is confirmed")
        account.refresh_from_db()
        self.assertTrue(account.newsletter_subscribed)

    def test_followup_job_is_idempotent(self):
        account, registration = self.pending_member_registration()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(self.confirm_url(registration))
        seats = set(self.seats(account).values_list("pk", flat=True))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(run_confirmed_followups(registration.pk), "done")
        self.assertEqual(set(self.seats(account).values_list("pk", flat=True)), seats)
        self.assertEqual(run_confirmed_followups(registration.pk + 999), "skipped")

    def test_unconfirmed_registration_job_does_nothing(self):
        account, registration = self.pending_member_registration()
        self.assertEqual(run_confirmed_followups(registration.pk), "skipped")
        account.refresh_from_db()
        self.assertFalse(account.newsletter_subscribed)
        self.assertEqual(self.seat_events(account), set())
