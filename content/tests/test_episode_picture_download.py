"""The on-demand, date-free off-site podcast episode picture: the read-only admin API."""

from __future__ import annotations

import base64
import hashlib
import json
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.utils import timezone
from PIL import Image

from accounts.studio_test_support import make_studio_user
from content import catalogue, podcast_hub
from content.event_content import event_groups
from content.models import PodcastEpisodePicture
from core.banner_generator import BannerGeneratorError
from core.models import AuditEvent
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_limits import RateLimitExceeded
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

User = get_user_model()
SLUG = "synthetic-episode-one"
ROUTE = f"/api/v1/admin/podcast/episodes/{SLUG}/pictures/download"
ACTION = "podcast.episodes.pictures.downloaded"
FORMATS = (("spotify", "spotify", (1400, 1400)), ("youtube", "poster", (1280, 720)))


def _episode() -> dict:
    record = catalogue.podcast(SLUG)
    assert record is not None
    return record


def _png(width: int, height: int) -> bytes:
    image = BytesIO()
    Image.new("RGB", (width, height)).save(image, format="PNG")
    return image.getvalue()


def _series(record: dict) -> str:
    return f"DataTalks.Club · S{record['season']} E{record['episode']}"


class EpisodePictureDownloadTests(TestCase):
    def setUp(self) -> None:
        self.client = Client()
        self.operator = make_studio_user(username="episode-picture-op", roles=("event_operator",))
        self.read = self._headers(
            username="episode-read-cli", role="auditor", scopes=["events.manage.detail"]
        )

    def _headers(self, *, username: str, role: str, scopes: list[str]) -> dict[str, str]:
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

    def test_a_read_only_profile_downloads_the_cover_and_the_poster(self) -> None:
        record = _episode()
        guests = [guest.name for guest in podcast_hub.hub_episode(dict(record)).people]
        for platform, variant, dimensions in FORMATS:
            with self.subTest(platform=platform):
                image = _png(*dimensions)
                with patch("content.speaker_pictures.render_png", return_value=image) as render:
                    response = self.client.get(ROUTE, {"format": platform}, headers=self.read)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertIn("no-store", response["Cache-Control"])
                body = response.json()
                self.assertEqual(body["stored"], [])
                self.assertEqual(
                    (body["slug"], body["format"], body["variant"], body["template"]),
                    (SLUG, platform, variant, "dtc-podcast-episode"),
                )
                self.assertEqual(body["title"], record["title"])
                self.assertEqual(body["series"], _series(record))
                self.assertEqual(list(body["pictures"]), [variant])
                picture = body["pictures"][variant]
                self.assertEqual((picture["width"], picture["height"]), dimensions)
                self.assertEqual(picture["content_type"], "image/png")
                self.assertEqual(base64.b64decode(picture["image_base64"]), image)
                self.assertEqual(picture["sha256"], hashlib.sha256(image).hexdigest())
                # Drawn once, by the episode template, at the format's own size,
                # from the episode's exact title and guests.
                render.assert_called_once()
                template, fields = render.call_args.args
                self.assertEqual(template, "dtc-podcast-episode")
                self.assertEqual(fields["title"], record["title"])
                self.assertEqual(fields["series"], _series(record))
                self.assertEqual(
                    [guest["name"] for guest in json.loads(fields["speakers"])], guests
                )
                self.assertNotIn("date_label", fields)
                self.assertNotIn("time_label", fields)
                self.assertEqual(
                    (render.call_args.kwargs["width"], render.call_args.kwargs["height"]),
                    dimensions,
                )
        # A download stores nothing: the public routes keep whatever they had.
        self.assertFalse(PodcastEpisodePicture.objects.exists())
        self.assertEqual(
            AuditEvent.objects.filter(action=ACTION, outcome=AuditEvent.Outcome.SUCCEEDED).count(),
            2,
        )

    def test_the_same_request_returns_the_same_picture_and_changes_nothing(self) -> None:
        image = _png(1400, 1400)
        PodcastEpisodePicture.objects.create(episode_slug=SLUG, variant="card", image=b"kept")
        with patch("content.speaker_pictures.render_png", return_value=image):
            first = self.client.get(ROUTE, {"format": "spotify"}, headers=self.read).json()
            second = self.client.get(ROUTE, {"format": "spotify"}, headers=self.read).json()
        self.assertEqual(
            first["pictures"]["spotify"]["sha256"], second["pictures"]["spotify"]["sha256"]
        )
        self.assertEqual(
            list(PodcastEpisodePicture.objects.values_list("episode_slug", "variant", "image")),
            [(SLUG, "card", b"kept")],
        )

    def test_a_dated_recording_event_never_puts_a_day_on_the_episode_picture(self) -> None:
        record = _episode()
        event = {
            "type": "podcast",
            "season": record["season"],
            "episode": record["episode"],
            "title": record["title"],
            "starts_at": "2026-01-05T10:00:00+00:00",
            "public_id": 7,
        }
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)
        with (
            patch("content.podcast_hub._podcast_event_records", return_value=(event,)),
            patch("content.speaker_pictures.render_png", return_value=_png(1400, 1400)) as render,
        ):
            self.assertEqual(podcast_hub.event_index().match(record), event)
            self.assertIsNone(podcast_hub.hub_episode(dict(record)).date)
            response = self.client.get(ROUTE, {"format": "spotify"}, headers=self.read)
        self.assertEqual(response.status_code, 200, response.content)
        fields = render.call_args.args[1]
        self.assertEqual(sorted(fields), ["headline", "series", "speakers", "title"])
        self.assertNotIn("2026", json.dumps(fields))

    def test_an_event_reference_is_not_an_episode_and_an_episode_is_not_an_event(self) -> None:
        groups = event_groups()
        event = next(event for event in (*groups.upcoming, *groups.recent) if event["slug"])
        with patch("content.speaker_pictures.render_png") as render:
            # An event's public id, UUID and slug name no published episode.
            for reference in (str(event["public_id"]), str(event["identity_id"]), event["slug"]):
                with self.subTest(reference=reference):
                    response = self.client.get(
                        f"/api/v1/admin/podcast/episodes/{reference}/pictures/download",
                        {"format": "spotify"},
                        headers=self.read,
                    )
                    self.assertEqual(response.status_code, 404)
                    self.assertEqual(response.json()["error"]["code"], "episode_not_found")
            # An episode's source slug names no event.
            response = self.client.get(
                f"/api/v1/admin/events/{SLUG}/pictures/download",
                {"format": "meetup"},
                headers=self.read,
            )
            self.assertEqual(response.status_code, 404)
        render.assert_not_called()

    def test_download_enforces_auth_scope_permission_method_format_and_rate_limit(self) -> None:
        with patch("content.speaker_pictures.render_png") as render:
            anonymous = self.client.get(ROUTE, {"format": "spotify"})
            self.assertEqual(anonymous.status_code, 401)

            # A token without the event-read scope is denied.
            wrong_scope = self._headers(
                username="episode-list-cli", role="auditor", scopes=["events.manage.list"]
            )
            denied = self.client.get(ROUTE, {"format": "spotify"}, headers=wrong_scope)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"]["code"], "permission_denied")

            # The scope alone is not enough: the principal must hold the permission.
            no_permission = self._headers(
                username="episode-support-cli",
                role="support_operator",
                scopes=["events.manage.detail"],
            )
            denied = self.client.get(ROUTE, {"format": "spotify"}, headers=no_permission)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json()["error"]["code"], "permission_denied")

            # The route only reads: a write verb is refused.
            self.assertEqual(
                self.client.post(
                    ROUTE, data="{}", content_type="application/json", headers=self.read
                ).status_code,
                405,
            )

            # An unknown format is refused before anything is looked up or drawn.
            bad_format = self.client.get(ROUTE, {"format": "meetup"}, headers=self.read)
            self.assertEqual(bad_format.status_code, 400)
            self.assertEqual(bad_format.json()["error"]["code"], "unknown_picture_format")

            # A slug that is not a published episode is a not-found.
            missing = self.client.get(
                "/api/v1/admin/podcast/episodes/no-such-episode/pictures/download",
                {"format": "spotify"},
                headers=self.read,
            )
            self.assertEqual(missing.status_code, 404)
            self.assertEqual(missing.json()["error"]["code"], "episode_not_found")
        render.assert_not_called()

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
            limited = self.client.get(ROUTE, {"format": "spotify"}, headers=self.read)
        self.assertEqual(limited.status_code, 429)
        self.assertEqual(limited.json()["error"]["code"], "rate_limited")
        self.assertEqual(limited["Retry-After"], "45")
        render.assert_not_called()

    def test_a_renderer_failure_is_a_named_502_and_stores_nothing(self) -> None:
        failure = BannerGeneratorError(
            "renderer_timeout", "The banner generator did not answer in time."
        )
        with patch("content.speaker_pictures.render_png", side_effect=failure):
            response = self.client.get(ROUTE, {"format": "youtube"}, headers=self.read)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.json()["error"]["code"], "renderer_timeout")
        self.assertFalse(PodcastEpisodePicture.objects.exists())
        self.assertFalse(AuditEvent.objects.filter(action=ACTION).exists())
