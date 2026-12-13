"""Artwork downloads reuse identical PNGs while retaining live access checks."""

from unittest.mock import patch
from uuid import uuid4

from community_base.events.models import Event, EventHost, EventSeries, Host
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content.speaker_pictures import EpisodeSpec, event_spec
from core.models import AuditEvent
from events.lifecycle import PUBLISHED_STATUS
from events.picture_downloads import download_picture_record, picture_events, render_download
from events.picture_services import published_picture_record
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token


class PictureDownloadTests(TestCase):
    event: Event

    @classmethod
    def setUpTestData(cls) -> None:
        cls.event = Event.objects.create(
            content_id=uuid4(),
            title="Picture Cache Regression",
            start_datetime=timezone.now(),
            status=PUBLISHED_STATUS,
        )
        credits = [(3, "Second", "speaker"), (1, "First", "speaker"), (2, "Host", "host")]
        for position, name, role in credits:
            host = Host.objects.create(name=name, slug=name.lower(), kind=role)
            EventHost.objects.create(event=cls.event, host=host, role=role, position=position)

    def test_scoped_record_preserves_public_renderer_inputs_and_speaker_order(self) -> None:
        event = picture_events().get(pk=self.event.pk)
        with CaptureQueriesContext(connection) as queries:
            display = download_picture_record(event)
        public = published_picture_record(self.event.content_id)
        assert public is not None and display is not None
        self.assertEqual(event_spec(display), event_spec(public))
        self.assertEqual([speaker["name"] for speaker in display["speakers"]], ["First", "Second"])
        self.assertEqual(len(queries), 1)

    def test_hidden_active_series_is_still_excluded(self) -> None:
        series = EventSeries.objects.create(name="Hidden", slug="hidden", visibility="hidden")
        Event.objects.filter(pk=self.event.pk).update(event_series=series, series_position=1)
        event = picture_events().get(pk=self.event.pk)
        self.assertIsNone(download_picture_record(event))
        EventSeries.objects.filter(pk=series.pk).update(is_active=False)
        self.assertIsNotNone(download_picture_record(picture_events().get(pk=self.event.pk)))

    def _credential(self) -> tuple[APICredential, str]:
        permission = Permission.objects.get(
            content_type__app_label="event_registrants", codename="view_event_admin"
        )
        principal = create_principal(
            kind=APIPrincipal.Kind.SERVICE,
            name="Artwork reader",
            identity_snapshot="Artwork reader",
            permissions=(permission,),
        )
        token = generate_token()
        credential = APICredential.objects.create(
            principal=principal,
            name="Artwork reader token",
            prefix=token.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(token.secret),
            scopes=["events.manage.detail"],
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
        )
        return credential, token.raw

    @override_settings(BANNER_GENERATOR_URL="https://picture-cache-regression.invalid")
    def test_cache_hit_preserves_bytes_and_audit_and_revocation_still_denies(self) -> None:
        credential, token = self._credential()
        url = f"/api/v1/admin/events/{self.event.content_id}/pictures/download"
        params = {"format": "youtube"}
        headers = {"Authorization": f"Bearer {token}"}
        png = b"\x89PNG\r\n\x1a\n\x00"
        with patch("content.speaker_pictures.render_png", return_value=png) as render:
            first = self.client.get(url, params, headers=headers)
            second = self.client.get(url, params, headers=headers)
            APICredential.objects.filter(pk=credential.pk).update(revoked_at=timezone.now())
            denied = self.client.get(url, params, headers=headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.content, first.content)
        self.assertEqual(denied.status_code, 401)
        render.assert_called_once()
        self.assertEqual(
            AuditEvent.objects.filter(
                action="events.pictures.downloaded",
                target_id=self.event.content_id,
                api_principal=credential.principal,
            ).count(),
            2,
        )

    @override_settings(BANNER_GENERATOR_URL="https://picture-cache-inputs.invalid")
    def test_portrait_change_renders_a_new_png(self) -> None:
        first_speaker = {"name": "Guest", "image_url": "data:image/png;base64,AAAA"}
        changed_speaker = {"name": "Guest", "image_url": "data:image/png;base64,BBBB"}
        first = EpisodeSpec(title="Episode", speakers=(first_speaker,))
        changed = EpisodeSpec(title="Episode", speakers=(changed_speaker,))
        with patch("content.speaker_pictures.render_png", return_value=b"png") as render:
            render_download(first, "spotify")
            render_download(first, "spotify")
            self.assertEqual(render.call_count, 1)
            render_download(changed, "spotify")
            self.assertEqual(render.call_count, 2)
