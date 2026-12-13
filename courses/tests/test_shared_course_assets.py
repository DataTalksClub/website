"""Serving of managed shared-curriculum lesson assets and WebP variants."""

import hashlib
import io
from unittest import mock

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from PIL import Image

from courses.models import (
    Course,
    SharedCurriculum,
    SharedCurriculumAsset,
    SharedLesson,
    SharedModule,
)
from courses.views.shared_course_assets import (
    clear_variant_cache,
    course_asset_variant_url,
)

SHA = "a" * 40
CHECKSUM = "b" * 64
LESSON_ID = "33333333-3333-4333-8333-333333333333"
BYTES_CHECKSUM = "c" * 64
STORAGE_KEY = f"shared-lesson/{LESSON_ID}/{SHA}/{BYTES_CHECKSUM}/architecture.svg"
PUBLIC_PATH = f"/course-assets/lessons/{LESSON_ID}/{BYTES_CHECKSUM}/architecture.svg"


def _make_lesson() -> SharedLesson:
    course = Course.objects.create(slug="asset-family", title="Asset Family")
    shared = SharedCurriculum.objects.create(
        course=course,
        parser_version="course-repository-v2",
        source_content_id="11111111-1111-4111-8111-111111111111",
        source_path="course.yaml",
        source_commit_sha=SHA,
        source_checksum="d" * 64,
    )
    module = SharedModule.objects.create(
        curriculum=shared,
        position=0,
        slug="01-agentic-rag",
        title="Agentic RAG",
        source_content_id="22222222-2222-4222-8222-222222222222",
        source_path="01-agentic-rag/module.yaml",
        source_commit_sha=SHA,
        source_checksum="d" * 64,
    )
    return SharedLesson.objects.create(
        module=module,
        position=0,
        slug="01-lesson",
        title="Introduction",
        source_content_id=LESSON_ID,
        source_path="01-agentic-rag/01-lesson.md",
        source_commit_sha=SHA,
        source_checksum="d" * 64,
    )


def make_asset() -> SharedCurriculumAsset:
    lesson = _make_lesson()
    default_storage.save(STORAGE_KEY, ContentFile(b"<svg></svg>\n"))
    return SharedCurriculumAsset.objects.create(
        lesson=lesson,
        source_path="01-agentic-rag/images/architecture.svg",
        public_path=PUBLIC_PATH,
        storage_key=STORAGE_KEY,
        content_type="image/svg+xml",
        byte_size=12,
        source_commit_sha=SHA,
        source_checksum="d" * 64,
    )


def make_raster_asset(
    *,
    width: int = 1800,
    height: int = 900,
    filename: str = "diagram.jpg",
    image_format: str = "JPEG",
    content_type: str = "image/jpeg",
) -> tuple[SharedCurriculumAsset, str]:
    lesson = _make_lesson()
    image = Image.new("RGB", (width, height), color=(36, 98, 180))
    buf = io.BytesIO()
    image.save(buf, format=image_format)
    raw = buf.getvalue()
    checksum = hashlib.sha256(raw).hexdigest()
    storage_key = f"shared-lesson/{LESSON_ID}/{SHA}/{checksum}/{filename}"
    public_path = f"/course-assets/lessons/{LESSON_ID}/{checksum}/{filename}"
    if not default_storage.exists(storage_key):
        default_storage.save(storage_key, ContentFile(raw))
    asset = SharedCurriculumAsset.objects.create(
        lesson=lesson,
        source_path=f"01-agentic-rag/images/{filename}",
        public_path=public_path,
        storage_key=storage_key,
        content_type=content_type,
        byte_size=len(raw),
        source_commit_sha=SHA,
        source_checksum="d" * 64,
    )
    return asset, checksum


class SharedCourseAssetViewTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_variant_cache()

    def test_asset_serves_row_bytes_with_immutable_cache(self) -> None:
        asset = make_asset()

        response = self.client.get(asset.public_path)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"<svg></svg>\n")
        self.assertEqual(response["Content-Type"], "image/svg+xml")
        self.assertIn("immutable", response["Cache-Control"])
        self.assertIn("public", response["Cache-Control"])
        self.assertEqual(response["ETag"], f'"{BYTES_CHECKSUM}"')
        self.assertNotIn("cookie", response.get("Vary", "").casefold())

    def test_asset_reads_one_narrow_row_without_the_lesson_join(self) -> None:
        make_asset()

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(PUBLIC_PATH)

        self.assertEqual(response.status_code, 200)
        sql = [query["sql"] for query in captured.captured_queries]
        self.assertEqual(len(sql), 1, sql)
        self.assertNotIn("JOIN", sql[0])
        self.assertNotIn("source_commit_sha", sql[0])

    def test_asset_returns_304_when_etag_matches(self) -> None:
        asset = make_asset()

        response = self.client.get(
            asset.public_path,
            HTTP_IF_NONE_MATCH=f'"{BYTES_CHECKSUM}"',
        )

        self.assertEqual(response.status_code, 304)
        self.assertEqual(response["ETag"], f'"{BYTES_CHECKSUM}"')
        self.assertIn("immutable", response["Cache-Control"])

    def test_head_is_allowed_and_post_is_not(self) -> None:
        asset = make_asset()

        self.assertEqual(self.client.head(asset.public_path).status_code, 200)
        self.assertEqual(self.client.post(asset.public_path).status_code, 405)

    def test_unknown_or_malformed_paths_are_real_404s(self) -> None:
        make_asset()

        # Well-formed path with no row: 404, never a fallback.
        missing = PUBLIC_PATH.replace(BYTES_CHECKSUM, "e" * 64)
        self.assertEqual(self.client.get(missing).status_code, 404)

        # A checksum segment that is not a sha256 hex string never matches
        # the route at all.
        malformed = PUBLIC_PATH.replace(BYTES_CHECKSUM, "not-a-checksum")
        self.assertEqual(self.client.get(malformed).status_code, 404)

        # Traversal-shaped filenames cannot reach the filesystem.
        traversal = f"/course-assets/lessons/{LESSON_ID}/{BYTES_CHECKSUM}/..%2f..%2fsecret"
        self.assertEqual(self.client.get(traversal).status_code, 404)

    def test_deleted_row_stops_serving(self) -> None:
        asset = make_asset()
        asset.delete()

        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 404)

    def test_raster_variant_serves_resized_webp_with_immutable_headers(self) -> None:
        asset, checksum = make_raster_asset(width=1800, height=900, filename="spam.jpg")
        url = course_asset_variant_url(LESSON_ID, checksum, "spam.jpg", 800)

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        self.assertIn("public", response["Cache-Control"])
        self.assertIn("max-age=31536000", response["Cache-Control"])
        self.assertIn("immutable", response["Cache-Control"])
        self.assertEqual(response["ETag"], f'"{checksum}-w800"')
        self.assertNotIn("cookie", response.get("Vary", "").casefold())
        self.assertLess(len(response.content), asset.byte_size)
        with Image.open(io.BytesIO(response.content)) as rendered:
            self.assertEqual(rendered.format, "WEBP")
            self.assertEqual(rendered.size, (800, 400))

        # Conditional request returns 304 without body.
        not_modified = self.client.get(url, HTTP_IF_NONE_MATCH=f'"{checksum}-w800"')
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified["ETag"], f'"{checksum}-w800"')

    def test_raster_variant_never_upscales_smaller_images(self) -> None:
        _, checksum = make_raster_asset(
            width=600,
            height=300,
            filename="small.png",
            image_format="PNG",
            content_type="image/png",
        )
        url = course_asset_variant_url(LESSON_ID, checksum, "small.png", 1200)

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
        with Image.open(io.BytesIO(response.content)) as rendered:
            self.assertEqual(rendered.format, "WEBP")
            self.assertEqual(rendered.size, (600, 300))

    def test_variant_rejects_svg_and_invalid_widths(self) -> None:
        make_asset()

        svg_variant = course_asset_variant_url(LESSON_ID, BYTES_CHECKSUM, "architecture.svg", 800)
        self.assertEqual(self.client.get(svg_variant).status_code, 404)

        bad_width = f"/images/_course/999/{LESSON_ID}/{BYTES_CHECKSUM}/architecture.svg.webp"
        self.assertEqual(self.client.get(bad_width).status_code, 404)


class CourseAssetVariantStorageReadTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_variant_cache()

    def test_stored_variant_is_read_without_an_exists_probe(self) -> None:
        asset, checksum = make_raster_asset(width=1800, height=900, filename="warm.jpg")
        url = course_asset_variant_url(LESSON_ID, checksum, "warm.jpg", 800)
        self.assertEqual(self.client.get(url).status_code, 200)  # encodes and stores
        clear_variant_cache()

        with mock.patch.object(
            default_storage, "exists", side_effect=AssertionError("exists probed")
        ):
            response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/webp")
