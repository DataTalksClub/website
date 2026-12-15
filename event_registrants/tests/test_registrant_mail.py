"""A confirmed seat hears "you're registered" once and gets reminders; imports get nothing."""

from __future__ import annotations

import importlib
from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.events.models import Event, EventRegistration, EventReminder
from community_base.events.reminder_engine import format_reminder_content
from community_base.events.reminders import claim_due_reminders
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from course_management.public_urls import slack_join_url
from event_registrants import host_reminders, registrant_mail
from event_registrants.models import DefaultEventHost, EventOperatorConfig
from events.admin_services import _sync_event_speakers, serialize_admin_event
from events.identity import create_event_identity
from onboarding.tests.helpers import answered_member
from test_support.event_pictures import TEST_EVENT_PICTURE

JOIN_URL = "https://example.invalid/zoom/j/123?pwd=synthetic"


class RegistrantMailTestCase(TestCase):
    def setUp(self) -> None:
        self.starts_at = (timezone.now() + timedelta(days=3)).replace(microsecond=0)
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="A Zoom session",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=self.starts_at,
        )
        Event.objects.filter(pk=self.event.pk).update(platform="zoom", zoom_join_url=JOIN_URL)
        self.event.refresh_from_db()
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"

    def confirmed_mail(self):
        return EmailDelivery.objects.filter(purpose=registrant_mail.CONFIRMED_PURPOSE)

    def guest_link(self, email: str, *, newsletter_consent: bool | None = True):
        """A guest's pending seat whose confirmation link went out before #670.

        New visitors now go through the onboarding engine; links already sent
        by the old email form keep working until they expire.
        """

        from events.identity import canonical_detail_path
        from events.registration import EVENT_VERIFICATION_TTL, send_seat_verification

        registration = EventRegistration.objects.create(
            event=self.event,
            original_email=email,
            normalized_email=email,
            status=EventRegistration.Status.PENDING_VERIFICATION,
            verification_expires_at=timezone.now() + EVENT_VERIFICATION_TTL,
            newsletter_consent=newsletter_consent,
            newsletter_consent_version="synthetic" if newsletter_consent else "",
            newsletter_consent_source="event-registration" if newsletter_consent else "",
            newsletter_consented_at=timezone.now() if newsletter_consent else None,
        )
        send_seat_verification(registration, self.event, canonical_detail_path(self.event))
        return registration

    def seat(self, email: str, *, status=EventRegistration.Status.CONFIRMED, **extra):
        return EventRegistration.objects.create(
            event=self.event,
            original_email=email,
            normalized_email=email,
            status=status,
            verified_at=extra.pop("verified_at", timezone.now() - timedelta(days=5)),
            **extra,
        )


