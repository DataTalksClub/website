"""Responsive WebP variants of published raster images (content/media_variants.py)."""

from __future__ import annotations

import io
from typing import Any
from unittest.mock import MagicMock, patch

from django.core.cache import caches
from django.template import Context, Template
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from PIL import Image

from content import media_variants
from content.media_store import MediaStoreUnavailable, S3MediaStore

PATH = "/images/posts/2023-11-18-data-engineering-zoomcamp/screenshot.png"
CHECKSUM = "ab" * 32
RECORD = {"public_path": PATH, "content_type": "image/png", "provenance": {"checksum": CHECKSUM}}


def _png(width: int, height: int) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), (40, 120, 200)).save(out, "PNG")
    return out.getvalue()


def _record(path: str) -> dict[str, object] | None:
    return dict(RECORD) if path == PATH else None


@patch("content.media_variants.catalogue.media_at", _record)
class SrcsetTests(SimpleTestCase):
    def test_offers_every_variant_width_below_the_original(self) -> None:
        srcset = media_variants.srcset(PATH, 1300)

        self.assertEqual(
            srcset,
            ", ".join(
                f"/images/_w/{width}/{CHECKSUM[:12]}/posts/2023-11-18-data-engineering-zoomcamp/"
                f"screenshot.png.webp {width}w"
                for width in (480, 800, 1200)
            ),
        )

    def test_a_small_original_or_an_unpublished_path_gets_no_srcset(self) -> None:
        self.assertEqual(media_variants.srcset(PATH, 480), "")
        self.assertEqual(media_variants.srcset("/images/posts/unknown.png", 3000), "")
        self.assertEqual(media_variants.srcset("/static/core/x.png", 3000), "")
        self.assertEqual(media_variants.srcset(PATH, 0), "")

    def test_svg_and_gif_records_are_not_resized(self) -> None:
        with patch(
            "content.media_variants.catalogue.media_at",
            lambda path: {**RECORD, "content_type": "image/svg+xml"},
        ):
            self.assertEqual(media_variants.srcset(PATH, 3000), "")

    def test_the_template_tag_sizes_the_figure_by_its_height_cap(self) -> None:
        rendered = Template(
            "{% load responsive_images %}"
            "{% responsive_image src 2562 1404 as r %}{{ r.sizes }}|{{ r.srcset|length }}"
        ).render(Context({"src": PATH}))

        # 320px tall at 2562x1404 is 584px wide, under the 704px reading column.
        self.assertTrue(rendered.startswith("min(calc(100vw - 2rem), 584px)|"))
        self.assertNotEqual(rendered.split("|")[1], "0")

    def test_a_body_figure_is_not_a_link_to_its_own_file(self) -> None:
        """A click on an article picture never leaves the page for the raw file."""

        sections = [{"kind": "image", "src": PATH, "alt": "Shot", "width": 2562, "height": 1404}]
        rendered = render_to_string("public/_prose_blocks.html", {"sections": sections})

        self.assertIn('<source type="image/webp"', rendered)
        self.assertIn(f'src="{PATH}"', rendered)
        self.assertNotIn("<a ", rendered)
        self.assertNotIn(f'href="{PATH}"', rendered)

    def test_a_webp_original_is_offered_in_smaller_copies(self) -> None:
        webp = PATH.removesuffix(".png") + ".webp"
        with patch(
            "content.media_variants.catalogue.media_at",
            lambda path: {**RECORD, "public_path": webp, "content_type": "image/webp"},
        ):
            self.assertIn(" 800w", media_variants.srcset(webp, 1536))

    def test_small_image_uses_digest_keyed_variants_with_srcset(self) -> None:
        avatar = "/images/authors/alexeygrigorev.jpg"
        avatar_record = {
            "public_path": avatar,
            "content_type": "image/jpeg",
            "width": 800,
            "height": 800,
            "provenance": {"checksum": CHECKSUM},
        }
        with patch(
            "content.media_variants.catalogue.media_at",
            lambda p: avatar_record if p == avatar else None,
        ):
            result = media_variants.small_image(avatar, 96, sizes="72px")
        self.assertEqual(
            result["src"],
            f"/images/_w/96/{CHECKSUM[:12]}/authors/alexeygrigorev.jpg.webp",
        )
        self.assertEqual(
            result["srcset"],
            ", ".join(
                f"/images/_w/{w}/{CHECKSUM[:12]}/authors/alexeygrigorev.jpg.webp {w}w"
                for w in (96, 192, 256)
            ),
        )
        self.assertEqual(result["sizes"], "72px")

    def test_small_image_falls_back_when_original_is_smaller_than_variants(self) -> None:
        tiny = "/images/authors/tiny.jpg"
        tiny_record = {
            "public_path": tiny,
            "content_type": "image/jpeg",
            "width": 64,
            "height": 64,
            "provenance": {"checksum": CHECKSUM},
        }
        with patch(
            "content.media_variants.catalogue.media_at",
            lambda p: tiny_record if p == tiny else None,
        ):
            result = media_variants.small_image(tiny, 96)
        self.assertEqual(result, {"src": tiny, "srcset": "", "sizes": ""})


