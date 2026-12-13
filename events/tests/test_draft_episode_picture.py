"""A recorded podcast episode's date-free artwork before it is published (admin API)."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from io import BytesIO
from typing import Any
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone
from PIL import Image

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from accounts.studio_test_support import make_studio_user
from content.models import PodcastEpisodePicture
from core.banner_generator import BannerGeneratorError
from core.models import AuditEvent
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.device_login import EVENT_SCOPES
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_limits import RateLimitExceeded
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.event_pictures import TEST_PICTURE_PAYLOAD

User = get_user_model()
SLUG = "s26e03-how-reliable-are-ai-agents-that-query-live-data"
ROUTE = f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/draft"
TITLE = "How Reliable Are AI Agents That Query Live Data"
ACTION = "podcast.episodes.draft_pictures.downloaded"
FORMATS = (("spotify", "spotify", (1400, 1400)), ("youtube", "poster", (1280, 720)))


def _png(width: int, height: int) -> bytes:
    image = BytesIO()
    Image.new("RGB", (width, height)).save(image, format="PNG")
    return image.getvalue()


class DraftEpisodePictureTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.operator = User.objects.create_user(
            username="draft-op", email="draft-op@dtcdev.click", password="pw", is_staff=True
        )
        set_single_studio_role(self.operator, "event_operator")
        self.client = Client()
        self.write = self._headers(user=self.operator, scopes=list(EVENT_SCOPES))
        self.read = self._headers(
            user=make_studio_user(username="draft-read-cli", roles=("auditor",)),
            scopes=["events.manage.detail"],
        )
        self.client.post(
            "/api/v1/admin/events/speakers",
            data=json.dumps({"short": "draftguest", "name": "Draft Guest"}),
            content_type="application/json",
            headers=self.write,
        )
        # Recorded last week: a dated event whose day must never reach the picture.
        self.recorded = self._event(title=TITLE, kind="podcast", days=-7)
        self.webinar = self._event(title="A Webinar", kind="webinar", days=-6)
        self.tagged = self._event(
            title="Tagged Recording", kind="podcast", days=-5, season=26, episode=4
        )

    def _headers(self, *, user, scopes: list[str]) -> dict[str, str]:
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name=user.username,
            identity_snapshot=user.username,
            user=user,
            created_by=self.operator,
        )
        group = user.groups.first()
        assert group is not None
        principal.permissions.set(group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name=f"{user.username}-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=scopes,
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=self.operator,
        )
        return {"Authorization": f"Bearer {generated.raw}"}

    def _event(self, *, title: str, kind: str, days: int, **numbers) -> dict:
        start = (timezone.now() + timedelta(days=days)).replace(microsecond=0)
        created = self.client.post(
            "/api/v1/admin/events",
            data=json.dumps(
                {
                    "picture": TEST_PICTURE_PAYLOAD,
                    "title": title,
                    "type": kind,
                    "description": "A recording.",
                    "start_datetime": start.isoformat(),
                    "end_datetime": (start + timedelta(hours=1)).isoformat(),
                    "speakers": ["draftguest"],
                    **numbers,
                }
            ),
            content_type="application/json",
            headers=self.write,
        )
        self.assertEqual(created.status_code, 201, created.content)
        return created.json()["event"]

    def _get(self, *, slug: str = SLUG, **params: str) -> Any:
        return self.client.get(
            f"/api/v1/admin/podcast/episodes/{slug}/pictures/draft", params, headers=self.read
        )

    def test_a_recorded_episode_gets_the_date_free_cover_and_poster(self) -> None:
        for platform, variant, dimensions in FORMATS:
            with self.subTest(platform=platform):
                image = _png(*dimensions)
                with patch("content.speaker_pictures.render_png", return_value=image) as render:
                    response = self._get(event=str(self.recorded["public_id"]), format=platform)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn("no-store", response["Cache-Control"])
                body = response.json()
                self.assertEqual(
                    (body["slug"], body["format"], body["variant"], body["template"]),
                    (SLUG, platform, variant, "dtc-podcast-episode"),
                )
                self.assertEqual((body["published"], body["stored"]), (False, []))
                self.assertEqual(body["public_id"], self.recorded["public_id"])
                self.assertEqual(body["title"], TITLE)
                self.assertEqual(body["series"], "DataTalks.Club · S26 E3")
                picture = body["pictures"][variant]
                self.assertEqual((picture["width"], picture["height"]), dimensions)
                self.assertEqual(base64.b64decode(picture["image_base64"]), image)
                self.assertEqual(picture["sha256"], hashlib.sha256(image).hexdigest())
                # The same episode template, at the format's own size, with no
                # date or time field, from the recording's title and guest.
                render.assert_called_once()
                template, fields = render.call_args.args
                self.assertEqual(template, "dtc-podcast-episode")
                self.assertEqual(sorted(fields), ["headline", "series", "speakers", "title"])
                self.assertEqual(fields["title"], TITLE)
                self.assertEqual(
                    [guest["name"] for guest in json.loads(fields["speakers"])], ["Draft Guest"]
                )
                start = self.recorded["start_datetime"][:10]
                self.assertNotIn(start, json.dumps(fields))
                self.assertEqual(
                    (render.call_args.kwargs["width"], render.call_args.kwargs["height"]),
                    dimensions,
                )

    def test_the_event_slug_and_uuid_name_the_same_recording_and_nothing_changes(self) -> None:
        before = self.client.get(
            f"/api/v1/admin/events/{self.recorded['public_id']}", headers=self.read
        ).json()
        image = _png(1400, 1400)
        with patch("content.speaker_pictures.render_png", return_value=image):
            answers = [
                self._get(event=reference, format="spotify").json()
                for reference in (
                    str(self.recorded["public_id"]),
                    self.recorded["slug"],
                    self.recorded["id"],
                )
            ]
        self.assertEqual(
            {answer["pictures"]["spotify"]["sha256"] for answer in answers},
            {hashlib.sha256(image).hexdigest()},
        )
        after = self.client.get(
            f"/api/v1/admin/events/{self.recorded['public_id']}", headers=self.read
        ).json()
        self.assertEqual(before, after)  # the recording is not published, moved or re-pictured
        self.assertFalse(PodcastEpisodePicture.objects.exists())
        self.assertEqual(AuditEvent.objects.filter(action=ACTION).count(), 3)

    def test_missing_or_wrong_input_is_named_before_anything_is_drawn(self) -> None:
        public_id = str(self.recorded["public_id"])
        cases = [
            ({"event": public_id}, SLUG, 400, "unknown_picture_format"),
            ({"event": public_id, "format": "meetup"}, SLUG, 400, "unknown_picture_format"),
            ({"format": "spotify"}, SLUG, 400, "event_required"),
            ({"event": " ", "format": "spotify"}, SLUG, 400, "event_required"),
            (
                {"event": public_id, "format": "spotify"},
                "how-reliable-are-ai-agents",
                400,
                "invalid_episode_slug",
            ),
            ({"event": "999999", "format": "spotify"}, SLUG, 404, "event_not_found"),
            ({"event": "no-such-event", "format": "spotify"}, SLUG, 404, "event_not_found"),
            (
                {"event": str(self.webinar["public_id"]), "format": "spotify"},
                SLUG,
                409,
                "not_a_podcast_recording",
            ),
            (
                {"event": str(self.tagged["public_id"]), "format": "spotify"},
                SLUG,
                409,
                "episode_mismatch",
            ),
        ]
        with patch("content.speaker_pictures.render_png") as render:
            for params, slug, status, code in cases:
                with self.subTest(params=params, slug=slug):
                    response = self._get(slug=slug, **params)
                    self.assertEqual(response.status_code, status, response.content)
                    error = response.json()["error"]
                    self.assertEqual(error["code"], code)
                    self.assertTrue(error["message"])
        render.assert_not_called()
        self.assertFalse(AuditEvent.objects.filter(action=ACTION).exists())

    def test_a_tagged_recording_draws_its_own_numbers(self) -> None:
        with patch("content.speaker_pictures.render_png", return_value=_png(1280, 720)) as render:
            response = self._get(
                slug="s26e04-tagged-recording",
                event=str(self.tagged["public_id"]),
                format="youtube",
            )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(render.call_args.args[1]["series"], "DataTalks.Club · S26 E4")

    def test_a_published_episode_is_sent_to_its_own_download(self) -> None:
        with (
            patch("events.picture_services.catalogue.podcast", return_value={"slug": SLUG}),
            patch("content.speaker_pictures.render_png") as render,
        ):
            response = self._get(event=str(self.recorded["public_id"]), format="spotify")
        self.assertEqual(response.status_code, 409)
        error = response.json()["error"]
        self.assertEqual(error["code"], "episode_published")
        self.assertIn("dtc podcast pictures download", error["message"])
        render.assert_not_called()

    def test_the_published_download_still_refuses_an_unpublished_slug(self) -> None:
        response = self.client.get(
            f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/download",
            {"format": "spotify"},
            headers=self.read,
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"]["code"], "episode_not_found")

    def test_scope_permission_method_and_rate_limit_match_the_published_download(self) -> None:
        params = {"event": str(self.recorded["public_id"]), "format": "spotify"}
        with patch("content.speaker_pictures.render_png") as render:
            self.assertEqual(self.client.get(ROUTE, params).status_code, 401)
            wrong_scope = self._headers(
                user=make_studio_user(username="draft-list-cli", roles=("auditor",)),
                scopes=["events.manage.list"],
            )
            denied = self.client.get(ROUTE, params, headers=wrong_scope)
            self.assertEqual(denied.status_code, 403)
            no_permission = self._headers(
                user=make_studio_user(username="draft-support-cli", roles=("support_operator",)),
                scopes=["events.manage.detail"],
            )
            denied = self.client.get(ROUTE, params, headers=no_permission)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"]["code"], "permission_denied")
            posted = self.client.post(
                ROUTE, data="{}", content_type="application/json", headers=self.read
            )
            self.assertEqual(posted.status_code, 405)
        render.assert_not_called()
        with (
            # Force the deferred (non-inline) admission so the patched
            # ``admit_management`` is the call that decides the budget.
            patch("management_api.authentication._can_inline_admit", return_value=False),
            patch(
                "management_api.authentication.admit_management",
                side_effect=RateLimitExceeded(30),
            ),
            patch("content.speaker_pictures.render_png") as render,
        ):
            limited = self.client.get(ROUTE, params, headers=self.read)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited["Retry-After"], "30")
        render.assert_not_called()

    def test_a_renderer_failure_is_a_named_502_and_records_nothing(self) -> None:
        failure = BannerGeneratorError("renderer_timeout", "The banner generator did not answer.")
        with patch("content.speaker_pictures.render_png", side_effect=failure):
            response = self._get(event=str(self.recorded["public_id"]), format="youtube")
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["code"], "renderer_timeout")
        self.assertFalse(AuditEvent.objects.filter(action=ACTION).exists())
