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

        from content.media_store import MediaStoreUnavailable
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

        resp = self.client.get(f"/{object_key}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.content, TEST_EVENT_PICTURE.data)
        self.assertEqual(resp["Content-Type"], TEST_EVENT_PICTURE.content_type)
        self.assertEqual(resp["Cache-Control"], "public, max-age=31536000, immutable")

        missing = self.client.get(f"/images/events/banners/{event.public_id}/{'0' * 64}.png")
        self.assertEqual(missing.status_code, 404)

        with patch(
            "content.public_views.read_media_object",
            side_effect=MediaStoreUnavailable("down"),
        ):
            outage = self.client.get(f"/{object_key}")
        self.assertEqual(outage.status_code, 502)
        self.assertEqual(outage["Cache-Control"], "no-store")

    def test_backfill_migration_is_idempotent_and_verifies_checksum(self) -> None:
        from importlib import import_module
        from types import SimpleNamespace

        from django.apps import apps
        from django.db import connection

        from content.media_store import media_store, read_media_object
        from events.pictures import banner_media_record
        from test_support.event_pictures import TEST_EVENT_PICTURE

        mig = import_module(
            "event_registrants.migrations.0014_backfill_event_banners_to_s3_and_update_trigger"
        )
        event = Event.objects.first()
        assert event is not None
        EventOperatorConfig.objects.filter(event=event).update(
            banner_image=TEST_EVENT_PICTURE.data,
            banner_object_key="",
            banner_sha256="",
            banner_size_bytes=None,
            banner_content_type=TEST_EVENT_PICTURE.content_type,
        )
        schema_editor = SimpleNamespace(connection=connection)
        mig.backfill_banners_to_s3(apps, schema_editor)
        # Re-run to prove idempotency.
        mig.backfill_banners_to_s3(apps, schema_editor)

        config = EventOperatorConfig.objects.get(event=event)
        self.assertTrue(
            config.banner_object_key.startswith(f"images/events/banners/{event.public_id}/")
        )
        self.assertEqual(config.banner_size_bytes, len(TEST_EVENT_PICTURE.data))
        stored = read_media_object(
            media_store(),
            banner_media_record(
                object_key=config.banner_object_key,
                content_type=config.banner_content_type,
                sha256_hex=config.banner_sha256,
            ),
        )
        self.assertEqual(stored, TEST_EVENT_PICTURE.data)