class RenderVariantTests(SimpleTestCase):
    def setUp(self) -> None:
        media_variants._cache.clear()
        caches["default"].clear()

    def test_encodes_a_webp_at_the_requested_width_and_keeps_the_ratio(self) -> None:
        with patch(
            "content.media_variants.read_media_object", return_value=_png(2000, 1000)
        ) as read:
            payload = media_variants.render_variant(RECORD, 800)
            again = media_variants.render_variant(RECORD, 800)

        image = Image.open(io.BytesIO(payload))
        self.assertEqual(image.format, "WEBP")
        self.assertEqual(image.size, (800, 400))
        self.assertEqual(payload, again)
        # The second call is served from the in-process cache.
        self.assertEqual(read.call_count, 1)

    def test_a_width_at_or_above_the_original_has_no_variant(self) -> None:
        with patch("content.media_variants.read_media_object", return_value=_png(600, 300)):
            with self.assertRaises(media_variants.VariantTooWide):
                media_variants.render_variant(RECORD, 800)

    def test_serves_from_shared_cache_when_in_process_cache_is_cold(self) -> None:
        with patch(
            "content.media_variants.read_media_object", return_value=_png(2000, 1000)
        ) as read:
            first = media_variants.render_variant(RECORD, 800)
            media_variants._cache.clear()
            second = media_variants.render_variant(RECORD, 800)

        self.assertEqual(first, second)
        self.assertEqual(read.call_count, 1)

    def test_serves_pregenerated_variant_from_s3_without_reading_original(self) -> None:
        pregenerated = b"RIFFpregeneratedwebp"
        fake_store = MagicMock()
        fake_store.prefix = ""
        fake_store.fetch_variant.return_value = pregenerated

        with (
            patch("content.media_variants.media_store", return_value=fake_store),
            patch("content.media_variants.read_media_object") as read_original,
        ):
            result = media_variants.render_variant(RECORD, 800)

        self.assertEqual(result, pregenerated)
        read_original.assert_not_called()
        fake_store.fetch_variant.assert_called_once_with(
            f"images/_w/800/{CHECKSUM[:12]}/posts/2023-11-18-data-engineering-zoomcamp/screenshot.png.webp"
        )
        fake_store.put_variant.assert_not_called()

    def test_cold_miss_writes_through_to_s3_store(self) -> None:
        fake_store = MagicMock()
        fake_store.prefix = ""
        fake_store.fetch_variant.return_value = None
        fake_store.put_variant.return_value = True

        with (
            patch("content.media_variants.media_store", return_value=fake_store),
            patch("content.media_variants.read_media_object", return_value=_png(2000, 1000)),
        ):
            payload = media_variants.render_variant(RECORD, 800)

        fake_store.put_variant.assert_called_once_with(
            f"images/_w/800/{CHECKSUM[:12]}/posts/2023-11-18-data-engineering-zoomcamp/screenshot.png.webp",
            payload,
            content_type="image/webp",
            cache_control=media_variants.VARIANT_CACHE_CONTROL,
        )


class PregenerateMissingTests(SimpleTestCase):
    def setUp(self) -> None:
        media_variants._cache.clear()
        caches["default"].clear()

    def test_pregenerate_skips_existing_and_decodes_each_original_once(self) -> None:
        avatar_record = {
            "public_path": "/images/authors/alice.jpg",
            "record_key": "images/authors/alice.jpg",
            "content_type": "image/jpeg",
            "width": 800,
            "height": 800,
            "provenance": {"checksum": CHECKSUM},
        }
        already_key = media_variants.variant_object_key(avatar_record, 96)
        fake_store = MagicMock()
        fake_store.prefix = ""
        fake_store.existing_variant_keys.return_value = {already_key}
        fake_store.put_variant.return_value = True

        with (
            patch("content.media_variants.catalogue.media", return_value=[avatar_record]),
            patch(
                "content.media_variants.read_media_object", return_value=_png(800, 800)
            ) as read_original,
        ):
            report = media_variants.pregenerate_missing(store=fake_store)

        self.assertEqual(report, {"generated": 2, "skipped": 1, "failed": 0})
        self.assertEqual(read_original.call_count, 1)
        uploaded_keys = {call.args[0] for call in fake_store.put_variant.call_args_list}
        self.assertEqual(
            uploaded_keys,
            {
                media_variants.variant_object_key(avatar_record, 192),
                media_variants.variant_object_key(avatar_record, 256),
            },
        )
        # Small variants are warmed in the shared cache as well.
        self.assertIsNotNone(caches["default"].get(media_variants._shared_cache_key(CHECKSUM, 192)))

    def test_s3_existing_keys_excludes_pregenerated_variants(self) -> None:
        store = S3MediaStore(
            bucket="dtc-website-media",
            prefix="",
            region="eu-west-1",
            endpoint_url="",
            timeout_seconds=5.0,
            maximum_object_bytes=8 * 1024 * 1024,
        )
        fake_client = MagicMock()
        fake_client.list_objects_v2.return_value = {
            "Contents": [
                {"Key": "images/authors/alice.jpg"},
                {"Key": "images/_w/96/abcdef123456/authors/alice.jpg.webp"},
                {"Key": "images/posts/hello.png"},
            ],
            "IsTruncated": False,
        }
        store._cached_client = fake_client

        self.assertEqual(
            store.existing_keys(),
            ("images/authors/alice.jpg", "images/posts/hello.png"),
        )


