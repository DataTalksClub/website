"""A confirmed seat hears "you're registered" once and gets reminders; imports get nothing."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.events.models import Event, EventRegistration, EventReminder
from community_base.events.reminders import claim_due_reminders
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from event_registrants import host_reminders, registrant_mail
from event_registrants.models import DefaultEventHost, EventOperatorConfig
from events.admin_services import _sync_event_speakers, serialize_admin_event
from events.identity import create_event_identity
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

    def test_email_registration_gets_the_link_only_after_confirming(self) -> None:
        self.client.post(
            f"{self.path}/register",
            data={"email": "guest@example.invalid", "newsletter_consent": "on"},
        )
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
    def setUp(self) -> None:
        super().setUp()
        self.host = self.event.event_host_links.get().host
        self.user = get_user_model().objects.create_user(
            username="host", email="host@example.invalid"
        )
        self.address = EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True
        )
        DefaultEventHost.objects.create(host=self.host, email_address=self.address)

    def jobs(self):
        return JobIntent.objects.filter(handler=host_reminders.SEND_HANDLER)

    def test_existing_and_new_events_get_host_links_and_future_intervals(self) -> None:
        with patch.object(timezone, "now", return_value=self.starts_at - timedelta(hours=2)):
            self.assertEqual(host_reminders.plan_host_reminders(), 1)
            self.assertEqual(host_reminders.plan_host_reminders(), 0)
        self.assertEqual(self.jobs().get().available_at, self.starts_at - timedelta(minutes=20))
        self.assertCountEqual(
            self.event.event_host_links.values_list("host_id", "role"),
            [(self.host.pk, "speaker"), (self.host.pk, "host")],
        )
        _sync_event_speakers(self.event, ["janedoe"])
        self.assertEqual(self.event.event_host_links.filter(role="host").count(), 1)
        self.assertEqual(len(serialize_admin_event(self.event)["speakers"]), 1)
        with self.captureOnCommitCallbacks(execute=True):
            other = create_event_identity(
                title="Another event",
                event_type="webinar",
                speakers=[("janedoe", "Jane Doe")],
                description="A published event.",
                starts_at=self.starts_at,
                operator_config={"reminder_intervals": ["3h", "15m"]},
            )
        self.assertEqual(self.jobs().filter(payload__event_id=other.pk).count(), 2)
        self.assertTrue(other.event_host_links.filter(host=self.host, role="host").exists())
        self.assertFalse(EventRegistration.objects.exists())

    def test_due_job_only_queues_one_delivery_for_verified_host(self) -> None:
        self.seat("attendee@example.invalid")
        host_reminders.plan_host_reminders()
        job = self.jobs().earliest("available_at")
        with patch.object(timezone, "now", return_value=job.available_at):
            host_reminders.send_host_reminder_job(None, job.payload)
            host_reminders.send_host_reminder_job(None, job.payload)
        mail = EmailDelivery.objects.get(purpose=registrant_mail.REMINDER_PURPOSE)
        self.assertEqual(mail.recipient_user_id, self.user.pk)
        self.assertFalse(EventReminder.objects.exists())
        self.assertEqual(EventRegistration.objects.count(), 1)

    def test_stale_jobs_and_unverified_addresses_do_not_send(self) -> None:
        host_reminders.plan_host_reminders()
        job = self.jobs().earliest("available_at")
        with patch.object(timezone, "now", return_value=job.available_at + timedelta(minutes=6)):
            host_reminders.send_host_reminder_job(None, job.payload)
        with patch.object(timezone, "now", return_value=job.available_at):
            self.address.verified = False
            self.address.save(update_fields=["verified"])
            host_reminders.send_host_reminder_job(None, job.payload)
            self.address.verified = True
            self.address.save(update_fields=["verified"])
            EventOperatorConfig.objects.filter(event=self.event).update(reminders_enabled=False)
            host_reminders.send_host_reminder_job(None, job.payload)
        self.assertFalse(EmailDelivery.objects.filter(purpose=registrant_mail.REMINDER_PURPOSE))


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

    def test_imported_pending_and_late_seats_get_no_reminder(self) -> None:
        self.seat("imported@example.invalid", acquisition_metadata={"source": "academy-sessions"})
        self.seat("pending@example.invalid", status=EventRegistration.Status.PENDING_VERIFICATION)
        # Confirmed two hours before the start: the 24h moment had passed.
        self.seat("late@example.invalid", verified_at=self.starts_at - timedelta(hours=2))

        registrant_mail.plan_due_reminders(now=self.starts_at - timedelta(hours=1))

        self.assertFalse(EventReminder.objects.exists())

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

    def assert_from_alexey(self, delivery) -> None:
        self.assertEqual(delivery.sender_id, "alexey")
        self.assertEqual(delivery.transport_options, {"reply_to": ["alexey@datatalks.club"]})

    def test_verify_confirmed_and_reminder_come_from_alexey(self) -> None:
        self.client.post(
            f"{self.path}/register",
            data={"email": "guest@example.invalid", "newsletter_consent": "on"},
        )
        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        self.assert_from_alexey(verify)
        verify_url = verify.context_data["verify_url"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])
        self.assert_from_alexey(self.confirmed_mail().get())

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
        self.assertEqual(delivery.transport_options, {})
