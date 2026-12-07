"""The on-demand off-site event picture: admin API and the Studio button."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from core.banner_generator import BannerGeneratorError
from event_registrants.models import EventOperatorConfig
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.device_login import EVENT_SCOPES
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.event_pictures import TEST_PICTURE_PAYLOAD

User = get_user_model()
RENDERED = b"\x89PNG\r\n\x1a\n" + b"new-style-picture"


class EventPicturesTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="picture-op", email="picture-op@dtcdev.click", password="pw", is_staff=True
        )
        set_single_studio_role(self.operator, "event_operator")
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="Picture Operator",
            identity_snapshot="picture-op",
            user=self.operator,
            created_by=self.operator,
        )
        group = self.operator.groups.first()
        assert group is not None
        principal.permissions.set(group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="picture-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=list(EVENT_SCOPES),
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        self.headers = {"Authorization": f"Bearer {generated.raw}"}
        self.client = Client()
        self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "picturespeaker", "name": "Picture Speaker"}),
            content_type="application/json",
            headers=self.headers,
        )
        start = (timezone.now() + timedelta(days=5)).replace(microsecond=0)
        created = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": "Database CI/CD",
                    "type": "podcast",
                    "description": "A podcast recording.",
                    "start_datetime": start.isoformat(),
                    "speakers": ["picturespeaker"],
                }
            ),
            content_type="application/json",
            headers=self.headers,
        )
        self.assertEqual(created.status_code, 201, created.content)
        self.event = created.json()["event"]

    def _post(self, body: dict | None = None):
        return self.client.post(
            f"/api/v1/admin/events/{self.event['id']}/pictures",
            data=json.dumps(body or {}),
            content_type="application/json",
            headers=self.headers,
        )

    def _stored(self) -> bytes:
        from content.media_store import media_store, read_media_object
        from events.pictures import banner_media_record

        config = EventOperatorConfig.objects.get(event__public_id=self.event["public_id"])
        assert config.banner_object_key
        return read_media_object(
            media_store(),
            banner_media_record(
                object_key=config.banner_object_key,
                content_type=config.banner_content_type,
                sha256_hex=config.banner_sha256,
            ),
        )

    def test_the_api_renders_every_variant_and_stores_the_card(self) -> None:
        with patch("content.speaker_pictures.render_png", return_value=RENDERED) as render:
            response = self._post()
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["stored"], ["card"])
        self.assertEqual(sorted(body["pictures"]), ["card", "poster", "social"])
        social = body["pictures"]["social"]
        self.assertEqual((social["width"], social["height"]), (1200, 630))
        self.assertEqual(base64.b64decode(social["image_base64"]), RENDERED)
        self.assertEqual(social["sha256"], hashlib.sha256(RENDERED).hexdigest())
        fields = render.call_args_list[0].args[1]
        self.assertEqual(fields["title"], "Database CI/CD")
        self.assertEqual(fields["kind"], "podcast")
        self.assertEqual(json.loads(fields["speakers"])[0]["name"], "Picture Speaker")
        self.assertEqual(self._stored(), RENDERED)

    def test_a_render_only_call_changes_nothing(self) -> None:
        before = self._stored()
        with patch("content.speaker_pictures.render_png", return_value=RENDERED):
            response = self._post({"variants": ["poster"], "store": False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(list(response.json()["pictures"]), ["poster"])
        self.assertEqual(response.json()["stored"], [])
        self.assertEqual(self._stored(), before)

    def test_a_renderer_failure_is_a_named_502_and_keeps_the_old_picture(self) -> None:
        before = self._stored()
        failure = BannerGeneratorError(
            "renderer_unreachable", "The banner generator is unreachable."
        )
        with patch("content.speaker_pictures.render_png", side_effect=failure):
            response = self._post()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["code"], "renderer_unreachable")
        self.assertEqual(self._stored(), before)

    def test_an_unknown_variant_is_refused(self) -> None:
        response = self._post({"variants": ["banner"]})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"]["code"], "unknown_picture_variant")

    def test_the_studio_button_regenerates_and_returns_to_the_event(self) -> None:
        self.client.force_login(self.operator)
        page = f"/studio/events/identities/{self.event['id']}/"
        before = self.client.get(page).content.decode()
        self.assertIn("Generate picture", before)
        self.assertIn(f'action="/studio/events/{self.event["id"]}/pictures/"', before)
        with patch("content.speaker_pictures.render_png", return_value=RENDERED) as render:
            response = self.client.post(f"/studio/events/{self.event['id']}/pictures/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"{page}?picture=generated")
        self.assertEqual(render.call_count, 1)  # the card only
        self.assertEqual(self._stored(), RENDERED)
        self.assertIn(
            "Picture generated in the current style.",
            self.client.get(response["Location"]).content.decode(),
        )
