"""The on-demand off-site event picture: admin API and the Studio button."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from community_base.events.models import Event
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone
from PIL import Image

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from accounts.studio_test_support import make_studio_user
from core.banner_generator import BannerGeneratorError
from core.models import AuditEvent
from event_registrants.models import EventOperatorConfig
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.device_login import EVENT_SCOPES
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_limits import RateLimitExceeded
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
        self.studio_page = f"/studio/events/identities/{self.event['id']}/"
        self.studio_action = f"/studio/events/{self.event['id']}/pictures/"
        self.studio_download = f"/studio/events/{self.event['id']}/pictures/download/"
        self.api_download = f"/api/v1/admin/events/{self.event['public_id']}/pictures/download"

    def _make_api_headers(self, *, username: str, role: str, scopes: list[str]) -> dict[str, str]:
        user = make_studio_user(username=username, roles=(role,))
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name=username,
            identity_snapshot=username,
            user=user,
            created_by=self.operator,
        )
        group = user.groups.first()
        assert group is not None
        principal.permissions.set(group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name=f"{username}-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=scopes,
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        return {"Authorization": f"Bearer {generated.raw}"}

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

    def test_api_download_requires_the_pictures_scope(self) -> None:
        APICredential.objects.filter(name="picture-token").update(scopes=["events.manage.list"])
        with patch("content.speaker_pictures.render_png") as render:
            response = self._post({"variants": ["card"], "store": False})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["error"]["code"], "permission_denied")
        render.assert_not_called()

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

    def test_studio_downloads_the_existing_event_art_without_storing_it(self) -> None:
        reader = make_studio_user(username="picture-reader", roles=("support_operator",))
        self.client.force_login(reader)
        page = self.client.get(self.studio_page)
        self.assertContains(page, "Download Meetup PNG (1000 × 1000)")
        self.assertContains(page, "Download YouTube PNG (1280 × 720)")
        self.assertNotContains(page, "Generate picture")
        before = self._stored()
        event_rows = Event.objects.filter(content_id=self.event["id"])
        config_rows = EventOperatorConfig.objects.filter(event__in=event_rows)
        event_before, config_before = event_rows.values().get(), config_rows.values().get()

        for platform, dimensions in (("meetup", (1000, 1000)), ("youtube", (1280, 720))):
            with self.subTest(platform=platform):
                image = BytesIO()
                Image.new("RGB", dimensions).save(image, format="PNG")
                with patch(
                    "content.speaker_pictures.render_png", return_value=image.getvalue()
                ) as render:
                    response = self.client.post(self.studio_download, {"download": platform})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "image/png")
                self.assertEqual(
                    response["Content-Disposition"],
                    f'attachment; filename="event-{self.event["public_id"]}-{platform}.png"',
                )
                self.assertIn("no-store", response["Cache-Control"])
                self.assertTrue(response.content.startswith(b"\x89PNG\r\n\x1a\n"))
                self.assertEqual(response.content, image.getvalue())
                with Image.open(BytesIO(response.content)) as downloaded:
                    self.assertEqual(downloaded.size, dimensions)
                render.assert_called_once()
                template, fields = render.call_args.args
                self.assertEqual(template, "dtc-event-speaker")
                self.assertEqual(fields["title"], "Database CI/CD")
                self.assertEqual(fields["kind"], "podcast")
                self.assertTrue(fields["date_label"])
                self.assertEqual(json.loads(fields["speakers"])[0]["name"], "Picture Speaker")
                self.assertEqual(
                    (render.call_args.kwargs["width"], render.call_args.kwargs["height"]),
                    dimensions,
                )
        self.assertEqual(self._stored(), before)
        self.assertEqual(event_rows.values().get(), event_before)
        self.assertEqual(config_rows.values().get(), config_before)
        self.assertEqual(
            AuditEvent.objects.filter(
                action="events.pictures.downloaded",
                actor_id=reader.pk,
                outcome=AuditEvent.Outcome.SUCCEEDED,
            ).count(),
            2,
        )

    def test_studio_downloads_require_post_csrf_and_studio_identity_access(self) -> None:
        client = Client(enforce_csrf_checks=True)
        # Anonymous users are redirected to login, never rendering.
        with patch("content.speaker_pictures.render_png") as render:
            anon_response = self.client.post(self.studio_download, {"download": "meetup"})
        self.assertEqual(anon_response.status_code, 302)
        self.assertIn("/login", anon_response["Location"])
        render.assert_not_called()

        # Authenticated member without Studio access is denied.
        member = User.objects.create_user(
            username="regular-member", email="member@dtcdev.click", password="pw", is_staff=False
        )
        client.force_login(self.operator)
        client.get(self.studio_page)
        token = client.cookies["csrftoken"].value
        self.assertEqual(client.get(self.studio_download).status_code, 405)
        self.assertEqual(client.post(self.studio_download, {"download": "meetup"}).status_code, 403)
        client.force_login(member)
        with patch("content.speaker_pictures.render_png") as render:
            response = client.post(
                self.studio_download, {"download": "youtube", "csrfmiddlewaretoken": token}
            )
        self.assertContains(response, "Studio access denied", status_code=403)
        render.assert_not_called()

        # Event-identity reader (auditor) still cannot call Generate picture (write action).
        auditor = make_studio_user(username="picture-auditor", roles=("auditor",))
        client.force_login(auditor)
        with patch("content.speaker_pictures.render_png") as render:
            write_response = client.post(self.studio_action, {"csrfmiddlewaretoken": token})
        self.assertContains(write_response, "Studio access denied", status_code=403)
        render.assert_not_called()

    def test_studio_download_failure_returns_to_the_event_with_retry_feedback(self) -> None:
        self.client.force_login(self.operator)
        before = self._stored()
        failure = BannerGeneratorError("renderer_timeout", "Renderer detail for operators")
        with patch("content.speaker_pictures.render_png", side_effect=failure):
            response = self.client.post(self.studio_download, {"download": "youtube"}, follow=True)
        self.assertContains(response, "The PNG could not be downloaded. Try again in a minute.")
        self.assertContains(response, "Download YouTube PNG")
        self.assertNotContains(response, str(failure))
        self.assertEqual(self._stored(), before)

    def test_studio_download_rate_limit_redirects_without_rendering(self) -> None:
        reader = make_studio_user(username="rate-reader", roles=("auditor",))
        self.client.force_login(reader)
        with (
            patch("studio.event_views.admit", side_effect=RateLimitExceeded(30)),
            patch("content.speaker_pictures.render_png") as render,
        ):
            response = self.client.post(self.studio_download, {"download": "meetup"}, follow=True)
        self.assertContains(
            response, "Too many picture downloads right now. Try again in a minute."
        )
        render.assert_not_called()

    def test_studio_does_not_offer_or_render_downloads_for_a_draft(self) -> None:
        Event.objects.filter(content_id=self.event["id"]).update(status="draft")
        self.client.force_login(self.operator)
        self.assertNotContains(self.client.get(self.studio_page), "Download Meetup PNG")
        with patch("content.speaker_pictures.render_png") as render:
            response = self.client.post(self.studio_download, {"download": "meetup"}, follow=True)
        self.assertContains(response, "This event has no published artwork to download.")
        render.assert_not_called()

    def test_api_read_only_download_allows_event_detail_reader_without_write_grants(self) -> None:
        read_headers = self._make_api_headers(
            username="event-read-cli",
            role="auditor",
            scopes=["events.manage.detail"],
        )
        before = self._stored()
        event_rows = Event.objects.filter(content_id=self.event["id"])
        config_rows = EventOperatorConfig.objects.filter(event__in=event_rows)
        event_before, config_before = event_rows.values().get(), config_rows.values().get()

        # The write route remains denied for this read-only profile.
        with patch("content.speaker_pictures.render_png") as render:
            write_denied = self.client.post(
                f"/api/v1/admin/events/{self.event['public_id']}/pictures",
                data=json.dumps({"variants": ["card"], "store": False}),
                content_type="application/json",
                headers=read_headers,
            )
        self.assertEqual(write_denied.status_code, 403)
        self.assertEqual(write_denied.json()["error"]["code"], "permission_denied")
        render.assert_not_called()

        for platform, variant, dimensions in (
            ("meetup", "card", (1000, 1000)),
            ("youtube", "poster", (1280, 720)),
        ):
            with self.subTest(platform=platform):
                image = BytesIO()
                Image.new("RGB", dimensions).save(image, format="PNG")
                with patch(
                    "content.speaker_pictures.render_png", return_value=image.getvalue()
                ) as render:
                    response = self.client.get(
                        self.api_download, {"format": platform}, headers=read_headers
                    )
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn("no-store", response["Cache-Control"])
                body = response.json()
                self.assertEqual(body["stored"], [])
                self.assertEqual(body["format"], platform)
                self.assertEqual(body["variant"], variant)
                self.assertEqual(body["public_id"], self.event["public_id"])
                picture = body["pictures"][variant]
                self.assertEqual((picture["width"], picture["height"]), dimensions)
                self.assertEqual(base64.b64decode(picture["image_base64"]), image.getvalue())
                self.assertEqual(picture["sha256"], hashlib.sha256(image.getvalue()).hexdigest())
                render.assert_called_once()

        self.assertEqual(self._stored(), before)
        self.assertEqual(event_rows.values().get(), event_before)
        self.assertEqual(config_rows.values().get(), config_before)
        self.assertEqual(
            AuditEvent.objects.filter(
                action="events.pictures.downloaded",
                outcome=AuditEvent.Outcome.SUCCEEDED,
            ).count(),
            2,
        )

    def test_api_read_only_download_enforces_auth_scope_permission_method_draft_and_rate_limit(
        self,
    ) -> None:
        # Anonymous caller is rejected.
        with patch("content.speaker_pictures.render_png") as render:
            anon = self.client.get(self.api_download, {"format": "meetup"})
        self.assertEqual(anon.status_code, 401)
        render.assert_not_called()

        # Token without events.manage.detail scope is denied.
        wrong_scope_headers = self._make_api_headers(
            username="list-only-cli",
            role="auditor",
            scopes=["events.manage.list"],
        )
        with patch("content.speaker_pictures.render_png") as render:
            wrong_scope = self.client.get(
                self.api_download, {"format": "meetup"}, headers=wrong_scope_headers
            )
        self.assertEqual(wrong_scope.status_code, 403)
        self.assertEqual(wrong_scope.json()["error"]["code"], "permission_denied")
        render.assert_not_called()

        # Token with scope but principal lacking view_event_admin is denied.
        no_perm_headers = self._make_api_headers(
            username="support-cli",
            role="support_operator",
            scopes=["events.manage.detail"],
        )
        with patch("content.speaker_pictures.render_png") as render:
            no_perm = self.client.get(
                self.api_download, {"format": "meetup"}, headers=no_perm_headers
            )
        self.assertEqual(no_perm.status_code, 403)
        self.assertEqual(no_perm.json()["error"]["code"], "permission_denied")
        render.assert_not_called()

        read_headers = self._make_api_headers(
            username="detail-cli",
            role="auditor",
            scopes=["events.manage.detail"],
        )
        # POST is refused with 405.
        self.assertEqual(
            self.client.post(
                self.api_download,
                data=json.dumps({"format": "meetup", "store": True}),
                content_type="application/json",
                headers=read_headers,
            ).status_code,
            405,
        )
        # Unknown format is refused with 400.
        bad_format = self.client.get(self.api_download, {"format": "social"}, headers=read_headers)
        self.assertEqual(bad_format.status_code, 400)
        self.assertEqual(bad_format.json()["error"]["code"], "unknown_picture_format")

        # Rate limit returns 429 without rendering.
        with (
            # Force the deferred (non-inline) admission so the patched
            # ``admit_management`` is the call that decides the budget.
            patch("management_api.authentication._can_inline_admit", return_value=False),
            patch(
                "management_api.authentication.admit_management",
                side_effect=RateLimitExceeded(45),
            ),
            patch("content.speaker_pictures.render_png") as render,
        ):
            limited = self.client.get(self.api_download, {"format": "meetup"}, headers=read_headers)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")
        self.assertEqual(limited["Retry-After"], "45")
        render.assert_not_called()

        # Draft event is refused with 409 without rendering.
        Event.objects.filter(content_id=self.event["id"]).update(status="draft")
        with patch("content.speaker_pictures.render_png") as render:
            draft = self.client.get(self.api_download, {"format": "meetup"}, headers=read_headers)
        self.assertEqual(draft.status_code, 409)
        self.assertEqual(draft.json()["error"]["code"], "event_not_published")
        render.assert_not_called()