class ConfirmationTests(RegistrantMailTestCase):
    def test_one_click_registration_sends_the_confirmation_once_with_the_join_link(self) -> None:
        member = get_user_model().objects.create_user(
            username="member",
            email="member@example.invalid",
            password="pw",
            preferred_timezone="America/New_York",
        )
        member.newsletter_subscribed = True
        member.save(update_fields=["newsletter_subscribed"])
        answered_member(member)
        # One click needs an address confirmed by one of our links (intake
        # 223bd9d8); ``test_first_touch`` pins the unconfirmed member.
        from courses.models.email_verification import EmailVerification

        EmailVerification.objects.create(
            email_normalized="member@example.invalid", confirmed_at=timezone.now()
        )
        self.client.force_login(member)

        self.client.post(f"{self.path}/register")
        self.client.post(f"{self.path}/register")

        delivery = self.confirmed_mail().get()
        self.assertEqual(delivery.recipient_email, "member@example.invalid")
        context = delivery.context_data
        self.assertEqual(context["join_url"], JOIN_URL)
        self.assertEqual(context["event_title"], "A Zoom session")
        self.assertIn("(America/New_York)", context["event_when"])
        self.assertTrue(context["event_url"].endswith(self.path))
        self.assertTrue(context["calendar_url"].startswith("https://calendar.google.com/"))

    def test_one_click_confirmation_carries_the_ics_calendar_invite(self) -> None:
        """The confirmation is a real calendar invite (t4430u, AISL parity)."""

        from icalendar import Calendar as ICalCalendar

        member = get_user_model().objects.create_user(
            username="ics_member",
            email="ics_member@example.invalid",
            password="pw",
        )
        member.newsletter_subscribed = True
        member.save(update_fields=["newsletter_subscribed"])
        answered_member(member)
        from courses.models.email_verification import EmailVerification

        EmailVerification.objects.create(
            email_normalized="ics_member@example.invalid", confirmed_at=timezone.now()
        )
        self.client.force_login(member)

        self.client.post(f"{self.path}/register")

        delivery = self.confirmed_mail().get()
        calendar = delivery.transport_options.get("calendar_alternative")
        self.assertIsNotNone(calendar)
        assert calendar is not None
        self.assertEqual(calendar["method"], "REQUEST")
        invite = ICalCalendar.from_ical(calendar["content"])
        self.assertEqual(str(invite.get("method")), "REQUEST")
        vevent = invite.walk("VEVENT")[0]
        self.assertEqual(str(vevent.get("uid")), f"event-{self.event.public_id}@datatalks.club")
        self.assertIn("ics_member@example.invalid", str(vevent.get("attendee")))

    def test_an_old_guest_link_gets_the_join_link_only_after_confirming(self) -> None:
        self.guest_link("guest@example.invalid")
        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        self.assertNotIn(JOIN_URL, str(verify.context_data))
        self.assertFalse(self.confirmed_mail().exists())

        verify_url = verify.context_data["verify_url"]
        # The click queues one durable job; the worker (sync here) sends the mail.
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])

        delivery = self.confirmed_mail().get()
        self.assertEqual(delivery.context_data["join_url"], JOIN_URL)
        self.assertIn("(Europe/Berlin)", delivery.context_data["event_when"])

    def test_an_imported_seat_is_never_confirmed_by_mail(self) -> None:
        registration = self.seat(
            "imported@example.invalid", acquisition_metadata={"source": "academy-sessions"}
        )

        self.assertIsNone(registrant_mail.send_registration_confirmed(registration))
        self.assertFalse(self.confirmed_mail().exists())

    def test_the_join_link_reaches_only_a_confirmed_seat_at_a_zoom_event(self) -> None:
        pending = self.seat(
            "pending@example.invalid", status=EventRegistration.Status.PENDING_VERIFICATION
        )
        confirmed = self.seat("confirmed@example.invalid")

        self.assertNotIn("join_url", registrant_mail.seat_context(pending))
        self.assertIsNone(registrant_mail.send_registration_confirmed(pending))
        self.assertEqual(registrant_mail.seat_context(confirmed)["join_url"], JOIN_URL)

        Event.objects.filter(pk=self.event.pk).update(platform="")
        confirmed.refresh_from_db()
        self.assertNotIn("join_url", registrant_mail.seat_context(confirmed))