@patch("content.media_variants.catalogue.media_at", _record)
class VariantViewTests(TestCase):
    url = (
        f"/images/_w/800/{CHECKSUM[:12]}/posts/2023-11-18-data-engineering-zoomcamp/"
        "screenshot.png.webp"
    )

    def setUp(self) -> None:
        media_variants._cache.clear()
        caches["default"].clear()

    def test_serves_an_immutable_webp(self) -> None:
        with patch("content.media_variants.read_media_object", return_value=_png(1600, 900)):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertEqual(response["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertEqual(Image.open(io.BytesIO(response.content)).size, (800, 450))

    def test_unknown_widths_and_paths_are_not_found(self) -> None:
        self.assertEqual(self.client.get(self.url.replace("/800/", "/700/")).status_code, 404)
        self.assertEqual(
            self.client.get(f"/images/_w/800/{CHECKSUM[:12]}/posts/missing.png.webp").status_code,
            404,
        )

    def test_a_width_wider_than_the_original_is_not_found(self) -> None:
        with patch("content.media_variants.read_media_object", return_value=_png(700, 400)):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_a_stale_digest_redirects_to_the_current_variant_uncached(self) -> None:
        response = self.client.get(self.url.replace(CHECKSUM[:12], "0" * 12))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], self.url)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_an_unreadable_original_fails_closed(self) -> None:
        with patch(
            "content.media_variants.read_media_object",
            side_effect=MediaStoreUnavailable("store-unavailable"),
        ):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 502)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_carries_a_checksum_etag_and_no_cookie_vary(self) -> None:
        with patch("content.media_variants.read_media_object", return_value=_png(1600, 900)):
            response = self.client.get(self.url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["ETag"], f'"{CHECKSUM}-w800"')
        self.assertNotIn("cookie", response.get("Vary", "").casefold())

    def test_a_matching_if_none_match_gets_304_without_any_read(self) -> None:
        reader = MagicMock(side_effect=AssertionError("the 304 must not read the original"))
        store = MagicMock(side_effect=AssertionError("the 304 must not open the store"))
        with (
            patch("content.media_variants.read_media_object", reader),
            patch("content.media_variants.media_store", store),
            patch("content.media_variants._shared_cache_get", reader),
        ):
            for header in (f'"{CHECKSUM}-w800"', f'W/"{CHECKSUM}-w800"', f'"x", "{CHECKSUM}-w800"'):
                with self.subTest(header=header):
                    response = self.client.get(self.url, HTTP_IF_NONE_MATCH=header)
                    self.assertEqual(response.status_code, 304)
                    self.assertEqual(response.content, b"")
                    self.assertEqual(response["ETag"], f'"{CHECKSUM}-w800"')
                    self.assertEqual(
                        response["Cache-Control"], "public, max-age=31536000, immutable"
                    )
                    self.assertNotIn("cookie", response.get("Vary", "").casefold())

    def test_another_width_or_original_etag_does_not_match(self) -> None:
        with patch("content.media_variants.read_media_object", return_value=_png(1600, 900)):
            for header in (f'"{CHECKSUM}-w480"', f'"{CHECKSUM}"'):
                with self.subTest(header=header):
                    response = self.client.get(self.url, HTTP_IF_NONE_MATCH=header)
                    self.assertEqual(response.status_code, 200)


class WebpDimensionsTests(SimpleTestCase):
    """An article's WebP figure gets its pixel size, so the page reserves its box."""

    def test_reads_the_size_of_every_webp_image_chunk(self) -> None:
        import tempfile
        from pathlib import Path

        from content.projection_helpers import _image_dimensions

        cases: dict[str, tuple[dict[str, Any], str, bytes]] = {
            "lossy": ({"quality": 82}, "RGB", b"VP8 "),
            "lossless": ({"lossless": True}, "RGB", b"VP8L"),
            "extended": ({"quality": 82}, "RGBA", b"VP8X"),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (options, mode, chunk) in cases.items():
                with self.subTest(name):
                    out = io.BytesIO()
                    Image.new(mode, (1536, 1024), (40, 120, 200, 128)[: len(mode)]).save(
                        out, "WEBP", **options
                    )
                    self.assertEqual(out.getvalue()[12:16], chunk)
                    path = Path(directory) / f"{name}.webp"
                    path.write_bytes(out.getvalue())
                    self.assertEqual(_image_dimensions(path), (1536, 1024))
