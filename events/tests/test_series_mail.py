"""Automatic series and cohort mail through the site's real durable jobs."""

from __future__ import annotations

from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.events.audiences import INVITE_AUDIENCES_HANDLER
from community_base.events.models import (
    Event,
    EventAudienceInvitation,
    EventRegistration,
    EventSeries,
)
from community_base.events.registration import (
    cancel_series_registration,
    record_series_opt_out,
    register_for_series,
)
from community_base.events.services import attach_event_to_series, publish_event
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import run_intent
from community_base.mail import send
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import BATCH_SEND_PATH, RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.test import TestCase
from django.utils import timezone
from requests.exceptions import ConnectionError

from accounts.models import User
from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from event_registrants.models import CohortSignupEvents, EventCohort
from event_registrants.registrant_mail import CONFIRMED_PURPOSE, event_page_url
from event_registrants.signup_events import HANDLER as COHORT_SIGNUP_HANDLER
from event_registrants.signup_events import queue_signup_events
from events.series_mail import (
    BATCH_HANDLER,
    COHORT_SESSION_INVITATION,
    SERIES_REGISTERED,
    SERIES_SESSION_ADDED,
)
from events.tests.cohort_fixtures import make_event
from test_support.course_catalog import make_cohort, make_family


class SeriesMailTests(TestCase):
    cohort: Cohort
    other_cohort: Cohort
    campaign: RegistrationCampaign
    series: EventSeries
    link: CohortSignupEvents

    @classmethod
    def setUpTestData(cls):
        family = make_family("synthetic-news-course", "Synthetic news course")
        cls.cohort = make_cohort(family, 2027)
        cls.other_cohort = make_cohort(family, 2026)
        cls.campaign = RegistrationCampaign.objects.create(
            slug="synthetic-news-course", title="News course", current_course=cls.cohort
        )
        cls.series = EventSeries.objects.create(name="News course sessions")
        cls.link = CohortSignupEvents.objects.create(cohort=cls.cohort, event_series=cls.series)

    def setUp(self):
        super().setUp()
        self.relay = FakeRelay()
        relay_client = RelayMailClient(
            "https://relay.example.invalid", "relay-test-key", transport=self.relay
        )
        relay = patch(
            "community_base.mail.backends.relay.configured_client", return_value=relay_client
        )
        relay.start()
        self.addCleanup(relay.stop)

    def _mail_backend(self):
        return self.settings(
            COMMUNITY_BASE={
                **settings.COMMUNITY_BASE,
                "MAIL_BACKEND": "relay",
                "RELAY_AUDIENCE": "dtc",
                "RELAY_CLIENT": "dtc-website",
            }
        )

    def _signup(self, name, *, user=None, email=None, cohort=None, **extra):
        values = {
            "campaign": self.campaign,
            "course": self.cohort if cohort is None else cohort,
            "user": user,
            "email": email or f"{name}@example.invalid",
            "name": name,
            "country": "Germany",
            "region": "Europe",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "status": CourseRegistration.Status.APPROVED,
            "email_confirmed": True,
        }
        return CourseRegistration.objects.create(**(values | extra))

    def _draft(self):
        event = make_event("A new synthetic session")
        Event.objects.filter(pk=event.pk).update(
            status="draft", published_at=None, event_series=self.series, series_position=1
        )
        event.refresh_from_db()
        return event

    def _capture_invitations(self, event):
        intent = JobIntent.objects.get(handler=INVITE_AUDIENCES_HANDLER, payload__event_id=event.pk)
        self.assertEqual(run_intent(intent.pk), "succeeded")

    def _batch(self, purpose):
        return JobIntent.objects.get(handler=BATCH_HANDLER, payload__purpose=purpose)

    def _run_batch(self, purpose):
        with self._mail_backend():
            self.assertEqual(run_intent(self._batch(purpose).pk), "succeeded")

    def test_registration_replay_sends_one_summary_and_explicit_rejoin_sends_another(self):
        member = User.objects.create_user(username="standing", email="standing@example.invalid")
        for _ in range(2):
            with self.captureOnCommitCallbacks(execute=True):
                register_for_series(self.series, member)
        summary = EmailDelivery.objects.get(purpose=SERIES_REGISTERED)
        self.assertEqual(summary.recipient_user, member)
        self.assertTrue(summary.context_data["series_url"].endswith(f"/series/{self.series.slug}"))

        cancel_series_registration(self.series, member)
        with self.captureOnCommitCallbacks(execute=True):
            register_for_series(self.series, member)
        self.assertEqual(EmailDelivery.objects.filter(purpose=SERIES_REGISTERED).count(), 2)

    def test_publish_sends_one_scoped_batch_per_audience_and_no_direct_sends(self):
        member = User.objects.create_user(username="standing", email="Standing@example.invalid")
        EmailAddress.objects.create(user=member, email=member.email, verified=True)
        register_for_series(self.series, member)
        self._signup("standing", user=member, email="STANDING@example.invalid")
        self._signup("first")
        self._signup("second")
        self._signup("other", cohort=self.other_cohort)
        self._signup("unconfirmed", email_confirmed=False)
        self._signup("rejected", status=CourseRegistration.Status.REJECTED)
        inactive = User.objects.create_user(
            username="inactive", email="inactive@example.invalid", is_active=False
        )
        self._signup("inactive", user=inactive)
        User.objects.create_user(
            username="opted", email="opted@example.invalid", email_course_updates=False
        )
        # An earlier accountless signup still respects the matching account's opt-out.
        self._signup("opted")
        self.relay.batch_suppressed["second@example.invalid"] = "hard_bounced"

        event = publish_event(self._draft())
        self._capture_invitations(event)
        self._run_batch(SERIES_SESSION_ADDED)
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(
            [call.url.rsplit(".invalid", 1)[1] for call in self.relay.calls],
            [BATCH_SEND_PATH, BATCH_SEND_PATH],
        )
        batches = {batch["template_key"]: batch for batch in self.relay.batches}
        for purpose, expected in (
            (SERIES_SESSION_ADDED, {"standing@example.invalid"}),
            (COHORT_SESSION_INVITATION, {"first@example.invalid", "second@example.invalid"}),
        ):
            batch = batches[purpose]
            self.assertEqual((batch["audience"], batch["client"]), ("dtc", "dtc-website"))
            self.assertEqual({row["email"] for row in batch["members"]}, expected)
            self.assertEqual(batch["context"]["event_url"], event_page_url(event))

        self.assertEqual(
            set(
                EventRegistration.objects.filter(event=event).values_list(
                    "normalized_email", flat=True
                )
            ),
            {"standing@example.invalid"},
        )
        self.assertEqual(
            dict(event.audience_invitations.values_list("recipient_email", "status")),
            {
                "first@example.invalid": EventAudienceInvitation.Status.QUEUED,
                "second@example.invalid": EventAudienceInvitation.Status.SUPPRESSED,
                "opted@example.invalid": EventAudienceInvitation.Status.SUPPRESSED,
            },
        )
        self.assertEqual(
            event.audience_invitations.get(recipient_email="second@example.invalid").reason,
            "hard_bounced",
        )
        self.assertEqual(
            event.audience_invitations.get(recipient_email="opted@example.invalid").reason,
            "preference_suppressed",
        )

    def test_attach_deduplicates_an_equivalent_legacy_confirmation(self):
        self._signup("already")
        self._signup("new")
        event = make_event("A published session")
        send(
            CONFIRMED_PURPOSE,
            "ALREADY@example.invalid",
            {"event_url": event_page_url(event).rsplit("/", 1)[0] + "/old-slug"},
            "previous-confirmation:1",
            enqueue=False,
        )

        event = attach_event_to_series(event, self.series)
        self._capture_invitations(event)
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(
            [member["email"] for member in self.relay.batches[0]["members"]],
            ["new@example.invalid"],
        )
        self.assertEqual(
            event.audience_invitations.get(recipient_email="already@example.invalid").status,
            EventAudienceInvitation.Status.SKIPPED,
        )
        self.assertFalse(event.registrations.exists())

    def test_capacity_blocked_standing_member_still_receives_one_cohort_invitation(self):
        capacity_blocked = User.objects.create_user(
            username="waiting", email="waiting@example.invalid"
        )
        skip = User.objects.create_user(username="skip", email="skip@example.invalid")
        seated = User.objects.create_user(username="seated", email="seated@example.invalid")
        for member in (capacity_blocked, skip, seated):
            EmailAddress.objects.create(user=member, email=member.email, verified=True)
            register_for_series(self.series, member)
            self._signup(member.username, user=member, email=member.email)

        event = self._draft()
        Event.objects.filter(pk=event.pk).update(max_participants=1)
        EventRegistration.objects.create(
            event=event,
            user=seated,
            original_email=seated.email,
            normalized_email=seated.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        self.assertTrue(record_series_opt_out(skip, event))
        event = publish_event(event)
        self._capture_invitations(event)
        self._run_batch(COHORT_SESSION_INVITATION)
        publish_event(event)

        self.assertEqual(list(event.registrations.values_list("user_id", flat=True)), [seated.pk])
        self.assertEqual(
            list(event.audience_invitations.values_list("recipient_email", flat=True)),
            [capacity_blocked.email],
        )
        self.assertEqual(len(self.relay.batches), 1)
        self.assertEqual(
            [member["email"] for member in self.relay.batches[0]["members"]],
            [capacity_blocked.email],
        )

    def test_skip_seat_and_equivalent_mail_after_capture_win_over_pending_invitation(self):
        skip = User.objects.create_user(username="skip", email="skip@example.invalid")
        self._signup("skip", user=skip, email=skip.email)
        self._signup("late-seat")
        self._signup("already")
        self._signup("eligible")
        event = publish_event(self._draft())
        self._capture_invitations(event)

        register_for_series(self.series, skip)
        self.assertTrue(record_series_opt_out(skip, event))
        EventRegistration.objects.create(
            event=event,
            original_email="Late-Seat@example.invalid",
            normalized_email="late-seat@example.invalid",
            status=EventRegistration.Status.CONFIRMED,
        )
        send(
            CONFIRMED_PURPOSE,
            "already@example.invalid",
            {"event_url": event_page_url(event)},
            "late-confirmation:1",
            enqueue=False,
        )
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(
            [member["email"] for member in self.relay.batches[0]["members"]],
            ["eligible@example.invalid"],
        )

    def test_delayed_course_signup_job_only_seats_occurrences_from_signup_time(self):
        attendee = User.objects.create_user(username="delayed", email="delayed@example.invalid")
        existing = make_event("Session known at signup", fields={"event_series": self.series})
        newly_attached = make_event("Existing session attached after signup")
        signup = self._signup("delayed", user=attendee, email=attendee.email)
        queue_signup_events(signup, stage="confirmed")

        newly_attached = attach_event_to_series(newly_attached, self.series)
        self._capture_invitations(newly_attached)
        self._run_batch(COHORT_SESSION_INVITATION)
        signup_job = JobIntent.objects.get(handler=COHORT_SIGNUP_HANDLER)
        self.assertEqual(run_intent(signup_job.pk), "succeeded")

        attendee_seats = EventRegistration.objects.filter(user=attendee)
        self.assertEqual(list(attendee_seats.values_list("event_id", flat=True)), [existing.pk])
        confirmation = EmailDelivery.objects.get(purpose=CONFIRMED_PURPOSE)
        self.assertEqual(confirmation.context_data["event_url"], event_page_url(existing))
        invitation = EmailDelivery.objects.get(purpose=COHORT_SESSION_INVITATION)
        self.assertEqual(invitation.context_data["event_url"], event_page_url(newly_attached))

    def test_delayed_invitation_does_not_target_a_signup_confirmed_after_publication(self):
        attendee = User.objects.create_user(username="delayed", email="delayed@example.invalid")
        pending = self._signup(
            "delayed", user=attendee, email=attendee.email, email_confirmed=False
        )
        event = publish_event(self._draft())
        pending.email_confirmed = True
        pending.save(update_fields=["email_confirmed"])
        queue_signup_events(pending, stage="confirmed")

        self._capture_invitations(event)
        self.assertFalse(EmailDelivery.objects.filter(purpose=COHORT_SESSION_INVITATION).exists())
        signup_job = JobIntent.objects.get(handler=COHORT_SIGNUP_HANDLER)
        self.assertEqual(run_intent(signup_job.pk), "succeeded")
        self.assertTrue(EventRegistration.objects.filter(user=attendee, event=event).exists())
        self.assertTrue(EmailDelivery.objects.filter(purpose=CONFIRMED_PURPOSE).exists())

    def test_relay_retry_after_ambiguous_response_reuses_batch_and_member_keys(self):
        self._signup("first")
        self._signup("second")
        event = publish_event(self._draft())
        self._capture_invitations(event)
        job = self._batch(COHORT_SESSION_INVITATION)
        request = self.relay.request

        def response_lost(*args, **kwargs):
            request(*args, **kwargs)
            raise ConnectionError("synthetic connection closed after Relay queued the batch")

        with self._mail_backend(), patch.object(self.relay, "request", side_effect=response_lost):
            self.assertEqual(run_intent(job.pk), "failed")
        job.refresh_from_db()
        self.assertEqual(job.status, JobIntent.Status.FAILED)
        self.assertEqual(job.last_error, "relay_mail_unavailable")
        JobIntent.objects.filter(pk=job.pk).update(available_at=timezone.now())
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(self.relay.batches, [self.relay.batches[0]] * 2)
        self.assertEqual(len(self.relay.messages), 2)
        self.assertEqual(
            EmailDelivery.objects.filter(job=job, state=EmailDelivery.State.QUEUED).count(), 2
        )

    def test_unlinked_cohort_between_capture_and_send_is_suppressed(self):
        self._signup("first")
        event = publish_event(self._draft())
        self._capture_invitations(event)
        CohortSignupEvents.objects.filter(pk=self.link.pk).update(event_series=None)
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(self.relay.batches, [])
        self.assertEqual(
            event.audience_invitations.get().status, EventAudienceInvitation.Status.SUPPRESSED
        )

    def test_future_legacy_published_session_keeps_the_queued_cohort_invitation(self):
        self._signup("eligible")
        event = publish_event(self._draft())
        self._capture_invitations(event)
        Event.objects.filter(pk=event.pk).update(status="completed")

        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(len(self.relay.batches), 1)
        batch = self.relay.batches[0]
        self.assertEqual(
            [member["email"] for member in batch["members"]], ["eligible@example.invalid"]
        )
        self.assertEqual(batch["context"]["event_url"], event_page_url(event))

    def test_explicit_cohort_is_selected_before_deduplicating_linked_cohorts(self):
        CohortSignupEvents.objects.create(cohort=self.other_cohort, event_series=self.series)
        self._signup("current")
        self._signup("previous", cohort=self.other_cohort)
        self._signup("shared")
        other_campaign = RegistrationCampaign.objects.create(
            slug="synthetic-old-cohort", title="Old news course", current_course=self.other_cohort
        )
        self._signup("shared", cohort=self.other_cohort, campaign=other_campaign)
        event = self._draft()
        EventCohort.objects.create(event=event, cohort=self.other_cohort)

        self._capture_invitations(publish_event(event))
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(
            {member["email"] for member in self.relay.batches[0]["members"]},
            {"previous@example.invalid", "shared@example.invalid"},
        )
        self.assertEqual(self.relay.batches[0]["context"]["cohort_name"], self.other_cohort.title)

    def test_explicit_cohort_reassignment_after_capture_suppresses_wrong_cohort(self):
        self._signup("first")
        event = publish_event(self._draft())
        self._capture_invitations(event)
        EventCohort.objects.create(event=event, cohort=self.other_cohort)
        self._run_batch(COHORT_SESSION_INVITATION)

        self.assertEqual(self.relay.batches, [])
        self.assertEqual(event.audience_invitations.get().reason, "recipient_no_longer_eligible")

    def test_level_gated_session_does_not_invite_a_confirmed_guest(self):
        self._signup("guest")
        event = self._draft()
        Event.objects.filter(pk=event.pk).update(required_level=5)
        self._capture_invitations(publish_event(event))

        self.assertFalse(JobIntent.objects.filter(handler=BATCH_HANDLER).exists())
        self.assertEqual(
            event.audience_invitations.get().status, EventAudienceInvitation.Status.SKIPPED
        )


class SeriesBatchBindingBudgetTests(TestCase):
    """Freezing a batch binds every invitation in two statements, not N saves.

    ``_queue_batch`` used to save each invitation in its own UPDATE inside
    ``POST /internal/jobs/run``; audiences of hundreds of recipients paid
    hundreds of primary round trips.
    """

    def test_binding_a_batch_costs_two_statements(self):
        from events.series_mail import _bind_invitations_bulk

        event = make_event("Binding budget session")
        pairs = []
        for index in range(6):
            delivery = send(
                COHORT_SESSION_INVITATION,
                f"bind-{index}@example.invalid",
                {"event_title": event.title},
                f"bind-budget:{index}",
                category="course-updates",
                enqueue=False,
            )
            invitation = EventAudienceInvitation.objects.create(
                event=event,
                audience_key="cohort:1",
                audience_label="Budget cohort",
                recipient_email=f"bind-{index}@example.invalid",
                status=EventAudienceInvitation.Status.PENDING,
            )
            pairs.append((invitation.pk, delivery))

        with self.assertNumQueries(2):
            _bind_invitations_bulk(pairs)

        self.assertEqual(
            EventAudienceInvitation.objects.filter(
                status=EventAudienceInvitation.Status.QUEUED
            ).count(),
            6,
        )

    def test_skipped_batch_members_are_suppressed_per_reason_not_per_member(self):
        from events.series_mail import _suppress_invitations

        event = make_event("Skipped budget session")
        deliveries = []
        for index in range(5):
            delivery = send(
                COHORT_SESSION_INVITATION,
                f"skip-{index}@example.invalid",
                {"event_title": event.title},
                f"skip-budget:{index}",
                category="course-updates",
                enqueue=False,
            )
            EventAudienceInvitation.objects.create(
                event=event,
                audience_key="cohort:1",
                audience_label="Budget cohort",
                recipient_email=f"skip-{index}@example.invalid",
                status=EventAudienceInvitation.Status.QUEUED,
                delivery=delivery,
            )
            deliveries.append(delivery.pk)

        with self.assertNumQueries(1):
            _suppress_invitations(deliveries, reason="hard_bounced")

        self.assertEqual(
            EventAudienceInvitation.objects.filter(
                status=EventAudienceInvitation.Status.SUPPRESSED, reason="hard_bounced"
            ).count(),
            5,
        )