class HostReminderTests(RegistrantMailTestCase):
    """The default host is a normal attendee: AI Shipping Labs' host registration."""

    def setUp(self) -> None:
        super().setUp()
        self.host = self.event.event_host_links.get().host
        self.user = get_user_model().objects.create_user(
            username="host", email="host@example.invalid"
        )
        self.address = EmailAddress.objects.create(
            user=self.user, email="Host@Example.invalid", verified=True, primary=True
        )
        DefaultEventHost.objects.create(host=self.host, email_address=self.address)

    def host_seat(self, event=None):
        return EventRegistration.objects.get(event=event or self.event, user=self.user)

    def host_mail(self, purpose):
        return EmailDelivery.objects.filter(purpose=purpose, recipient_user_id=self.user.pk)

    def test_a_published_event_seats_the_host_with_one_normal_confirmation(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            other = create_event_identity(
                title="Another event",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description="A published event.",
                starts_at=self.starts_at,
            )
        seat = self.host_seat(other)
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(seat.normalized_email, "host@example.invalid")
        self.assertEqual(seat.acquisition_metadata, {"source": host_reminders.SEAT_SOURCE})
        self.assertTrue(other.event_host_links.filter(host=self.host, role="host").exists())
        (confirmed,) = self.host_mail(registrant_mail.CONFIRMED_PURPOSE)
        self.assertEqual(confirmed.recipient_email, "host@example.invalid")
        self.assertEqual(
            confirmed.context_data,
            # Plus the Join DataTalks.Club Slack button (#670).
            {**registrant_mail.seat_context(seat), "slack_url": slack_join_url()},
        )

        # The worker's reconciliation, and a second publication save, add nothing.
        host_reminders.plan_host_reminders()
        with self.captureOnCommitCallbacks(execute=True):
            other.save()
        self.assertEqual(EventRegistration.objects.filter(event=other).count(), 1)
        self.assertEqual(other.event_host_links.filter(role="host").count(), 1)
        # The reconciliation also seated the host at the setUp event (one more
        # confirmation, for that seat); nothing was sent twice.
        self.assertEqual(self.host_mail(registrant_mail.CONFIRMED_PURPOSE).count(), 2)
        self.assertEqual(self.host_seat().acquisition_metadata["source"], "default-event-host")

    def test_the_host_link_is_not_a_speaker(self) -> None:
        host_reminders.assign_default_hosts()
        self.assertCountEqual(
            self.event.event_host_links.values_list("host_id", "role"),
            [(self.host.pk, "speaker"), (self.host.pk, "host")],
        )
        _sync_event_speakers(self.event, ["janedoe"])
        self.assertEqual(self.event.event_host_links.filter(role="host").count(), 1)
        self.assertEqual(len(serialize_admin_event(self.event)["speakers"]), 1)

    def test_steady_state_reconciliation_cost_is_constant(self) -> None:
        """A settled minute costs four reads, not per-host statements.

        The planner runs every minute inside ``POST /internal/jobs/run``.
        """

        host_reminders.assign_default_hosts()
        with self.assertNumQueries(4):
            self.assertEqual(host_reminders.assign_default_hosts(), 0)

    def test_idle_host_planner_tick_cost_is_constant_across_events_and_attendees(self) -> None:
        """An idle per-minute tick uses cheap read-only guards with no N+1 config lookups."""

        for idx in range(4):
            create_event_identity(
                title=f"Idle event {idx}",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description="Upcoming session outside reminder window.",
                starts_at=self.starts_at + timedelta(hours=idx + 1),
            )
            self.seat(f"attendee-{idx}@example.invalid")
        host_reminders.assign_default_hosts()
        idle_now = self.starts_at - timedelta(days=2)
        with self.assertNumQueries(6):
            self.assertEqual(host_reminders.plan_host_reminders(now=idle_now), 0)

    def test_a_host_already_registered_keeps_one_seat_and_gets_no_second_email(self) -> None:
        own = self.seat("host@example.invalid")
        cancelled_event = create_event_identity(
            title="Cancelled seat",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="A published event.",
            starts_at=self.starts_at,
        )
        EventRegistration.objects.create(
            event=cancelled_event,
            user=self.user,
            original_email="other@example.invalid",
            normalized_email="other@example.invalid",
            status=EventRegistration.Status.CANCELLED,
        )

        self.assertEqual(host_reminders.assign_default_hosts(), 0)

        self.assertEqual(EventRegistration.objects.filter(event=self.event).get(), own)
        self.assertEqual(EventRegistration.objects.filter(event=cancelled_event).count(), 1)
        self.assertFalse(self.host_mail(registrant_mail.CONFIRMED_PURPOSE).exists())
        self.assertFalse(EmailDelivery.objects.exists())

    def test_an_unverified_or_inactive_host_gets_the_link_but_no_seat(self) -> None:
        self.address.verified = False
        self.address.save(update_fields=["verified"])
        self.assertEqual(host_reminders.assign_default_hosts(), 0)
        self.assertTrue(self.event.event_host_links.filter(role="host").exists())
        self.assertFalse(EventRegistration.objects.exists())
        self.assertIsNone(host_reminders.host_seats())

    def test_assign_default_hosts_revalidates_stale_precheck_hosts_on_primary(self) -> None:
        stale_hosts = host_reminders.default_hosts()

        # Simulate replication lag: address verification revoked on primary after precheck.
        self.address.verified = False
        self.address.save(update_fields=["verified"])
        self.assertEqual(host_reminders.assign_default_hosts(hosts=stale_hosts), 0)
        self.assertFalse(EventRegistration.objects.exists())
        self.assertFalse(self.host_mail(registrant_mail.CONFIRMED_PURPOSE).exists())
        self.assertTrue(self.event.event_host_links.filter(role="host").exists())

        # Simulate replication lag: DefaultEventHost removed on primary after precheck.
        other = create_event_identity(
            title="Removed host event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="A published event.",
            starts_at=self.starts_at,
        )
        self.address.verified = True
        self.address.save(update_fields=["verified"])
        DefaultEventHost.objects.all().delete()
        self.assertEqual(
            host_reminders.assign_default_hosts(event_id=other.pk, hosts=stale_hosts), 0
        )
        self.assertFalse(EventRegistration.objects.filter(event=other).exists())
        self.assertFalse(other.event_host_links.filter(role="host").exists())
        self.assertFalse(self.host_mail(registrant_mail.CONFIRMED_PURPOSE).exists())

    def test_plan_host_reminders_revalidates_host_eligibility_on_primary(self) -> None:
        host_reminders.assign_default_hosts()
        stale_hosts = host_reminders.default_hosts()
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        real_default_hosts = host_reminders.default_hosts

        def lagged_default_hosts(*, using: str | None = "default"):
            if using is None:
                return stale_hosts
            return real_default_hosts(using=using)

        moment = self.starts_at - timedelta(hours=23, minutes=59)
        with patch.object(host_reminders, "default_hosts", side_effect=lagged_default_hosts):
            self.assertEqual(host_reminders.plan_host_reminders(now=moment), 0)
        self.assertFalse(EventReminder.objects.exists())
        self.assertFalse(JobIntent.objects.filter(handler=registrant_mail.SEND_HANDLER).exists())

    def test_drafts_and_past_events_get_no_seat(self) -> None:
        Event.objects.filter(pk=self.event.pk).update(status="draft")
        self.assertEqual(host_reminders.assign_default_hosts(), 0)
        Event.objects.filter(pk=self.event.pk).update(
            status="upcoming", start_datetime=timezone.now() - timedelta(hours=1)
        )
        self.assertEqual(host_reminders.assign_default_hosts(), 0)
        self.assertFalse(EventRegistration.objects.exists())

    def test_the_host_gets_the_attendee_reminders_through_the_attendee_path(self) -> None:
        attendee = self.seat("attendee@example.invalid")
        host_reminders.assign_default_hosts()
        seat = self.host_seat()

        before = self.starts_at - timedelta(hours=24, minutes=1)
        self.assertEqual(host_reminders.plan_host_reminders(now=before), 0)
        moment = self.starts_at - timedelta(hours=23, minutes=59)
        with self.captureOnCommitCallbacks(execute=False):
            self.assertEqual(host_reminders.plan_host_reminders(now=moment), 1)
            self.assertEqual(host_reminders.plan_host_reminders(now=moment), 0)
        # Only the host's seat was planned and claimed: no attendee bulk send.
        self.assertFalse(EventReminder.objects.filter(registration=attendee).exists())
        reminder = EventReminder.objects.get(registration=seat)
        self.assertEqual(reminder.interval, "24h")
        self.assertEqual(reminder.status, EventReminder.Status.CLAIMED)
        job = JobIntent.objects.get(handler=registrant_mail.SEND_HANDLER)
        self.assertEqual(job.payload, {"reminder_id": str(reminder.pk)})

        registrant_mail.send_reminder_job(None, job.payload)
        (sent,) = self.host_mail(registrant_mail.REMINDER_PURPOSE)
        self.assertEqual(sent.recipient_email, "host@example.invalid")
        context = registrant_mail.seat_context(seat)
        title, body = format_reminder_content(context["event_title"], "24h", context["event_when"])
        # Site wording ("starts tomorrow", the seat's join link) is unchanged;
        # the shared community-base reminder fields ride alongside it.
        self.assertEqual(
            sent.context_data,
            {
                **context,
                "starts_in": "tomorrow",
                "reminder_title": title,
                "reminder_body": body,
            },
        )
        self.assertEqual(sent.context_data["starts_in"], "tomorrow")
        self.assertEqual(sent.context_data["join_url"], JOIN_URL)
        self.assertEqual(
            sent.context_data["reminder_title"],
            f"Reminder: {context['event_title']} starts in 24 hours",
        )
        self.assertIn(context["event_when"], sent.context_data["reminder_body"])

        # The attendee planner, once activated, plans the same rows: the host's
        # reminder is not sent twice, the attendee gets theirs.
        registrant_mail.plan_due_reminders(now=moment)
        claimed = claim_due_reminders(at=moment)
        self.assertEqual([item.registration_id for item in claimed], [str(attendee.pk)])
        self.assertEqual(self.host_mail(registrant_mail.REMINDER_PURPOSE).count(), 1)

    def test_elapsed_reminders_are_not_replayed_and_a_cancelled_seat_gets_none(self) -> None:
        with patch.object(timezone, "now", return_value=self.starts_at - timedelta(hours=2)):
            host_reminders.assign_default_hosts()
        seat = self.host_seat()
        self.assertEqual(
            host_reminders.plan_host_reminders(now=self.starts_at - timedelta(minutes=30)), 0
        )
        self.assertEqual(
            host_reminders.plan_host_reminders(now=self.starts_at - timedelta(minutes=19)), 1
        )
        self.assertEqual(list(EventReminder.objects.values_list("interval", flat=True)), ["20m"])
        EventReminder.objects.all().delete()
        EventRegistration.objects.filter(pk=seat.pk).update(
            status=EventRegistration.Status.CANCELLED
        )
        self.assertEqual(
            host_reminders.plan_host_reminders(now=self.starts_at - timedelta(minutes=19)), 0
        )

    def test_the_minute_schedule_replaces_the_host_only_sender(self) -> None:
        from community_base.jobs.registry import registered_handler_names

        names = {item.name for item in registered_schedules()}
        self.assertIn(host_reminders.SCHEDULE_NAME, names)
        self.assertNotIn("event_registrants.send_host_reminder", registered_handler_names())


class DefaultHostSeatMigrationTests(RegistrantMailTestCase):
    def test_upcoming_events_get_a_silent_seat_and_host_only_jobs_are_closed(self) -> None:
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        migration = importlib.import_module("event_registrants.migrations.0022_default_host_seats")
        host = self.event.event_host_links.get().host
        user = get_user_model().objects.create_user(username="host", email="host@example.invalid")
        address = EmailAddress.objects.create(
            user=user, email=user.email, verified=True, primary=True
        )
        DefaultEventHost.objects.create(host=host, email_address=address)
        held = create_event_identity(
            title="Already registered",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="A published event.",
            starts_at=self.starts_at,
        )
        EventRegistration.objects.create(
            event=held,
            user=user,
            original_email=user.email,
            normalized_email=user.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        old = JobIntent.objects.create(
            handler=migration.RETIRED_HANDLER,
            key_hash="0" * 64,
            payload_hash="0" * 64,
            available_at=self.starts_at,
        )

        migration.forwards(apps, SimpleNamespace(connection=connection))
        migration.forwards(apps, SimpleNamespace(connection=connection))

        seat = EventRegistration.objects.get(event=self.event, user=user)
        self.assertEqual(seat.acquisition_metadata, {"source": migration.SEAT_SOURCE})
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(EventRegistration.objects.filter(event=held).count(), 1)
        self.assertFalse(EmailDelivery.objects.exists())
        old.refresh_from_db()
        self.assertEqual((old.status, old.last_error), ("dead", "superseded_by_host_seat"))


class ReminderTests(RegistrantMailTestCase):
    def test_the_site_planner_replaces_the_package_schedule(self) -> None:
        names = {item.name for item in registered_schedules()}

        self.assertIn("event_registrants.plan_reminders.every_5_minutes", names)
        self.assertNotIn(registrant_mail.PACKAGE_REMINDER_SCHEDULE, names)

    def test_reminders_are_planned_at_each_interval_once(self) -> None:
        registration = self.seat("seat@example.invalid")
        before_24h = self.starts_at - timedelta(hours=24, minutes=1)
        after_24h = self.starts_at - timedelta(hours=23, minutes=59)
        after_20m = self.starts_at - timedelta(minutes=19)

        self.assertEqual(registrant_mail.plan_due_reminders(now=before_24h), 0)
        self.assertEqual(registrant_mail.plan_due_reminders(now=after_24h), 1)
        self.assertEqual(registrant_mail.plan_due_reminders(now=after_24h), 0)
        self.assertEqual(registrant_mail.plan_due_reminders(now=after_20m), 1)

        planned = {
            row.interval: row.scheduled_for
            for row in EventReminder.objects.filter(registration=registration)
        }
        self.assertEqual(
            planned,
            {
                "24h": self.starts_at - timedelta(hours=24),
                "20m": self.starts_at - timedelta(minutes=20),
            },
        )

    def test_the_events_own_intervals_apply(self) -> None:
        EventOperatorConfig.objects.filter(event=self.event).update(reminder_intervals=["1h"])
        self.seat("seat@example.invalid")

        registrant_mail.plan_due_reminders(now=self.starts_at - timedelta(hours=2))
        self.assertFalse(EventReminder.objects.exists())
        registrant_mail.plan_due_reminders(now=self.starts_at - timedelta(minutes=59))
        self.assertEqual(list(EventReminder.objects.values_list("interval", flat=True)), ["1h"])

        EventOperatorConfig.objects.filter(event=self.event).update(reminders_enabled=False)
        EventReminder.objects.all().delete()
        registrant_mail.plan_due_reminders(now=self.starts_at - timedelta(minutes=59))
        self.assertFalse(EventReminder.objects.exists())

    def test_imported_seat_joins_reminders_after_cutover(self) -> None:
        imported = self.seat(
            "imported@example.invalid", acquisition_metadata={"source": "academy-sessions"}
        )
        self.seat("pending@example.invalid", status=EventRegistration.Status.PENDING_VERIFICATION)
        # This seat missed both the 24h and 20m cutoffs.
        self.seat("late@example.invalid", verified_at=self.starts_at - timedelta(minutes=10))

        cutover = self.starts_at - timedelta(hours=12)
        with patch.object(registrant_mail, "ACADEMY_REMINDER_CUTOVER", cutover):
            self.assertEqual(registrant_mail.plan_due_reminders(now=cutover), 0)
            moment = self.starts_at - timedelta(minutes=19)
            self.assertEqual(registrant_mail.plan_due_reminders(now=moment), 1)
            self.assertEqual(registrant_mail.plan_due_reminders(now=moment), 0)
            (claimed,) = claim_due_reminders(at=moment)
            self.assertEqual(registrant_mail.send_reminder(claimed.reminder_id), "sent")
            self.assertEqual(registrant_mail.send_reminder(claimed.reminder_id), "not_claimed")

        delivery = EmailDelivery.objects.get(purpose=registrant_mail.REMINDER_PURPOSE)
        self.assertEqual(delivery.recipient_email, imported.normalized_email)
        self.assertEqual(delivery.context_data["starts_in"], "in 20 minutes")

    def test_a_due_reminder_is_sent_with_the_join_link(self) -> None:
        registration = self.seat("seat@example.invalid")
        moment = self.starts_at - timedelta(minutes=19)
        registrant_mail.plan_due_reminders(now=moment)
        (claimed,) = claim_due_reminders(at=moment)

        self.assertEqual(registrant_mail.send_reminder(claimed.reminder_id), "sent")
        self.assertEqual(registrant_mail.send_reminder(claimed.reminder_id), "not_claimed")

        delivery = EmailDelivery.objects.get(purpose=registrant_mail.REMINDER_PURPOSE)
        self.assertEqual(delivery.recipient_email, registration.normalized_email)
        self.assertEqual(delivery.context_data["join_url"], JOIN_URL)
        self.assertEqual(delivery.context_data["starts_in"], "in 20 minutes")
        reminder = EventReminder.objects.get(pk=claimed.reminder_id)
        self.assertEqual(reminder.status, EventReminder.Status.SENT)

    def test_a_seat_cancelled_after_planning_is_skipped(self) -> None:
        registration = self.seat("seat@example.invalid")
        moment = self.starts_at - timedelta(minutes=19)
        registrant_mail.plan_due_reminders(now=moment)
        (claimed,) = claim_due_reminders(at=moment)
        EventRegistration.objects.filter(pk=registration.pk).update(
            status=EventRegistration.Status.CANCELLED
        )

        self.assertEqual(
            registrant_mail.send_reminder(claimed.reminder_id), "registration_inactive"
        )
        self.assertFalse(EmailDelivery.objects.exists())

    def test_interval_wording(self) -> None:
        self.assertEqual(registrant_mail._starts_in(timedelta(hours=24)), "tomorrow")
        self.assertEqual(registrant_mail._starts_in(timedelta(hours=1)), "in 1 hour")
        self.assertEqual(registrant_mail._starts_in(timedelta(minutes=20)), "in 20 minutes")

    def test_planning_and_claiming_batch_across_registrants(self) -> None:
        """Planning, claiming and queueing stay O(1) in registrant and event count."""

        # A published event's schedule determines whether it is upcoming.
        Event.objects.filter(pk=self.event.pk).update(status="completed")
        for idx in range(8):
            self.seat(f"batch-{idx}@example.invalid")
        for idx in range(3):
            create_event_identity(
                title=f"Later event {idx}",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description="Upcoming session.",
                starts_at=self.starts_at + timedelta(days=2, hours=idx),
            )

        idle_now = self.starts_at - timedelta(days=2)
        with patch.object(timezone, "now", return_value=idle_now), self.assertNumQueries(2):
            registrant_mail.plan_reminders_job(None, {})

        due_now = self.starts_at - timedelta(hours=23, minutes=59)
        with self.assertNumQueries(8):
            self.assertEqual(registrant_mail.plan_due_reminders(now=due_now), 8)
        with self.assertNumQueries(7):
            self.assertEqual(registrant_mail.plan_due_reminders(now=due_now), 0)
        with self.captureOnCommitCallbacks(execute=False):
            with patch.object(timezone, "now", return_value=due_now), self.assertNumQueries(14):
                registrant_mail.plan_reminders_job(None, {})
        self.assertEqual(
            EventReminder.objects.filter(status=EventReminder.Status.CLAIMED).count(), 8
        )
        self.assertEqual(JobIntent.objects.filter(handler=registrant_mail.SEND_HANDLER).count(), 8)
        with patch.object(timezone, "now", return_value=due_now), self.assertNumQueries(3):
            registrant_mail.plan_reminders_job(None, {})

    def test_batched_claim_skips_a_reminder_after_the_event_starts(self) -> None:
        self.seat("seat@example.invalid")
        self.assertEqual(
            registrant_mail.plan_due_reminders(now=self.starts_at - timedelta(minutes=19)), 1
        )

        self.assertEqual(
            registrant_mail._claim_due_reminders_batched(now=self.starts_at + timedelta(minutes=1)),
            [],
        )

        reminder = EventReminder.objects.get()
        self.assertEqual(reminder.status, EventReminder.Status.SKIPPED)
        self.assertEqual(reminder.reason, "event_inactive")


class ImportSourceTests(TestCase):
    def test_the_academy_import_marks_its_seats_as_imported(self) -> None:
        from scripts.prod.import_academy_sessions import REGISTRATION_SOURCE

        self.assertIn(REGISTRATION_SOURCE, registrant_mail.IMPORTED_SOURCES)


class AcademySessionSenderTests(RegistrantMailTestCase):
    """Academy session mail comes from and replies to alexey@; courses@ is for courses (t4160u)."""

    SERIES_SLUG = "hireable-with-ai"

    def setUp(self) -> None:
        super().setUp()
        from unittest import mock

        from community_base.events.models import EventSeries

        series = EventSeries.objects.create(
            name="Hireable With AI", slug=self.SERIES_SLUG, cadence="none"
        )
        Event.objects.filter(pk=self.event.pk).update(event_series=series, series_position=1)
        self.event.refresh_from_db()
        patcher = mock.patch(
            "event_registrants.sender.academy_sessions_series_slug",
            return_value=self.SERIES_SLUG,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_from_alexey(self, delivery, *, calendar: bool = False) -> None:
        self.assertEqual(delivery.sender_id, "alexey")
        options = dict(delivery.transport_options)
        self.assertEqual(options.pop("reply_to", None), ["alexey@datatalks.club"])
        if calendar:
            # The confirmation is a real calendar invite (t4430u, AISL parity).
            self.assertEqual(options.pop("calendar_alternative", {}).get("method"), "REQUEST")
        self.assertEqual(options, {})

    def test_verify_confirmed_and_reminder_come_from_alexey(self) -> None:
        self.guest_link("guest@example.invalid")
        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        self.assert_from_alexey(verify)
        verify_url = verify.context_data["verify_url"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])
        self.assert_from_alexey(self.confirmed_mail().get(), calendar=True)

        moment = self.starts_at - timedelta(minutes=19)
        registrant_mail.plan_due_reminders(now=moment)
        (claimed,) = claim_due_reminders(at=moment)
        self.assertEqual(registrant_mail.send_reminder(claimed.reminder_id), "sent")
        self.assert_from_alexey(EmailDelivery.objects.get(purpose=registrant_mail.REMINDER_PURPOSE))

    def test_other_events_keep_the_client_default_sender(self) -> None:
        from event_registrants.sender import mail_sender_kwargs

        Event.objects.filter(pk=self.event.pk).update(event_series=None)
        self.event.refresh_from_db()
        registration = self.seat("seat@example.invalid")
        self.assertEqual(mail_sender_kwargs(self.event), {})

        delivery = registrant_mail.send_registration_confirmed(registration)
        self.assertEqual(delivery.sender_id, "")
        options = dict(delivery.transport_options)
        # The confirmation is a real calendar invite (t4430u, AISL parity).
        self.assertEqual(options.pop("calendar_alternative", {}).get("method"), "REQUEST")
        self.assertEqual(options, {})


class ScheduledJobStandbyPrecheckTests(TestCase):
    """Verify idle prechecks route to standby even after POST /internal/jobs/run ingress writes."""

    def test_precheck_helpers_route_to_replica_after_ingress_write(self) -> None:
        from unittest.mock import patch

        from django.conf import settings
        from django.db import connections

        from accounts.services import newsletter_sync_health
        from core.db_router import _wrote_in_request
        from courses import assignment_statistics
        from event_registrants import host_reminders

        token = _wrote_in_request.set(True)
        try:
            with (
                patch.dict(settings.DATABASES, {"replica": settings.DATABASES["default"]}),
                patch.object(connections["default"], "in_atomic_block", False),
            ):
                self.assertEqual(host_reminders._precheck_db(), "replica")
                self.assertEqual(registrant_mail._precheck_db(), "replica")
                self.assertEqual(assignment_statistics._precheck_db(), "replica")
                self.assertEqual(newsletter_sync_health._precheck_db(), "replica")
        finally:
            _wrote_in_request.reset(token)

    def test_idle_plan_reminders_job_performs_only_read_prechecks(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            registrant_mail.plan_reminders_job(None, {})

        self.assertLessEqual(len(queries), 2, [q["sql"] for q in queries])
        for query in queries:
            sql = query["sql"].lstrip().upper()
            self.assertTrue(sql.startswith("SELECT"), sql)
