"""Tests for the event management admin API, Studio parity, and public registration extensions."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.events.models import Event, EventRegistration
from community_base.mail.models import EmailDelivery, ServiceAnnouncement
from django.contrib.auth import get_user_model
from django.core import mail
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from core.configuration import set_operational_setting
from core.models import AuditEvent
from events.admin_services import create_event, create_speaker
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.event_pictures import TEST_PICTURE_PAYLOAD

from .test_publication import _payload

User = get_user_model()

# Minimal valid 1x1 PNG
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class EventAdminAPITests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="event-op",
            email="event-op@dtcdev.click",
            password="pw",
            is_staff=True,
        )
        set_single_studio_role(self.operator, "event_operator")
        self.principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="Event Operator",
            identity_snapshot="event-op",
            user=self.operator,
            created_by=self.operator,
        )
        group = self.operator.groups.first()
        assert group is not None
        self.principal.permissions.set(group.permissions.all())
        scopes = [
            "events.manage.list",
            "events.manage.detail",
            "events.manage.create",
            "events.manage.update",
            "events.manage.publish",
            "events.manage.cancel",
            "events.manage.complete",
            "events.manage.banner",
            "events.manage.registrants.export",
            "events.manage.attendance.import",
            "events.manage.message",
            "events.manage.reminders",
            "events.manage.speakers.list",
            "events.manage.speakers.create",
            "events.series.attach",
        ]
        generated = generate_token()
        APICredential.objects.create(
            principal=self.principal,
            name="test-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=scopes,
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        self.token = generated.raw
        self.auth_headers = {"Authorization": f"Bearer {self.token}"}
        self.client = Client()

    def test_published_attachment_and_draft_publication_share_series_policy(self) -> None:
        from allauth.account.models import EmailAddress
        from community_base.events.models import (
            Event,
            EventAudienceInvitation,
            EventRegistration,
            EventSeries,
            SeriesRegistration,
        )
        from community_base.jobs.models import JobIntent
        from community_base.jobs.runner import run_intent
        from django.urls import reverse

        from courses.models import CourseRegistration, RegistrationCampaign
        from event_registrants.models import CohortSignupEvents, EventRegistrationMeta
        from event_registrants.registrant_mail import event_page_url
        from events.admin_services import create_event, create_speaker
        from test_support.course_catalog import make_cohort, make_family

        from .test_publication import _payload

        create_speaker({"short": "alexeygrigorev", "name": "Synthetic Speaker"})
        series = EventSeries.objects.create(name="Synthetic ops series", slug="synthetic-ops")
        cohort = make_cohort(make_family("synthetic-course", "Synthetic course"), 2027)
        campaign = RegistrationCampaign.objects.create(
            slug="synthetic-course", title="Synthetic course", current_course=cohort
        )
        CohortSignupEvents.objects.create(cohort=cohort, event_series=series)
        learner = CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            email="synthetic-course-learner@example.invalid",
            name="Synthetic learner",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        attendee = User.objects.create_user(
            username="synthetic-attendee", email="test@example.test"
        )
        EmailAddress.objects.create(user=attendee, email=attendee.email, verified=True)
        SeriesRegistration.objects.create(series=series, user=attendee)
        published = create_event(_payload(title="Already published session"))["event"]
        legacy = create_event(_payload(title="Legacy published session"))["event"]
        Event.objects.filter(content_id=legacy["id"]).update(status="completed")
        draft = create_event(_payload(title="Draft session", publish=False))["event"]

        api_attach = reverse("api:admin-event-series-attach", kwargs={"series_ref": series.slug})
        for event_id in (published["id"], legacy["id"], published["id"], legacy["id"]):
            attached = self.client.post(
                api_attach,
                data={"event_id": event_id},
                content_type="application/json",
                headers=self.auth_headers,
            )
            self.assertEqual(attached.status_code, 200, attached.content)
        self.assertEqual(Event.objects.get(content_id=legacy["id"]).status, "upcoming")

        self.client.force_login(self.operator)
        studio_attach = reverse("studio:event-series-attach", kwargs={"series_ref": series.slug})
        response = self.client.post(studio_attach, {"event_id": draft["id"]})
        self.assertEqual(response.status_code, 200, response.content)
        draft_event = Event.objects.get(content_id=draft["id"])
        self.assertFalse(
            EventRegistration.objects.filter(event=draft_event, user=attendee).exists()
        )
        publish_url = reverse("studio:event-publish", kwargs={"event_id": draft["id"]})
        response = self.client.post(publish_url)
        self.assertEqual(response.status_code, 200, response.content)

        seats = EventRegistrationMeta.objects.filter(registration__user=attendee)
        self.assertEqual(
            {
                str(content_id)
                for content_id in seats.values_list("registration__event__content_id", flat=True)
            },
            {published["id"], legacy["id"], draft["id"]},
        )
        self.assertEqual(
            seats.filter(registration__status=EventRegistration.Status.CONFIRMED).count(), 3
        )
        jobs = JobIntent.objects.filter(
            handler="events.invite_audiences", payload__series_id=series.pk
        )
        self.assertEqual(jobs.count(), 3)
        for job in jobs:
            self.assertEqual(run_intent(job.pk), "succeeded")

        invitations = EventAudienceInvitation.objects.select_related("delivery", "event").filter(
            event__event_series=series
        )
        self.assertEqual(len(invitations), 3)
        self.assertEqual({invite.recipient_email for invite in invitations}, {learner.email})
        for invite in invitations:
            self.assertEqual(
                invite.delivery.context_data["event_url"], event_page_url(invite.event)
            )
        self.assertFalse(EventRegistration.objects.filter(normalized_email=learner.email).exists())

    @override_settings(CANONICAL_ORIGIN="https://datatalks.club")
    def test_full_event_lifecycle_speakers_banner_registrants_and_reminders(self) -> None:
        set_operational_setting(
            key="site.origin.canonical",
            value="https://datatalks.club/",
            source="test",
            expected_revision=0,
        )
        # 1. Create speaker
        resp = self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps(
                {"short": "alexeygrigorev", "name": "Alexey Grigorev", "title": "Founder"}
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        self.assertEqual(resp.json()["speaker"]["short"], "alexeygrigorev")

        # 2. Create event (published by default)
        start = (timezone.now() + timedelta(days=7)).replace(microsecond=0)
        end = start + timedelta(hours=1)
        resp = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": "CLI Test Webinar",
                    "type": "webinar",
                    "description": "Testing the event CLI.",
                    "start_datetime": start.isoformat(),
                    "end_datetime": end.isoformat(),
                    "timezone": "Europe/Berlin",
                    "location": "https://youtube.com/live/test",
                    "speakers": ["alexeygrigorev"],
                    "tags": ["mlops"],
                    "sponsor_sharing_enabled": True,
                    "collect_company": True,
                    "sponsor_name": "Acme Corp",
                    "reminder_intervals": "24h",
                    "publish": True,
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 201, resp.content)
        event_data = resp.json()["event"]
        event_uuid = event_data["id"]
        public_id = event_data["public_id"]
        self.assertEqual(event_data["status"], "upcoming")
        self.assertIsNotNone(public_id)
        self.assertEqual(event_data["reminder_intervals"], ["24h"])
        self.assertTrue(event_data["sponsor_sharing_enabled"])
        self.assertTrue(event_data["collect_company"])
        public_path = f"/events/{public_id}/{event_data['slug']}"
        public_url = f"https://datatalks.club{public_path}"
        self.assertEqual(event_data["public_path"], public_path)
        self.assertEqual(event_data["public_url"], public_url)
        detail = self.client.get(f"/api/v1/admin/events/{event_uuid}", headers=self.auth_headers)
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()["event"]["public_url"], public_url)
        listing = self.client.get("/api/v1/admin/events", headers=self.auth_headers)
        self.assertEqual(listing.status_code, 200, listing.content)
        listed = next(event for event in listing.json()["items"] if event["id"] == event_uuid)
        self.assertEqual(listed["public_url"], public_url)

        # 3. Upload banner and verify public serve
        resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/banner",
            data=json.dumps(
                {
                    "content_type": "image/png",
                    "image_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        banner_resp = self.client.get(f"/events/{public_id}/banner")
        self.assertEqual(banner_resp.status_code, 200)
        self.assertEqual(banner_resp["Content-Type"], "image/png")

        # 4. Public registration with company + sponsor sharing + newsletter consent
        reg_resp = self.client.post(
            f"/events/{public_id}/{event_data['slug']}/register",
            data={
                "email": "dev+test@dtcdev.click",
                "display_name": "Dev Tester",
                "company": "Test Co",
                "newsletter_consent": "true",
                "sponsor_sharing_consent": "true",
            },
        )
        self.assertEqual(reg_resp.status_code, 302)
        # The email form holds a pending seat at once (t4430u, no
        # questionnaire); the seat's own verification email confirms it.
        self.assertEqual(reg_resp["Location"], f"/events/{public_id}/{event_data['slug']}")
        import re

        from community_base.mail.models import EmailDelivery

        verify_url = EmailDelivery.objects.get(purpose="event-registration-verify").context_data[
            "verify_url"
        ]
        match = re.search(r"/events/registration/verify\?token=.+", verify_url)
        assert match is not None
        verify_resp = self.client.get(verify_url[verify_url.index("/events/registration/verify") :])
        self.assertEqual(verify_resp.status_code, 302)

        # 5. Export registrants
        export_resp = self.client.get(
            f"/api/v1/admin/events/{event_uuid}/registrants",
            headers=self.auth_headers,
        )
        self.assertEqual(export_resp.status_code, 200)
        items = export_resp.json()["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["email"], "dev+test@dtcdev.click")
        self.assertEqual(items[0]["company"], "Test Co")
        self.assertTrue(items[0]["sponsor_sharing_consent"])
        self.assertTrue(items[0]["newsletter_consent"])

        # 6. Import attendance
        att_resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/attendance",
            data=json.dumps({"emails": ["dev+test@dtcdev.click"], "status": "attended"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(att_resp.status_code, 200)
        self.assertEqual(att_resp.json()["updated"], 1)

        # 7. Message registrants (dry-run and real)
        msg_dry = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/message",
            data=json.dumps({"subject": "Hi", "body": "Body", "dry_run": True}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(msg_dry.status_code, 200)
        self.assertEqual(msg_dry.json()["recipient_count"], 1)
        self.assertEqual(msg_dry.json()["queued"], 0)
        self.assertFalse(EmailDelivery.objects.filter(purpose="service_announcement").exists())

        msg_live = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/message",
            data=json.dumps({"subject": "Hi", "body": "Body", "dry_run": False}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(msg_live.status_code, 200)
        self.assertEqual(msg_live.json()["queued"], 1)
        # The message is a durable package delivery, not a console-backend mail.
        delivery = EmailDelivery.objects.get(purpose="service_announcement")
        self.assertEqual(delivery.recipient_email, "dev+test@dtcdev.click")
        self.assertEqual(mail.outbox, [])

        # 8. Update reminders
        rem_resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/reminders",
            data=json.dumps({"reminder_intervals": "24h,20m"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(rem_resp.status_code, 200)
        self.assertEqual(rem_resp.json()["reminder_intervals"], ["24h", "20m"])

        # 9. Cancel event
        cancel_resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/cancel",
            data=json.dumps({"reason": "Test complete"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(cancel_resp.status_code, 200)
        self.assertEqual(cancel_resp.json()["event"]["status"], "cancelled")

    def test_draft_publish_and_complete(self) -> None:
        # Only an event with a type and a speaker can be published.
        speaker = self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "alexeygrigorev", "name": "Alexey Grigorev"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(speaker.status_code, 201, speaker.content)
        start = (timezone.now() + timedelta(days=30)).replace(microsecond=0)
        resp = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": "Draft Podcast",
                    "description": "About it.",
                    "type": "podcast",
                    "season": 20,
                    "episode": 5,
                    "speakers": ["alexeygrigorev"],
                    "start_datetime": start.isoformat(),
                    "publish": False,
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(resp.status_code, 201)
        event_uuid = resp.json()["event"]["id"]
        self.assertEqual(resp.json()["event"]["status"], "draft")

        pub_resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/publish",
            data="{}",
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(pub_resp.status_code, 200, pub_resp.content)
        self.assertEqual(pub_resp.json()["event"]["status"], "upcoming")

        # Completion follows from the schedule: an event that has not ended
        # cannot be completed by hand.
        early = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/complete",
            data=json.dumps({"recording_url": "https://youtube.com/watch?v=abc"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(early.status_code, 400, early.content)

        from community_base.events.models import Event

        past_start = timezone.now() - timedelta(days=2)
        Event.objects.filter(content_id=event_uuid).update(
            start_datetime=past_start, end_datetime=past_start + timedelta(hours=1)
        )
        comp_resp = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/complete",
            data=json.dumps({"recording_url": "https://youtube.com/watch?v=abc"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(comp_resp.status_code, 200)
        self.assertEqual(comp_resp.json()["event"]["status"], "past")
        # Nothing time-derived was written: the row stays published.
        self.assertEqual(Event.objects.get(content_id=event_uuid).status, "upcoming")
        self.assertEqual(
            comp_resp.json()["event"]["recording_url"], "https://youtube.com/watch?v=abc"
        )

    def test_chunked_banner_upload_exceeding_waf_and_rate_limits(self) -> None:
        speaker = self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "alexeygrigorev", "name": "Alexey Grigorev"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(speaker.status_code, 201, speaker.content)
        start = (timezone.now() + timedelta(days=10)).replace(microsecond=0)
        created = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": "Chunked Banner Event",
                    "description": "About it.",
                    "type": "podcast",
                    "speakers": ["alexeygrigorev"],
                    "start_datetime": start.isoformat(),
                    "publish": True,
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(created.status_code, 201, created.content)
        event_uuid = created.json()["event"]["id"]
        public_id = created.json()["event"]["public_id"]

        # 140 KB payload in 35 x 4096B chunks (> WRITE_RATE_LIMIT=30 and > 64KB JSON cap).
        payload_bytes = TINY_PNG + (b"\x01\x02\x03\x04" * 35_000)
        chunk_size = 4096
        chunks = [
            payload_bytes[i : i + chunk_size] for i in range(0, len(payload_bytes), chunk_size)
        ]
        self.assertGreater(len(chunks), 30)

        import uuid

        upload_id = str(uuid.uuid4())
        # Continuation chunk before chunk 0 must fail loudly.
        uninit = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/banner",
            data=json.dumps(
                {
                    "upload_id": upload_id,
                    "chunk_index": 1,
                    "chunk_count": len(chunks),
                    "content_type": "image/png",
                    "chunk_base64": base64.b64encode(chunks[1]).decode("ascii"),
                }
            ),
            content_type="application/json",
            headers={**self.auth_headers, "X-Banner-Upload-Chunk": "1"},
        )
        self.assertEqual(uninit.status_code, 400, uninit.content)
        self.assertEqual(uninit.json()["error"]["code"], "banner_upload_not_initialized")

        last_resp = None
        for idx, chunk in enumerate(chunks):
            headers = dict(self.auth_headers)
            if idx > 0:
                headers["X-Banner-Upload-Chunk"] = "1"
            last_resp = self.client.post(
                f"/api/v1/admin/events/{event_uuid}/banner",
                data=json.dumps(
                    {
                        "upload_id": upload_id,
                        "chunk_index": idx,
                        "chunk_count": len(chunks),
                        "content_type": "image/png",
                        "chunk_base64": base64.b64encode(chunk).decode("ascii"),
                    }
                ),
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(last_resp.status_code, 200, last_resp.content)
            if idx < len(chunks) - 1:
                self.assertFalse(last_resp.json()["complete"])
            else:
                self.assertTrue(last_resp.json()["complete"])
                self.assertEqual(last_resp.json()["size_bytes"], len(payload_bytes))

        banner_resp = self.client.get(f"/events/{public_id}/banner")
        self.assertEqual(banner_resp.status_code, 200)
        self.assertEqual(banner_resp["Content-Type"], "image/png")
        self.assertEqual(banner_resp.content, payload_bytes)

        # Single-shot upload > 64 KB also succeeds when not blocked by edge WAF.
        single_bytes = TINY_PNG + (b"\x09\x08\x07\x06" * 20_000)
        single = self.client.post(
            f"/api/v1/admin/events/{event_uuid}/banner",
            data=json.dumps(
                {
                    "content_type": "image/png",
                    "image_base64": base64.b64encode(single_bytes).decode("ascii"),
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(single.status_code, 200, single.content)
        self.assertEqual(single.json()["size_bytes"], len(single_bytes))

    def test_create_needs_no_picture_and_accepts_one_staged_in_chunks(self) -> None:
        import uuid

        self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "alexeygrigorev", "name": "Alexey Grigorev"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        start = (timezone.now() + timedelta(days=12)).replace(microsecond=0)
        body = {
            "title": "Picture Rule Event",
            "type": "webinar",
            "description": "About it.",
            "speakers": ["alexeygrigorev"],
            "start_datetime": start.isoformat(),
            "publish": True,
        }
        # The event's picture is its HTML/CSS event-art: no uploaded banner needed.
        without = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps({**body, "title": "Picture Rule Event Without Banner"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(without.status_code, 201, without.content)
        self.assertEqual(without.json()["event"]["banner_url"], "")

        # 140 KB in 35 chunks: more than the write rate limit and the 64 KB JSON cap.
        payload_bytes = TINY_PNG + (b"\x01\x02\x03\x04" * 35_000)
        chunks = [payload_bytes[i : i + 4096] for i in range(0, len(payload_bytes), 4096)]
        upload_id = str(uuid.uuid4())
        for idx, chunk in enumerate(chunks):
            headers = dict(self.auth_headers)
            if idx > 0:
                headers["X-Banner-Upload-Chunk"] = "1"
            staged = self.client.post(
                "/api/v1/admin/events",
                data=json.dumps(
                    {
                        "picture_chunk": {
                            "upload_id": upload_id,
                            "chunk_index": idx,
                            "chunk_count": len(chunks),
                            "content_type": "image/png",
                            "chunk_base64": base64.b64encode(chunk).decode("ascii"),
                        }
                    }
                ),
                content_type="application/json",
                headers=headers,
            )
            self.assertEqual(staged.status_code, 200, staged.content)
        self.assertTrue(staged.json()["picture_upload"]["complete"])

        created = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps({**body, "picture": {"upload_id": upload_id}}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(created.status_code, 201, created.content)
        public_id = created.json()["event"]["public_id"]
        banner = self.client.get(f"/events/{public_id}/banner")
        self.assertEqual(banner.content, payload_bytes)

        # The staged chunks were consumed: the upload id cannot create a second event.
        again = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps({**body, "title": "Second", "picture": {"upload_id": upload_id}}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(again.status_code, 400, again.content)
        self.assertEqual(again.json()["error"]["code"], "event_picture_required")

    def test_unhandled_errors_report_specific_cause_instead_of_generic_internal_error(self) -> None:
        from django.db import IntegrityError, NotSupportedError

        speaker = self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "alexeygrigorev", "name": "Alexey Grigorev"}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(speaker.status_code, 201, speaker.content)
        start = (timezone.now() + timedelta(days=15)).replace(microsecond=0)
        created = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": "Error Reporting Event",
                    "description": "About it.",
                    "type": "podcast",
                    "speakers": ["alexeygrigorev"],
                    "start_datetime": start.isoformat(),
                    "publish": False,
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        event_uuid = created.json()["event"]["id"]

        with patch(
            "events.admin_services.publish_event",
            side_effect=NotSupportedError(
                "FOR UPDATE cannot be applied to the nullable side of an outer join"
            ),
        ):
            resp = self.client.post(
                f"/api/v1/admin/events/{event_uuid}/publish",
                data="{}",
                content_type="application/json",
                headers=self.auth_headers,
            )
        self.assertEqual(resp.status_code, 500)
        err = resp.json()["error"]
        self.assertEqual(err["code"], "database_not_supported")
        self.assertIn("NotSupportedError", err["message"])
        self.assertIn("events.manage.publish", err["message"])

        with patch(
            "events.admin_services.publish_event",
            side_effect=IntegrityError("duplicate key"),
        ):
            resp2 = self.client.post(
                f"/api/v1/admin/events/{event_uuid}/publish",
                data="{}",
                content_type="application/json",
                headers=self.auth_headers,
            )
        self.assertEqual(resp2.status_code, 409)
        self.assertEqual(resp2.json()["error"]["code"], "database_integrity_error")

        with patch(
            "events.admin_services.publish_event",
            side_effect=RuntimeError("allocator boom"),
        ):
            resp3 = self.client.post(
                f"/api/v1/admin/events/{event_uuid}/publish",
                data="{}",
                content_type="application/json",
                headers=self.auth_headers,
            )
        self.assertEqual(resp3.status_code, 500)
        self.assertIn("RuntimeError", resp3.json()["error"]["message"])
        self.assertIn("allocator boom", resp3.json()["error"]["message"])

    def test_legacy_event_missing_description_and_picture_repairs_without_a_picture(self) -> None:
        from community_base.events.models import Event

        from event_registrants.models import EventOperatorConfig
        from events.admin_services import publish_event_action
        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        start = (timezone.now() + timedelta(days=10)).replace(microsecond=0)
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Synthetic Incomplete Event",
            event_type="podcast",
            speakers=[("louisfrancoisbouchard", "Louis-Francois Bouchard")],
            description="Placeholder.",
            fields={
                "slug": "synthetic-incomplete-event",
                "platform": "zoom",
                "start_datetime": start,
                "end_datetime": start + timedelta(hours=1),
            },
        )
        publish_event_action(event_id=event.content_id)
        Event.objects.filter(pk=event.pk).update(description="")
        EventOperatorConfig.objects.filter(event=event).delete()
        event.refresh_from_db()

        # Banner-only upload is refused with event_incomplete (missing description).
        banner_only = self.client.post(
            f"/api/v1/admin/events/{event.content_id}/banner",
            data=json.dumps(
                {
                    "content_type": "image/png",
                    "image_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(banner_only.status_code, 409, banner_only.content)
        self.assertEqual(banner_only.json()["error"]["code"], "event_incomplete")

        # A description-only PATCH completes it: no uploaded picture is required.
        desc_only = self.client.patch(
            f"/api/v1/admin/events/{event.content_id}",
            data=json.dumps({"description": "Full event description."}),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(desc_only.status_code, 200, desc_only.content)
        self.assertEqual(desc_only.json()["event"]["banner_url"], "")
        event.refresh_from_db()
        from events.publication import completeness_gaps

        self.assertEqual(completeness_gaps(event), ())

        # Uploading a picture stays optional and supported:
        # Stage picture chunks, then send combined PATCH with description + picture.upload_id.
        upload_id = str(uuid.uuid4())
        staged = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture_chunk": {
                        "upload_id": upload_id,
                        "chunk_index": 0,
                        "chunk_count": 1,
                        "content_type": "image/png",
                        "chunk_base64": base64.b64encode(TINY_PNG).decode("ascii"),
                    }
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(staged.status_code, 200, staged.content)

        repaired = self.client.patch(
            f"/api/v1/admin/events/{event.content_id}",
            data=json.dumps(
                {
                    "description": "Full event description.",
                    "picture": {"upload_id": upload_id},
                }
            ),
            content_type="application/json",
            headers=self.auth_headers,
        )
        self.assertEqual(repaired.status_code, 200, repaired.content)
        payload = repaired.json()["event"]
        self.assertEqual(payload["description"], "Full event description.")
        self.assertTrue(
            payload["banner_url"].startswith(f"/images/events/banners/{event.public_id}/")
        )

        banner_resp = self.client.get(f"/events/{event.public_id}/banner")
        self.assertEqual(banner_resp.status_code, 200)
        self.assertEqual(banner_resp.content, TINY_PNG)

        public_resp = self.client.get(payload["public_path"])
        self.assertEqual(public_resp.status_code, 200)
        self.assertContains(public_resp, "Full event description.")
        self.assertContains(public_resp, payload["banner_url"])


class EventMessageRegisteredBeforeTests(TestCase):
    """``registered_before`` narrows a message to registrations created before a cutoff."""

    # 14:32:05 UTC on 10 December 2026, the moment an event's schedule changed.
    cutoff = datetime(2026, 12, 10, 14, 32, 5, tzinfo=UTC)

    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="message-op",
            email="message-op@dtcdev.click",
            password="pw",
            is_staff=True,
        )
        set_single_studio_role(self.operator, "event_operator")
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="Message Operator",
            identity_snapshot="message-op",
            user=self.operator,
            created_by=self.operator,
        )
        role_group = self.operator.groups.first()
        assert role_group is not None
        principal.permissions.set(role_group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="test-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=["events.manage.message"],
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        self.auth_headers = {"Authorization": f"Bearer {generated.raw}"}
        self.client = Client()

        create_speaker({"short": "alexeygrigorev", "name": "Alexey Grigorev"})
        created = create_event(_payload(title="Rescheduled Webinar", publish=False))["event"]
        self.event_id = created["id"]
        self.event = Event.objects.get(content_id=self.event_id)
        self._seat("before", EventRegistration.Status.CONFIRMED, self.cutoff - timedelta(seconds=1))
        self._seat("at", EventRegistration.Status.CONFIRMED, self.cutoff)
        self._seat("after", EventRegistration.Status.CONFIRMED, self.cutoff + timedelta(seconds=1))
        self._seat("cancelled", EventRegistration.Status.CANCELLED, self.cutoff - timedelta(days=1))
        self._seat("attended", EventRegistration.Status.ATTENDED, self.cutoff - timedelta(days=2))
        self._seat(
            "pending",
            EventRegistration.Status.PENDING_VERIFICATION,
            self.cutoff - timedelta(days=2),
        )
        # Registered before the change, email verified after it: still registered before.
        self._seat(
            "late-confirm", EventRegistration.Status.CONFIRMED, self.cutoff - timedelta(hours=1)
        )
        EventRegistration.objects.filter(normalized_email="late-confirm@example.invalid").update(
            verified_at=self.cutoff + timedelta(hours=1)
        )
        # An earlier registration on another event is not this event's audience.
        other = Event.objects.get(
            content_id=create_event(_payload(title="Unchanged Webinar", publish=False))["event"][
                "id"
            ]
        )
        self._seat(
            "elsewhere",
            EventRegistration.Status.CONFIRMED,
            self.cutoff - timedelta(days=3),
            event=other,
        )

    def _seat(
        self, name: str, status: str, created_at: datetime, *, event: Event | None = None
    ) -> None:
        email = f"{name}@example.invalid"
        seat = EventRegistration.objects.create(
            event=event or self.event,
            original_email=email,
            normalized_email=email,
            status=status,
        )
        EventRegistration.objects.filter(pk=seat.pk).update(created_at=created_at)

    def _message(self, **payload: object):
        return self.client.post(
            f"/api/v1/admin/events/{self.event_id}/message",
            data=json.dumps({"subject": "New time", "body": "We moved the event.", **payload}),
            content_type="application/json",
            headers=self.auth_headers,
        )

    def test_preview_reaches_confirmed_registrants_created_before_the_cutoff(self) -> None:
        # The same instant written with another offset is the same cutoff.
        response = self._message(
            dry_run=True, audience="confirmed", registered_before="2026-12-10T15:32:05+01:00"
        )

        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertEqual(result["dry_run"], True)
        self.assertEqual(result["audience"], "confirmed")
        self.assertEqual(result["registered_before"], "2026-12-10T14:32:05+00:00")
        # before, attended and late-confirm: not the ones at or after the cutoff,
        # not the cancelled or unverified ones, not another event's.
        self.assertEqual(result["recipient_count"], 3)
        self.assertEqual(result["queued"], 0)
        self.assertIsNone(result["announcement_id"])
        self.assertNotIn("@", response.content.decode())

    def test_send_queues_one_durable_delivery_per_previewed_recipient(self) -> None:
        cutoff = "2026-12-10T14:32:05Z"
        preview = self._message(dry_run=True, registered_before=cutoff).json()

        sent = self._message(dry_run=False, registered_before=cutoff)

        self.assertEqual(sent.status_code, 200, sent.content)
        result = sent.json()
        self.assertEqual(result["queued"], 3)
        self.assertEqual(result["recipient_count"], preview["recipient_count"])
        self.assertEqual(result["registered_before"], preview["registered_before"])
        self.assertNotIn("@", sent.content.decode())
        # One announcement the operator can follow in Studio, with one durable
        # delivery per selected address and one job that submits the batch.
        announcement = ServiceAnnouncement.objects.get(pk=result["announcement_id"])
        self.assertEqual(announcement.subject, "New time")
        self.assertEqual(announcement.scope_id, self.event_id)
        self.assertEqual(announcement.author, self.operator)
        self.assertIsNotNone(announcement.queued_at)
        self.assertEqual(announcement.submission_job.handler, "cb_mail.send_service_announcement")
        deliveries = EmailDelivery.objects.filter(purpose="service_announcement")
        self.assertEqual(
            sorted(deliveries.values_list("recipient_email", flat=True)),
            [
                "attended@example.invalid",
                "before@example.invalid",
                "late-confirm@example.invalid",
            ],
        )
        self.assertEqual(
            {delivery.context_data["subject"] for delivery in deliveries}, {"New time"}
        )
        self.assertEqual(
            {delivery.context_data["body"] for delivery in deliveries}, {"We moved the event."}
        )
        # Nothing goes through Django's mail backend, which production points
        # at the console: that path told the operator "sent" and mailed nobody.
        self.assertEqual(mail.outbox, [])

    def test_send_is_recorded_in_the_audit_log_without_addresses(self) -> None:
        sent = self._message(dry_run=False, audience="attended").json()

        audit = AuditEvent.objects.get(
            action="events.admin.messaged", outcome=AuditEvent.Outcome.SUCCEEDED
        )
        self.assertEqual(str(audit.target_id), self.event_id)
        self.assertEqual(audit.actor_id, self.operator.pk)
        self.assertEqual(audit.metadata["announcement_id"], sent["announcement_id"])
        self.assertEqual(audit.metadata["recipient_count"], 1)
        self.assertNotIn("@", json.dumps(audit.metadata))

    def test_preview_writes_nothing(self) -> None:
        self._message(dry_run=True)

        self.assertFalse(ServiceAnnouncement.objects.exists())
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action="events.admin.messaged").exists())

    def test_an_empty_audience_queues_nothing(self) -> None:
        response = self._message(dry_run=False, registered_before="2020-01-01T00:00:00Z")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["recipient_count"], 0)
        self.assertEqual(response.json()["queued"], 0)
        self.assertFalse(ServiceAnnouncement.objects.exists())

    def test_all_active_never_reaches_an_unverified_address(self) -> None:
        self._seat("no-show", EventRegistration.Status.NO_SHOW, self.cutoff - timedelta(days=4))

        self._message(dry_run=False, audience="all_active")

        recipients = set(
            EmailDelivery.objects.filter(purpose="service_announcement").values_list(
                "recipient_email", flat=True
            )
        )
        self.assertIn("no-show@example.invalid", recipients)
        self.assertNotIn("pending@example.invalid", recipients)
        self.assertNotIn("cancelled@example.invalid", recipients)

    def test_missing_cutoff_keeps_the_whole_audience(self) -> None:
        response = self._message(dry_run=True, audience="confirmed")

        self.assertEqual(response.status_code, 200, response.content)
        # before, at, after, attended and late-confirm: everyone who is confirmed
        # or attended today, as before the cutoff existed.
        self.assertEqual(response.json()["recipient_count"], 5)
        self.assertIsNone(response.json()["registered_before"])

    def test_cutoff_combines_with_the_selected_audience(self) -> None:
        active = self._message(
            dry_run=True, audience="all_active", registered_before="2026-12-10T14:32:05Z"
        )
        attended = self._message(
            dry_run=True, audience="attended", registered_before="2026-12-10T14:32:05Z"
        )

        # before, attended and late-confirm; the unverified seat is never messaged.
        self.assertEqual(active.json()["recipient_count"], 3)
        self.assertEqual(attended.json()["recipient_count"], 1)

    def test_studio_route_applies_the_same_cutoff(self) -> None:
        from django.urls import reverse

        from accounts.studio_test_support import authenticated_studio_client, make_studio_user

        studio = authenticated_studio_client(
            make_studio_user(username="studio-message-op", roles=("event_operator",))
        )

        response = studio.post(
            reverse("studio:event-message", args=[self.event.content_id]),
            {
                "subject": "New time",
                "body": "We moved the event.",
                "dry_run": "true",
                "registered_before": "2026-12-10T14:32:05Z",
            },
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["recipient_count"], 3)
        self.assertEqual(response.json()["registered_before"], "2026-12-10T14:32:05+00:00")
        self.assertEqual(response.json()["queued"], 0)

    def test_malformed_or_ambiguous_cutoff_is_refused_before_any_send(self) -> None:
        refused = [
            "2026-12-10T14:32:05",  # no offset: which zone?
            "2026-12-10",  # a date, not an instant
            "2026-12-10T14:32:05-00:00",  # RFC 3339: the offset is unknown
            "2026-12-10 14:32:05Z",  # not the ISO 8601 form
            "2026-12-10T14:32:05Z+00:00",  # two offsets
            "2026-12-10T14:32:05+25:00",  # not an offset
            "2026-02-30T14:32:05Z",  # not a date
            "2026-12-10T14:32:05.1234567Z",  # finer than a microsecond
            "Europe/Berlin",  # a zone name, not an instant
            "1734352225",  # a Unix timestamp
            "",  # present but empty is not the default
            " ",
            None,
            ["2026-12-10T14:32:05Z"],
            20261210,
        ]
        for value in refused:
            with self.subTest(value=value):
                response = self._message(dry_run=False, registered_before=value)

                self.assertEqual(response.status_code, 400, response.content)
                error = response.json()["error"]
                self.assertEqual(error["code"], "validation_error")
                self.assertIn("registered_before", error["message"])
                self.assertIn("explicit UTC offset", error["message"])
        self.assertFalse(ServiceAnnouncement.objects.exists())
        self.assertFalse(EmailDelivery.objects.exists())
        # The refused apply is still an audited management command.
        self.assertEqual(
            AuditEvent.objects.filter(
                action="events.admin.messaged", outcome=AuditEvent.Outcome.DENIED
            ).count(),
            len(refused),
        )
