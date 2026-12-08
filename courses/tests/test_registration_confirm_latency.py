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
        account = self.member(email, newsletter_subscribed=False)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page, "accepted_newsletter": "on"})
        return account, CourseRegistration.objects.get(user=account)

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

    def test_conditional_update_still_sends_post_save(self):
        _account, registration = self.pending_member_registration()
        seen = []

        def receiver(sender, instance, update_fields, **kwargs):
            if sender is CourseRegistration and instance.pk == registration.pk:
                seen.append(set(update_fields or ()))

        post_save.connect(receiver, weak=False, dispatch_uid="test-confirm-post-save")
        try:
            with self.captureOnCommitCallbacks(execute=True):
                self.client.get(self.confirm_url(registration))
        finally:
            post_save.disconnect(dispatch_uid="test-confirm-post-save")
        self.assertIn({"email_confirmed", "email_confirmation_confirmed_at"}, seen)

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
