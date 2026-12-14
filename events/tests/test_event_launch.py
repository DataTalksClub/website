"""Studio launch from the occurrence through the real durable Relay adapter."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from community_base.events.models import (
    EventAudienceInvitation,
    EventRegistration,
    EventSeries,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.events.registration import SERIES_ENROLLMENT_OCCURRENCE, SERIES_SEAT_SOURCE
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import RegistryError
from community_base.jobs.runner import run_intent
from community_base.kernel.access import LEVEL_REGISTERED
from community_base.mail import send
from community_base.mail.models import EmailDelivery
from community_base.mail.relay import BATCH_SEND_PATH, RelayMailClient
from community_base.testing import FakeRelay
from django.conf import settings
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from icalendar import Calendar
from requests.exceptions import ConnectionError

from accounts.models import User
from accounts.studio_test_support import make_studio_user
from core import page_cache
from core.mail_context import resolve_mail_context, site_url
from core.models import AuditEvent, MailTemplatePublication
from courses.models import CourseRegistration, RegistrationCampaign
from event_registrants.models import CohortSignupEvents
from event_registrants.registrant_mail import (
    REMINDER_PURPOSE,
    STREAM_CALENDAR_HANDLER,
    STREAM_CALENDAR_PURPOSE,
    event_page_url,
    send_registration_confirmed,
)
from events import launch_mail
from events.cohorts import public_qna_link
from events.identity import canonical_detail_path
from events.launch_mail import HANDLER, PURPOSE, recover_launches_from_old_workers
from events.stream_location import youtube_stream_url
from events.tests.cohort_fixtures import make_event
from test_support.course_catalog import make_cohort, make_family

VIDEO = "https://www.youtube.com/watch?v=abcDeFG1234"
OTHER_VIDEO = "https://www.youtube.com/watch?v=zbcDeFG1234"
OLD_ZOOM = "https://zoom.example.invalid/j/1234"


class StudioEventLaunchTests(TestCase):
    def setUp(self):
        self.event = make_event(
            "MediaGen synthetic launch",
            fields={
                "zoom_join_url": OLD_ZOOM,
                "recording_url": "https://recording.example.invalid/earlier",
            },
        )
        self.other = make_event("Other synthetic occurrence")
        self.staff = make_studio_user(username="launch-operator", roles=("site_admin",))
        self.path = reverse("studio:event-launch", args=[self.event.content_id])
        self.detail = reverse("studio:event-identity-detail", args=[self.event.content_id])
        self.client.force_login(self.staff)

    def _seat(
        self, name, *, event=None, user=None, status=EventRegistration.Status.CONFIRMED, **extra
    ):
        email = f"{name}@example.invalid"
        return EventRegistration.objects.create(
            event=event or self.event,
            user=user,
            original_email=email,
            normalized_email=email,
            status=status,
            **extra,
        )

    def _post(self, url=VIDEO, *, sequence=None):
        return self.client.post(
            self.path,
            {
                "stream_url": url,
                "sequence": self.event.ics_sequence if sequence is None else sequence,
            },
        )

    def test_stream_link_update_reuses_the_registration_invite_uid(self):
        seat = self._seat("calendar-guest")
        self._seat("cancelled", status=EventRegistration.Status.CANCELLED)
        self._seat("imported", acquisition_metadata={"source": "academy-sessions"})
        confirmation = send_registration_confirmed(seat)
        old_ics = Calendar.from_ical(
            confirmation.transport_options["calendar_alternative"]["content"]
        )
        old_event = old_ics.walk("VEVENT")[0]

        response = self._post()
        self.assertContains(response, "Join link saved.")
        self._seat("registered-after-update")
        intent = JobIntent.objects.get(handler=STREAM_CALENDAR_HANDLER)
        self.assertEqual(run_intent(intent.pk), "succeeded")
        delivery = EmailDelivery.objects.get(purpose=STREAM_CALENDAR_PURPOSE)
        self.assertEqual(delivery.recipient_email, seat.normalized_email)
        invite = Calendar.from_ical(delivery.transport_options["calendar_alternative"]["content"])
        updated = invite.walk("VEVENT")[0]
        self.assertEqual(invite["method"], "REQUEST")
        self.assertEqual(updated["uid"], old_event["uid"])
        self.assertEqual(int(str(updated["sequence"])), int(str(old_event["sequence"])) + 1)
        self.assertEqual(str(updated["location"]), VIDEO)
        self.assertEqual(str(updated["url"]), VIDEO)
        self.assertNotIn(OLD_ZOOM, updated.to_ical().decode())
        self.assertEqual(run_intent(intent.pk), "not_claimed")
        self.assertEqual(EmailDelivery.objects.filter(purpose=STREAM_CALENDAR_PURPOSE).count(), 1)

    def _course_invitees(self, series):
        family = make_family("synthetic-launch-course", "Synthetic launch course")
        cohort = make_cohort(family, 2027)
        campaign = RegistrationCampaign.objects.create(
            slug="synthetic-launch-course", title="Synthetic launch course", current_course=cohort
        )
        CohortSignupEvents.objects.create(cohort=cohort, event_series=series)
        opted = User.objects.create_user(
            username="opted", email="opted@example.invalid", email_course_updates=False
        )
        skipped = User.objects.create_user(username="skipped", email="skipped@example.invalid")
        SeriesOccurrenceOptOut.objects.create(event=self.event, series=series, user=skipped)
        self._seat("cancelled-course", status=EventRegistration.Status.CANCELLED)
        for name in (
            "invited",
            "opted",
            "confirmed",
            "unenrolled",
            "no-ledger",
            "cancelled-course",
            "skipped",
            "malformed",
        ):
            email = (
                "malformed@@example.invalid" if name == "malformed" else f"{name}@example.invalid"
            )
            if name != "unenrolled":
                CourseRegistration.objects.create(
                    campaign=campaign,
                    course=cohort,
                    email=email,
                    name=name,
                    user={"opted": opted, "skipped": skipped}.get(name),
                    country="Germany",
                    region="Europe",
                    role=CourseRegistration.Role.DATA_ENGINEER,
                    status=CourseRegistration.Status.APPROVED,
                    email_confirmed=True,
                )
            if name not in {"no-ledger", "malformed"}:
                EventAudienceInvitation.objects.create(
                    event=self.event,
                    recipient_email=email,
                    audience_key=f"cohort:{cohort.pk}",
                    status=EventAudienceInvitation.Status.QUEUED,
                )
        return opted

    def test_launch_saves_location_only_on_correct_occurrence_and_submits_one_batch(self):
        self._seat("confirmed")
        self._seat("other-event", event=self.other)
        self._seat("unverified", status=EventRegistration.Status.PENDING_VERIFICATION)
        self._seat("cancelled", status=EventRegistration.Status.CANCELLED)
        member = User.objects.create_user(username="standing", email="standing@example.invalid")
        series = EventSeries.objects.create(name="MediaGen synthetic series")
        SeriesRegistration.objects.create(series=series, user=member)
        self.event.event_series = series
        self.event.series_position = 1
        self.event.save(update_fields=("event_series", "series_position"))
        self._seat(
            "standing",
            user=member,
            acquisition_metadata={
                "source": SERIES_SEAT_SOURCE,
                "series_id": series.pk,
                "series_enrollment": SERIES_ENROLLMENT_OCCURRENCE,
            },
        )
        opted = self._course_invitees(series)

        self.assertContains(self.client.get(self.detail), "Save and email attendees")
        first = self._post("https://youtu.be/abcDeFG1234?si=discard")
        self.assertContains(first, "Launch email batch queued.")
        self.assertIn("no-store", first.headers["Cache-Control"])
        self.assertContains(self._post(), "already has a launch batch")
        self.event.refresh_from_db()
        self.assertEqual(self.event.location, VIDEO)
        self.assertEqual(self.event.platform, "custom")
        self.assertEqual(self.event.zoom_join_url, OLD_ZOOM)
        self.assertEqual(self.event.recording_url, "https://recording.example.invalid/earlier")
        self.other.refresh_from_db()
        self.assertNotEqual(self.other.location, VIDEO)
        self.assertTrue(AuditEvent.objects.filter(action="events.admin.launched").exists())
        self.assertContains(self.client.get(event_page_url(self.event)), VIDEO)

        intent = JobIntent.objects.get(handler=HANDLER)
        deliveries = EmailDelivery.objects.filter(purpose=PURPOSE, job=intent)
        self.assertFalse(deliveries.exists())
        with patch("community_base.jobs.runner.handler_definition", side_effect=RegistryError):
            self.assertEqual(run_intent(intent.pk), "dead")
        recover_launches_from_old_workers()
        MailTemplatePublication.objects.create(key=PURPOSE, version=1)

        relay = FakeRelay()
        relay_client = RelayMailClient(
            "https://relay.example.invalid", relay.api_key, transport=relay
        )
        with (
            self.settings(
                COMMUNITY_BASE={
                    **settings.COMMUNITY_BASE,
                    "MAIL_BACKEND": "relay",
                    "RELAY_AUDIENCE": "dtc",
                    "RELAY_CLIENT": "dtc-website",
                }
            ),
            patch(
                "community_base.mail.backends.relay.configured_client", return_value=relay_client
            ),
        ):
            relay.error = ConnectionError("synthetic transport failure")
            self.assertEqual(run_intent(intent.pk), "failed")
            self.assertEqual(deliveries.count(), 5)
            self.assertEqual(
                deliveries.get(recipient_user=opted).state, EmailDelivery.State.SUPPRESSED
            )
            self.assertFalse(
                JobIntent.objects.filter(
                    handler="cb_mail.deliver",
                    payload__delivery_id__in=[
                        str(delivery_id) for delivery_id in deliveries.values_list("pk", flat=True)
                    ],
                ).exists()
            )
            relay.error = None
            JobIntent.objects.filter(pk=intent.pk).update(available_at=intent.available_at)
            self.assertEqual(run_intent(intent.pk), "succeeded")

        self.assertEqual(len(relay.batches), 1)
        self.assertEqual(
            [call.url.rsplit(".invalid", 1)[1] for call in relay.calls],
            [BATCH_SEND_PATH, BATCH_SEND_PATH],
        )
        batch = relay.batches[0]
        self.assertEqual(
            {row["email"] for row in batch["members"]},
            {
                "confirmed@example.invalid",
                "standing@example.invalid",
                "invited@example.invalid",
                "no-ledger@example.invalid",
            },
        )
        self.assertEqual(batch["context"]["stream_url"], VIDEO)
        link = public_qna_link(self.event)
        assert link is not None
        self.assertEqual(batch["context"]["qna_url"], f"{site_url()}{link.path}")
        self.assertEqual(batch["context"]["event_url"], event_page_url(self.event))
        self.assertContains(self._post(), "Relay accepted 4 emails")

    def test_stale_form_cannot_revert_an_update_and_queued_reminder_reads_new_location(self):
        self.event.qna_session.delete()
        reminder = send(
            REMINDER_PURPOSE,
            "attendee@example.invalid",
            {"event_url": event_page_url(self.event), "join_url": OLD_ZOOM, "calendar_url": "old"},
            "launch-queued-reminder",
        )
        self.assertContains(self._post(), "Launch email batch queued.")
        self.assertIsNotNone(public_qna_link(self.event))
        self.assertEqual(run_intent(JobIntent.objects.get(handler=HANDLER).pk), "succeeded")
        self.assertContains(self._post(), "There were no eligible attendees")
        self.event.refresh_from_db()
        previous_sequence = self.event.ics_sequence
        self.assertContains(self._post(OTHER_VIDEO), OTHER_VIDEO)
        self.assertContains(
            self._post(VIDEO, sequence=previous_sequence), "event changed", status_code=409
        )
        resolved = resolve_mail_context(delivery=reminder, context=reminder.context_data)
        self.assertEqual(resolved["stream_url"], OTHER_VIDEO)
        self.assertNotIn("join_url", resolved)
        self.assertNotIn("zoom.example.invalid", resolved["calendar_url"])
        reminder.refresh_from_db()
        self.assertEqual(reminder.context_data["join_url"], OLD_ZOOM)

    def test_validation_csrf_access_and_wrong_event(self):
        self.assertContains(
            self._post("https://youtube.com.example.invalid/watch?v=abcDeFG1234"),
            "Enter an HTTPS YouTube",
            status_code=400,
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.staff)
        self.assertEqual(csrf_client.post(self.path, {"stream_url": VIDEO}).status_code, 403)
        self.client.force_login(User.objects.create_user(username="regular-visitor"))
        self.assertIn(self._post().status_code, {302, 403})
        self.assertFalse(JobIntent.objects.filter(handler=HANDLER).exists())
        self.event.refresh_from_db()
        self.assertNotEqual(self.event.location, VIDEO)

    def test_registered_only_launch_never_publishes_stream_in_anonymous_html(self):
        self.event.required_level = LEVEL_REGISTERED
        self.event.save(update_fields=("required_level",))
        account = User.objects.create_user(username="eligible", email="eligible@example.invalid")
        self._seat("eligible", user=account)
        self._seat("accountless")
        self.assertContains(self._post(), "Launch email batch queued.")
        self.assertEqual(run_intent(JobIntent.objects.get(handler=HANDLER).pk), "succeeded")
        self.assertEqual(EmailDelivery.objects.get(purpose=PURPOSE).recipient_user_id, account.pk)

        reader = Client()
        join = reverse("public-event-join", args=[self.event.public_id])
        self.assertNotContains(reader.get(canonical_detail_path(self.event)), VIDEO)
        self.assertEqual(reader.get(join).status_code, 404)
        reader.force_login(account)
        self.assertEqual(reader.get(join)["Location"], VIDEO)

    def test_video_replaced_during_audience_preparation_suppresses_the_old_batch(self):
        self._seat("attendee")
        self.assertContains(self._post(), "Launch email batch queued.")
        initial = JobIntent.objects.get(handler=HANDLER)
        prepare = launch_mail._prepare_deliveries

        def prepare_then_replace(*args):
            prepare(*args)
            self.event.refresh_from_db()
            self.assertContains(self._post(OTHER_VIDEO), OTHER_VIDEO)

        with (
            patch.object(launch_mail, "_prepare_deliveries", side_effect=prepare_then_replace),
            patch.object(launch_mail, "submit_batch") as relay,
        ):
            self.assertEqual(run_intent(initial.pk), "succeeded")
        relay.assert_not_called()
        self.assertEqual(
            EmailDelivery.objects.get(job=initial).reason_code, "event_launch_superseded"
        )
        self.assertEqual(JobIntent.objects.filter(handler=HANDLER).count(), 2)

    @override_settings(
        ALLOWED_HOSTS=["testserver", "datatalks.club"],
        ANONYMOUS_PAGE_CACHE_ENABLED=True,
        APEX_CUTOVER_ENABLED=True,
        EVENT_DEFAULT_STREAM_URL="https://www.youtube.com/@DataTalksClub/live",
    )
    def test_warm_page_and_link_follow_new_stream_while_live(self):
        start = timezone.now() - timedelta(minutes=3)
        self.event.start_datetime = start
        self.event.end_datetime = start + timedelta(hours=1)
        self.event.zoom_join_url = ""
        self.event.location = ""
        self.event.save()
        page_cache.reset_page_cache_state()
        self.addCleanup(page_cache.reset_page_cache_state)
        reader = Client()
        path = canonical_detail_path(self.event)
        join = reverse("public-event-join", args=[self.event.public_id])

        def read(path: str):
            return reader.get(path, secure=True, HTTP_HOST="datatalks.club")

        upcoming = make_event("Scheduled stream")
        for event_path in (path, canonical_detail_path(upcoming)):
            for _ in range(2):
                page = read(event_path)
                self.assertEqual(page.status_code, 200)
                self.assertIn("s-maxage=300", page["Cache-Control"].split(", "))
                self.assertIn("stale-while-revalidate=300", page["Cache-Control"].split(", "))
        self.assertNotContains(page, "Live on YouTube")
        before = read(path)
        self.assertContains(before, "Live on YouTube")
        self.assertContains(before, f'href="{join}"')
        self.assertContains(before, settings.EVENT_DEFAULT_STREAM_URL)
        old = read(join)
        self.assertEqual(old["Location"], settings.EVENT_DEFAULT_STREAM_URL)
        self.assertEqual(old["Cache-Control"], "no-store, max-age=0")

        with self.captureOnCommitCallbacks(execute=True):
            self.assertContains(self._post(), "Join link saved.")
        reloaded = read(path)
        self.assertContains(reloaded, f'href="{join}"')
        self.assertContains(reloaded, VIDEO)
        switched = read(join)
        self.assertEqual(switched.status_code, 302)
        self.assertEqual(switched["Location"], VIDEO)
        self.assertEqual(switched["Cache-Control"], old["Cache-Control"])

        ended = make_event("Ended stream", days=-1)
        response = read(canonical_detail_path(ended))
        self.assertIn("stale-while-revalidate=86100", response["Cache-Control"].split(", "))

    def test_youtube_url_forms(self):
        for url in (
            VIDEO,
            "https://m.youtube.com/watch?v=abcDeFG1234&list=discard",
            "https://www.youtube.com/live/abcDeFG1234?si=discard",
            "https://youtu.be/abcDeFG1234",
        ):
            with self.subTest(url=url):
                self.assertEqual(youtube_stream_url(url), VIDEO)
        for url in (
            VIDEO.replace("https:", "http:"),
            VIDEO.replace("www.", "evil.invalid@"),
            VIDEO + "&v=zbcDeFG1234",
            "https://youtube.com/@channel/live",
            "https://www.youtube.com/playlist?list=abcDeFG1234",
        ):
            with self.subTest(url=url):
                self.assertEqual(youtube_stream_url(url), "")
