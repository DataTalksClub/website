from __future__ import annotations

import struct
from pathlib import Path

from community_base.events.models import Event
from django.test import TestCase

from content.event_banners import EVENT_BANNER_FILENAMES, event_banner_url
from event_registrants.models import EventOperatorConfig
from events.identity import canonical_detail_path
from events.queries import _cached_published_records, published_event_records
from test_support.reference_data import load_reviewed_reference_data

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_PNG_SIZE = (1000, 1000)


class EventBannerTests(TestCase):
    def test_known_event_id_resolves_to_a_static_url(self) -> None:
        identity_id = next(iter(EVENT_BANNER_FILENAMES))

        self.assertEqual(
            event_banner_url({"identity_id": identity_id}),
            f"/static/core/event-banners/{EVENT_BANNER_FILENAMES[identity_id]}",
        )

    def test_unknown_or_malformed_event_identity_uses_the_empty_fallback(self) -> None:
        for event in ({}, {"identity_id": 42}, {"identity_id": "not-mapped"}):
            with self.subTest(event=event):
                self.assertEqual(event_banner_url(event), "")

    def test_every_published_event_banner_is_a_1000_square_png(self) -> None:
        for filename in EVENT_BANNER_FILENAMES.values():
            with self.subTest(filename=filename):
                path = REPOSITORY_ROOT / "core" / "static" / "core" / "event-banners" / filename
                self.assertTrue(path.is_file())
                payload = path.read_bytes()
                self.assertEqual(payload[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack(">II", payload[16:24]), EXPECTED_PNG_SIZE)


class EventBannerPageTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        load_reviewed_reference_data()

    def test_event_pages_preview_as_the_in_app_card_not_the_banner(self) -> None:
        # The uploaded 1000 x 1000 picture (events.pictures) stays an off-site
        # asset for Meetup, YouTube and announcement tooling; the event page
        # itself draws HTML/CSS event-art, never the uploaded banner <img>
        # (owner decision 2026-11-26, reaffirmed 2026-12-07 t4310u).  The page's
        # link preview is the in-app 1200 x 630 card (content.social_images,
        # t4294u/t4295u), named by its digest, never the banner.
        for identity_id in EVENT_BANNER_FILENAMES:
            with self.subTest(identity_id=identity_id):
                event = Event.objects.get(content_id=identity_id)
                response = self.client.get(canonical_detail_path(event.content_id))
                body = response.content.decode()
                image_path = f"/events/{event.public_id}/banner"
                banner_url = f"https://datatalks.club{image_path}"
                projected_event = {
                    record["identity_id"]: record for record in published_event_records()
                }.get(identity_id)

                self.assertEqual(response.status_code, 200)
                assert projected_event is not None
                self.assertNotIn('data-testid="event-banner"', body)
                self.assertNotIn(f'src="{image_path}"', body)
                self.assertIn('data-testid="event-art"', body)
                self.assertIn('<div class="event-art event-art-', body)
                self.assertNotIn(f'og:image" content="{banner_url}"', body)
                self.assertRegex(
                    body,
                    rf'<meta property="og:image" content="https://datatalks.club'
                    rf'/events/{event.public_id}/social/[0-9a-f]{{20}}\.png">',
                )
                self.assertEqual(event.slug, projected_event["slug"])

    def test_a_pre_rule_event_without_a_picture_still_previews_as_its_card(self) -> None:
        event = Event.objects.exclude(content_id__in=EVENT_BANNER_FILENAMES).first()
        self.assertIsNotNone(event)
        assert event is not None
        # A row written before the picture rule: queryset delete bypasses the guard.
        EventOperatorConfig.objects.filter(event=event).delete()
        # The record cache is keyed on table stamps a queryset delete of the
        # operator config does not move, so earlier tests can leave the old
        # record behind; drop it so the page is built from the row as it is.
        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)

        response = self.client.get(canonical_detail_path(event.content_id))
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('data-testid="event-banner"', body)
        # The card is drawn from the record, so no uploaded picture is needed.
        self.assertRegex(
            body,
            rf'<meta property="og:image" content="https://datatalks.club'
            rf'/events/{event.public_id}/social/[0-9a-f]{{20}}\.png">',
        )
        self.assertIn('<meta name="twitter:image"', body)

    def test_content_addressed_banner_url_and_immutable_serving(self) -> None:
        from unittest.mock import patch

        from django.core.cache import caches

        from content.media_store import MediaStoreUnavailable, clear_original_cache, media_store
        from events.pictures import store_event_banner_object
        from test_support.event_pictures import TEST_EVENT_PICTURE

        event = Event.objects.first()
        assert event is not None
        object_key, sha256_hex, size_bytes = store_event_banner_object(event, TEST_EVENT_PICTURE)
        EventOperatorConfig.objects.update_or_create(
            event=event,
            defaults={
                "banner_object_key": object_key,
                "banner_sha256": sha256_hex,
                "banner_size_bytes": size_bytes,
                "banner_content_type": TEST_EVENT_PICTURE.content_type,
            },
        )
        self.assertEqual(
            event_banner_url({"banner_object_key": object_key, "has_uploaded_banner": True}),
            f"/{object_key}",
        )

        clear_original_cache()
        caches["default"].clear()
        self.addCleanup(clear_original_cache)
        store = media_store()
        with patch.object(store, "fetch", wraps=store.fetch) as fetch:
            resp = self.client.get(f"/{object_key}")
            clear_original_cache()  # A different worker can use the shared cache.
            alias = self.client.get(f"/events/{event.public_id}/banner")
        fetch.assert_called_once()
        self.assertEqual(alias.status_code, 200)
        self.assertEqual(alias.content, TEST_EVENT_PICTURE.data)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, TEST_EVENT_PICTURE.data)
        self.assertEqual(resp["Content-Type"], TEST_EVENT_PICTURE.content_type)
        self.assertEqual(resp["Cache-Control"], "public, max-age=31536000, immutable")

        missing = self.client.get(f"/images/events/banners/{event.public_id}/{'0' * 64}.png")
        self.assertEqual(missing.status_code, 404)

        clear_original_cache()
        caches["default"].clear()
        with patch.object(store, "fetch", side_effect=MediaStoreUnavailable("down")):
            outage = self.client.get(f"/{object_key}")
        self.assertEqual(outage.status_code, 502)
        self.assertEqual(outage["Cache-Control"], "no-store")

    def test_banner_misses_skip_media_store_and_template(self) -> None:
        from unittest.mock import patch

        from django.test import RequestFactory

        from content.public_views import event_banner

        event = Event.objects.first()
        assert event is not None
        EventOperatorConfig.objects.filter(event=event).update(banner_object_key="")
        request = RequestFactory().get(f"/events/{event.public_id}/banner")
        with patch("content.public_views.media_store") as store:
            with self.assertNumQueries(1):
                self.assertEqual(
                    event_banner(request, event_id=str(event.public_id)).status_code, 404
                )
            with self.assertNumQueries(0):
                self.assertEqual(event_banner(request, event_id="9" * 100).status_code, 404)
        store.assert_not_called()

    def test_large_banner_uses_the_shared_disk_without_opening_the_store_again(self) -> None:
        from hashlib import sha256
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from django.test import RequestFactory, override_settings

        from content.media_store import clear_original_cache, media_store
        from content.public_views import event_banner
        from events.pictures import banner_media_record

        event = Event.objects.first()
        assert event is not None
        payload = b"banner" * 20_000
        checksum = sha256(payload).hexdigest()
        path = f"/images/events/banners/{event.public_id}/{checksum}.png"
        content_type = "image/png"
        EventOperatorConfig.objects.update_or_create(
            event=event,
            defaults={
                "banner_object_key": path.lstrip("/"),
                "banner_sha256": checksum,
                "banner_content_type": content_type,
            },
        )
        self.addCleanup(clear_original_cache)
        store = media_store()
        store.put(
            banner_media_record(
                object_key=path.lstrip("/"), sha256_hex=checksum, content_type=content_type
            ),
            payload,
        )
        request = RequestFactory().get(f"/events/{event.public_id}/banner")
        with (
            TemporaryDirectory(dir=REPOSITORY_ROOT / ".tmp") as directory,
            override_settings(PUBLIC_MEDIA_DISK_TIER_ROOT=Path(directory)),
            patch.object(store, "fetch", wraps=store.fetch) as fetch,
        ):
            self.assertEqual(event_banner(request, event_id=str(event.public_id)).content, payload)
            fetch.assert_called_once()
            clear_original_cache()
            with patch("content.public_views.media_store") as open_store, self.assertNumQueries(1):
                response = event_banner(request, event_id=str(event.public_id))
            open_store.assert_not_called()
        self.assertEqual(response.content, payload)
