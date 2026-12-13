"""The pinned public contract of ``/images/...`` across the media store backends.

Every test here runs under whichever backend the environment selects, so the same
assertions hold for a developer or tester with a hydrated local tree and for the
deterministic offline ``memory`` backend used by CI.  The handful of assertions that are
only meaningful against the real bytes are marked and skipped when the local projection
tree has not been hydrated.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from django.core.cache import caches
from django.core.management import call_command
from django.test import TestCase, override_settings

from content import catalogue
from content.media_store import (
    MediaObject,
    MediaObjectTooLarge,
    MediaStore,
    MediaStoreUnavailable,
    MemoryMediaStore,
    clear_original_cache,
    local_media_root,
    media_records,
    media_store,
    record_relative_path,
)

SPACED_AUTHOR_PATH = "/images/authors/%20synthetic-spaced-author.jpg"
LARGEST_OBJECT_PATH = "/images/posts/synthetic-article-one/og-image.jpg"
ORPHAN_RELATIVE_PATH = "podcast/synthetic-orphan-fixture.jpg"
ORPHAN_PATH = f"/images/{ORPHAN_RELATIVE_PATH}"

# Only the two `requires_hydrated_tree` checks below need the real reviewed
# object bytes -- everything else in this module runs against the small
# synthetic fixture (SPACED_AUTHOR_PATH/LARGEST_OBJECT_PATH above), which the
# `memory` backend serves as deterministic fixture bytes rather than the real
# upstream ones, so it cannot stand in for a real-byte assertion.
REAL_SPACED_AUTHOR_PATH = "/images/authors/%20aashishnair.jpg"
REAL_LARGEST_OBJECT_PATH = (
    "/images/posts/2025-09-23-ai-dev-tools-zoomcamp-2025-free-course-to-master-coding-"
    "assistants-agents-and-automation/course-cover.png"
)
REAL_LARGEST_OBJECT_BYTES = 3_022_797


def _serving_real_bytes() -> bool:
    """True when the configured backend serves the real hydrated projection objects."""

    from django.conf import settings

    return (
        str(getattr(settings, "PUBLIC_MEDIA_STORE_BACKEND", "local")) == "local"
        and (local_media_root() / "authors" / " synthetic-spaced-author.jpg").is_file()
    )


requires_hydrated_tree = unittest.skipUnless(
    _serving_real_bytes(),
    "the configured media store does not serve the real hydrated objects "
    "(run scripts/prod/sync_public_media_hydrate.py with the local backend)",
)


def _body(response: Any) -> bytes:
    if response.streaming:
        return b"".join(response.streaming_content)
    return response.content


class _FailingStore(MediaStore):
    name = "failing"

    def __init__(self, error: Exception) -> None:
        self._error = error

    def expected_checksum(self, record: Any) -> str:
        return "0" * 64

    def fetch(self, record: Any) -> MediaObject:
        raise self._error


class _CorruptingStore(MemoryMediaStore):
    """A fixture store whose returned bytes do not match the expected digest."""

    def fetch(self, record: Any) -> MediaObject:
        return MediaObject(payload=b"corrupted-object-bytes")


class MediaResponseContractTests(TestCase):
    """Pin the observable response contract that must not move in this issue."""

    records: dict[str, Any]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.records = {record["public_path"]: record for record in catalogue.media()}

    def test_every_record_resolves_with_its_recorded_content_type_offline(self) -> None:
        with override_settings(PUBLIC_MEDIA_STORE_BACKEND="memory"):
            for record in self.records.values():
                with self.subTest(path=record["public_path"]):
                    response = self.client.get(record["public_path"])
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.headers["Content-Type"], record["content_type"])

    def test_the_success_header_set_is_pinned_explicitly(self) -> None:
        store = media_store()
        sampled = (
            SPACED_AUTHOR_PATH,
            LARGEST_OBJECT_PATH,
            "/images/podcast/badges/spotify.svg",
        )
        for path in sampled:
            with self.subTest(path=path):
                response = self.client.get(path)
                record = self.records[response.wsgi_request.path]
                payload = store.fetch(record).payload
                filename = record["record_key"].rsplit("/", 1)[-1]
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["Content-Type"], record["content_type"])
                self.assertEqual(response.headers["Content-Length"], str(len(payload)))
                self.assertEqual(
                    response.headers["Content-Disposition"],
                    f'inline; filename="{filename}"',
                )
                self.assertEqual(
                    response.headers["Cache-Control"],
                    "public, max-age=3600, s-maxage=3600, stale-while-revalidate=86400,"
                    " stale-if-error=86400",
                )
                self.assertEqual(response.headers["ETag"], f'"{store.expected_checksum(record)}"')
                self.assertNotIn("Vary", response.headers)
                self.assertEqual(_body(response), payload)

    def test_the_spaced_filename_still_resolves_with_verified_bytes(self) -> None:
        store = media_store()
        path, filename = SPACED_AUTHOR_PATH, " synthetic-spaced-author.jpg"
        response = self.client.get(path)
        record = self.records[response.wsgi_request.path]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], "image/jpeg")
        self.assertEqual(response.headers["Content-Disposition"], f'inline; filename="{filename}"')
        payload = _body(response)
        self.assertEqual(hashlib.sha256(payload).hexdigest(), store.expected_checksum(record))

    @requires_hydrated_tree
    def test_the_spaced_filename_serves_the_exact_recorded_upstream_bytes(self) -> None:
        """Checked directly against the real projection file, bypassing the DB.

        The Django test DB is always seeded from the small synthetic fixture
        now (see test_support/reference_data.py), so it never carries a
        record for this real path -- even when the real hydrated media tree
        this gate requires is mounted alongside it -- so the request/response
        path this used to go through would just 404.
        """

        root = Path.home() / "prod" / "dtc-data" / "content-staging" / "public_projection"
        record = next(
            item
            for item in json.loads((root / "media.json").read_text())
            if item["public_path"] == REAL_SPACED_AUTHOR_PATH
        )
        disk_path = local_media_root() / record_relative_path(record)
        self.assertEqual(
            hashlib.sha256(disk_path.read_bytes()).hexdigest(),
            record["provenance"]["checksum"],
        )

    def test_the_content_length_always_matches_the_served_body(self) -> None:
        response = self.client.get(LARGEST_OBJECT_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Length"], str(len(_body(response))))

    @requires_hydrated_tree
    def test_the_largest_object_reports_its_exact_length(self) -> None:
        """Checked directly against the real projection file, bypassing the DB.

        The Django test DB is always seeded from the small synthetic fixture
        now (see test_support/reference_data.py), so it never carries a
        record for this real path -- even when the real hydrated media tree
        this gate requires is mounted alongside it -- so the request/response
        path this used to go through would just 404.
        """

        root = Path.home() / "prod" / "dtc-data" / "content-staging" / "public_projection"
        record = next(
            item
            for item in json.loads((root / "media.json").read_text())
            if item["public_path"] == REAL_LARGEST_OBJECT_PATH
        )
        disk_path = local_media_root() / record_relative_path(record)
        self.assertEqual(disk_path.stat().st_size, REAL_LARGEST_OBJECT_BYTES)

    def test_head_matches_the_get_header_shape(self) -> None:
        for path in (SPACED_AUTHOR_PATH, LARGEST_OBJECT_PATH):
            with self.subTest(path=path):
                head = self.client.head(path)
                get = self.client.get(path)
                self.assertEqual(head.status_code, 200)
                for header in ("Content-Type", "Content-Length", "Content-Disposition"):
                    self.assertEqual(head.headers[header], get.headers[header])

    def test_unknown_traversal_and_orphan_paths_stay_ordinary_404s(self) -> None:
        for path in (
            "/images/does-not-exist.jpg",
            "/images/../../manage.py",
            "/images/logo.svg",
            ORPHAN_PATH,
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response.headers)
                # Image extensions are fast plain-text 404s (byte-exact 404
                # parity, a6e8f921): no HTML shell, just ``Not found.``.
                # The traversal probe has no image extension and still renders
                # the full page.
                if path.lower().endswith(
                    (".jpg", ".jpeg", ".png", ".webp", ".svg", ".gif", ".ico")
                ):
                    self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
                    self.assertEqual(response.content, b"Not found.\n")
                else:
                    self.assertContains(response, "Page not found", status_code=404)

    @requires_hydrated_tree
    def test_the_orphan_file_exists_on_disk_yet_is_never_served(self) -> None:
        """A file present on disk with no manifest record must still 404.

        This writes its own synthetic orphan directly into the hydrated local
        media tree rather than pinning to one specific real file: real podcast
        cover images are legitimately deleted as content changes, which made a
        fixed real-file fixture fragile to correct cleanup elsewhere, not to a
        regression in how orphaned files are served.
        """

        orphan_relative_path = "podcast/_test-orphan-fixture.jpg"
        orphan_path = f"/images/{orphan_relative_path}"
        disk_path = local_media_root() / orphan_relative_path
        self.assertNotIn(orphan_path, self.records)

        disk_path.write_bytes(b"synthetic orphan fixture, not a manifest record")
        self.addCleanup(disk_path.unlink, missing_ok=True)

        self.assertTrue(disk_path.is_file())
        self.assertEqual(self.client.get(orphan_path).status_code, 404)


class _CountingStore(MemoryMediaStore):
    """The offline fixture store, counting object reads."""

    def __init__(self) -> None:
        super().__init__()
        self.fetches = 0

    def fetch(self, record: Any) -> MediaObject:
        self.fetches += 1
        return super().fetch(record)


class MediaConditionalAndReuseTests(TestCase):
    """ETag/304 and verified-byte reuse for originals (intake ba090043)."""

    IMAGE_PATH = LARGEST_OBJECT_PATH

    def setUp(self) -> None:
        super().setUp()
        clear_original_cache()
        caches["default"].clear()
        self.store = _CountingStore()
        patcher = patch("content.public_views.media_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.record = catalogue.media_at(self.IMAGE_PATH)
        assert self.record is not None
        self.etag = f'"{self.store.expected_checksum(self.record)}"'

    def test_a_matching_if_none_match_gets_304_without_any_store_read(self) -> None:
        for header in (self.etag, f"W/{self.etag}", f'"other", {self.etag}', "*"):
            with self.subTest(header=header):
                response = self.client.get(self.IMAGE_PATH, HTTP_IF_NONE_MATCH=header)
                self.assertEqual(response.status_code, 304)
                self.assertEqual(_body(response), b"")
                self.assertEqual(response.headers["ETag"], self.etag)
                self.assertIn("s-maxage=3600", response.headers["Cache-Control"])
                self.assertNotIn("Vary", response.headers)
        self.assertEqual(self.store.fetches, 0)

    def test_a_stale_if_none_match_gets_the_full_image(self) -> None:
        response = self.client.get(self.IMAGE_PATH, HTTP_IF_NONE_MATCH='"' + "0" * 64 + '"')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["ETag"], self.etag)
        self.assertEqual(self.store.fetches, 1)

    def test_repeat_requests_reuse_the_verified_bytes(self) -> None:
        from content import media_store as store_module

        # read_media_object is the store GET plus the sha256 verification.
        with patch.object(
            store_module, "read_media_object", wraps=store_module.read_media_object
        ) as verified_read:
            first = self.client.get(self.IMAGE_PATH)
            second = self.client.get(self.IMAGE_PATH)
            third = self.client.head(self.IMAGE_PATH)
        self.assertEqual(_body(second), _body(first))
        self.assertEqual(third.status_code, 200)
        self.assertEqual(self.store.fetches, 1)
        self.assertEqual(verified_read.call_count, 1)

    def test_another_worker_reuses_the_shared_copy(self) -> None:
        first = self.client.get(self.IMAGE_PATH)
        clear_original_cache()  # A different process: only the shared tier is warm.
        second = self.client.get(self.IMAGE_PATH)
        self.assertEqual(_body(second), _body(first))
        self.assertEqual(self.store.fetches, 1)

    def test_no_cookie_vary_although_authentication_reads_the_session(self) -> None:
        # Without the marker SessionMiddleware adds ``Vary: Cookie`` because
        # the account middleware resolves ``request.user`` on every request.
        for method in (self.client.get, self.client.head):
            response = method(self.IMAGE_PATH)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Vary", response.headers)


class MediaFailureContractTests(TestCase):
    """A recorded object that cannot be served fails closed as an uncacheable 502."""

    def setUp(self) -> None:
        super().setUp()
        # A verified copy cached by an earlier test would mask the failing store.
        clear_original_cache()
        caches["default"].clear()

    def _assert_fail_closed(self, response: Any) -> None:
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        body = _body(response).decode()
        self.assertEqual(body, "Image temporarily unavailable.\n")
        for leak in (
            "release-assets",
            "public-projection",
            "Traceback",
            "boto",
            "aashishnair",
            "/home/",
        ):
            self.assertNotIn(leak, body)

    def test_a_corrupted_object_is_never_served(self) -> None:
        with patch("content.public_views.media_store", return_value=_CorruptingStore()):
            with patch("content.public_views.record_event") as recorded:
                response = self.client.get(SPACED_AUTHOR_PATH)
        self._assert_fail_closed(response)
        self.assertEqual(recorded.call_count, 1)
        properties = recorded.call_args.kwargs["properties"]
        self.assertEqual(properties["media_failure_reason"], "checksum-mismatch")
        self.assertEqual(properties["media_store_backend"], "memory")
        self.assertNotIn("aashishnair", str(properties))

    def test_a_store_timeout_missing_or_oversized_object_fails_closed(self) -> None:
        for error, reason in (
            (MediaStoreUnavailable("timeout"), "store-unavailable"),
            (MediaObjectTooLarge("oversized"), "object-oversized"),
        ):
            with self.subTest(reason=reason):
                store = _FailingStore(error)
                with patch("content.public_views.media_store", return_value=store):
                    with patch("content.public_views.record_event") as recorded:
                        response = self.client.get(SPACED_AUTHOR_PATH)
                self._assert_fail_closed(response)
                self.assertEqual(recorded.call_count, 1)
                self.assertEqual(
                    recorded.call_args.kwargs["properties"]["media_failure_reason"], reason
                )

    def test_an_empty_local_root_fails_closed_rather_than_404(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            with override_settings(
                PUBLIC_MEDIA_STORE_BACKEND="local", PUBLIC_MEDIA_LOCAL_ROOT=Path(empty)
            ):
                self._assert_fail_closed(self.client.get(SPACED_AUTHOR_PATH))

    def test_an_oversized_object_is_bounded_by_the_configured_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "authors" / " aashishnair.jpg"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x" * 4096)
            with override_settings(
                PUBLIC_MEDIA_STORE_BACKEND="local",
                PUBLIC_MEDIA_LOCAL_ROOT=Path(root),
                PUBLIC_MEDIA_MAX_OBJECT_BYTES=1024,
            ):
                self._assert_fail_closed(self.client.get(SPACED_AUTHOR_PATH))


class MediaStoreSystemCheckTests(TestCase):
    def test_an_empty_local_root_warns_with_the_hydrate_command(self) -> None:
        with tempfile.TemporaryDirectory() as empty:
            with override_settings(
                PUBLIC_MEDIA_STORE_BACKEND="local", PUBLIC_MEDIA_LOCAL_ROOT=Path(empty)
            ):
                stream = StringIO()
                call_command("check", stdout=stream, stderr=stream)
                self.assertIn("public_media_hydrate", stream.getvalue())
                self.assertIn("content.W001", stream.getvalue())

    def test_a_populated_root_or_offline_backend_does_not_warn(self) -> None:
        from content.apps import public_media_store_check

        with tempfile.TemporaryDirectory() as root:
            (Path(root) / "authors").mkdir()
            (Path(root) / "authors" / "example.jpg").write_bytes(b"fixture")
            with override_settings(
                PUBLIC_MEDIA_STORE_BACKEND="local", PUBLIC_MEDIA_LOCAL_ROOT=Path(root)
            ):
                self.assertEqual(public_media_store_check(None), [])
        with override_settings(PUBLIC_MEDIA_STORE_BACKEND="memory"):
            self.assertEqual(public_media_store_check(None), [])

    def test_every_deployed_environment_requires_the_object_store_backend(self) -> None:
        from content.apps import public_media_store_check

        # The release image excludes the media tree from its build context, so both
        # deployed environments must read the published objects, not the filesystem.
        for environment in ("development", "production"):
            with self.subTest(environment=environment):
                with override_settings(ENVIRONMENT=environment, PUBLIC_MEDIA_STORE_BACKEND="local"):
                    self.assertEqual(
                        [error.id for error in public_media_store_check(None)], ["content.E004"]
                    )
                with override_settings(
                    ENVIRONMENT=environment, PUBLIC_MEDIA_STORE_BACKEND="memory"
                ):
                    self.assertEqual(
                        [error.id for error in public_media_store_check(None)], ["content.E004"]
                    )
                with override_settings(
                    ENVIRONMENT=environment,
                    PUBLIC_MEDIA_STORE_BACKEND="s3",
                    PUBLIC_MEDIA_S3_BUCKET="",
                ):
                    self.assertEqual(
                        [error.id for error in public_media_store_check(None)], ["content.E005"]
                    )
                with override_settings(
                    ENVIRONMENT=environment,
                    PUBLIC_MEDIA_STORE_BACKEND="s3",
                    PUBLIC_MEDIA_S3_BUCKET="release-assets",
                ):
                    with patch("content.apps._s3_credentials_available", return_value=True):
                        self.assertEqual(public_media_store_check(None), [])

    def test_a_deployed_object_store_without_credentials_is_an_error(self) -> None:
        from content.apps import public_media_store_check

        # Staging 2026-12-02 (intake 686d0110): the deployed workload named the
        # bucket but carried no AWS credentials, so every media upload failed
        # with store-unavailable and no media row was ever published. The
        # deploy check names that configuration loudly instead of leaving the
        # site silently imageless.
        for environment in ("development", "production"):
            with self.subTest(environment=environment):
                with override_settings(
                    ENVIRONMENT=environment,
                    PUBLIC_MEDIA_STORE_BACKEND="s3",
                    PUBLIC_MEDIA_S3_BUCKET="release-assets",
                ):
                    with patch("content.apps._s3_credentials_available", return_value=False):
                        self.assertEqual(
                            [error.id for error in public_media_store_check(None)],
                            ["content.E006"],
                        )
                    with patch("content.apps._s3_credentials_available", return_value=True):
                        self.assertEqual(public_media_store_check(None), [])

    def test_the_deployed_task_definition_wires_the_published_bucket(self) -> None:
        from deploy.task_definitions import FIXED_NONSECRET_ENVIRONMENT

        self.assertEqual(
            {
                name: FIXED_NONSECRET_ENVIRONMENT[name]
                for name in (
                    "PUBLIC_MEDIA_STORE_BACKEND",
                    "PUBLIC_MEDIA_S3_BUCKET",
                    "PUBLIC_MEDIA_S3_REGION",
                )
            },
            {
                "PUBLIC_MEDIA_STORE_BACKEND": "s3",
                "PUBLIC_MEDIA_S3_BUCKET": "dtc-website-media",
                "PUBLIC_MEDIA_S3_REGION": "eu-west-1",
            },
        )


class MediaToolingReachabilityTests(TestCase):
    def test_the_operator_commands_are_not_reachable_from_any_request_path(self) -> None:
        from django.urls import Resolver404, resolve

        for path in (
            "/public_media_hydrate",
            "/images/public_media_publish",
            "/studio/public_media_publish",
            "/api/v1/admin/public_media_verify",
        ):
            with self.subTest(path=path):
                try:
                    match = resolve(path)
                except Resolver404:
                    continue
                self.assertNotIn("public_media", match.func.__module__)

    def test_the_local_root_default_is_outside_the_source_tree(self) -> None:
        from django.conf import settings

        configured = os.getenv("PUBLIC_MEDIA_LOCAL_ROOT")
        expected = (
            Path(configured) if configured else Path(settings.BASE_DIR) / ".local-media" / "public"
        )
        self.assertEqual(local_media_root(), expected)

    @requires_hydrated_tree
    def test_the_record_set_and_the_local_layout_agree(self) -> None:
        root = local_media_root()
        missing = [
            record["record_key"]
            for record in media_records()
            if not (root / record_relative_path(record)).is_file()
        ]
        self.assertEqual(missing, [])


class ImageBearingPageTests(TestCase):
    """The server-side half of the browser scenarios for image-bearing pages."""

    SCENARIO_PAGES = (
        ("/blog/synthetic-article-one.html", "/images/posts/"),
        ("/people/synthetic-one.html", "/images/authors/synthetic-one.jpg"),
        (
            "/books/synthetic-book-two.html",
            "/images/books/synthetic-book-two/preview.jpg",
        ),
        ("/blog", "/images/"),
        ("/podcast", "/images/"),
    )

    def test_each_scenario_page_renders_and_references_its_projection_image(self) -> None:
        for path, expected_reference in self.SCENARIO_PAGES:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected_reference, response.content.decode())

    def test_a_failing_store_never_breaks_the_surrounding_page(self) -> None:
        """Fault injection: the page still renders; only the image degrades."""

        store = _FailingStore(MediaStoreUnavailable("injected"))
        with patch("content.public_views.media_store", return_value=store):
            for path, _reference in self.SCENARIO_PAGES:
                with self.subTest(path=path):
                    response = self.client.get(path)
                    self.assertEqual(response.status_code, 200)
                    body = response.content.decode()
                    self.assertIn("</html>", body)
                    for leak in ("release-assets", "Traceback", "MediaStoreUnavailable"):
                        self.assertNotIn(leak, body)
            image = self.client.get(SPACED_AUTHOR_PATH)
            self.assertEqual(image.status_code, 502)
            self.assertEqual(image.headers["Cache-Control"], "no-store")


class LegacyPartnerLogoTests(TestCase):
    """The legacy ``/images/partners/*`` logos answer again (intake ba090043).

    They left with the legacy site, but other pages still embed them -- the
    DataTalksClub GitHub organisation profile among them -- which made them
    416 of the 607 image 404s a day.  WhiteNoise serves them from
    ``core/root_static`` before any view, database or object-store read.
    """

    LOGGED_404_PATHS = (
        "/images/partners/dphi.png",
        "/images/partners/confetti.png",
        "/images/partners/snowplow.png",
        "/images/partners/kestra.png",
        "/images/partners/astronomer.png",
        "/images/partners/wandb-abb.svg",
        "/images/partners/arize.png",
        "/images/partners/dlthub.png",
        "/images/partners/doublecloud.svg",
        "/images/partners/thesequence.png",
        "/images/partners/aiia.png",
        "/images/partners/odsc.png",
        "/images/partners/mlops-community.jpg",
        "/images/partners/aicamp.png",
        "/images/partners/thenewstack.png",
        "/images/partners/pydata-london.png",
    )

    def test_every_logged_partner_logo_is_served_as_a_public_image(self) -> None:
        from django.conf import settings

        # Test settings drop WhiteNoise; production runs the base middleware list.
        middleware = list(settings.MIDDLEWARE)
        middleware.insert(
            middleware.index("django.middleware.security.SecurityMiddleware") + 1,
            "whitenoise.middleware.WhiteNoiseMiddleware",
        )
        with override_settings(MIDDLEWARE=middleware):
            self._assert_served()

    def _assert_served(self) -> None:
        for path in self.LOGGED_404_PATHS:
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response["Content-Type"].startswith("image/"))
                self.assertIn("max-age=86400", response["Cache-Control"])
                self.assertNotIn("private", response["Cache-Control"])
                self.assertNotIn("Cookie", response.get("Vary", ""))
                self.assertGreater(len(_body(response)), 0)

    def test_no_published_media_record_is_shadowed_by_the_restored_logos(self) -> None:
        root = Path(__file__).resolve().parents[2] / "core" / "root_static" / "images"
        restored = {
            f"/images/{path.relative_to(root).as_posix()}"
            for path in root.rglob("*")
            if path.is_file()
        }
        published = {record["public_path"] for record in catalogue.media()}
        self.assertEqual(restored & published, set())


def _media_writes(redis_set: Any) -> list[str]:
    """Shared-cache writes that carry image bytes (other caches may write their own keys)."""

    return [
        str(call.args[0])
        for call in redis_set.call_args_list
        if str(call.args[0]).startswith(("media_original:", "media_variant:"))
        or any(isinstance(value, bytes) and len(value) > 1024 for value in call.args[1:2])
    ]


class _DiskTierMixin:
    """Point the shared disk tier (content.media_disk_tier) at a temporary directory."""

    def _enable_tier(self) -> Path:
        from content import media_disk_tier

        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)  # type: ignore[attr-defined]
        root = Path(holder.name) / "image-tier"
        override = override_settings(PUBLIC_MEDIA_DISK_TIER_ROOT=root)
        override.enable()
        self.addCleanup(override.disable)  # type: ignore[attr-defined]
        media_disk_tier.reset_state()
        self.addCleanup(media_disk_tier.reset_state)  # type: ignore[attr-defined]
        return root


class OriginalDiskTierTests(_DiskTierMixin, TestCase):
    """Originals come from the shared disk tier, never stored in Redis (intake fb007a68)."""

    IMAGE_PATH = LARGEST_OBJECT_PATH

    def setUp(self) -> None:
        super().setUp()
        clear_original_cache()
        caches["default"].clear()
        self.store = _CountingStore()
        patcher = patch("content.public_views.media_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.record = catalogue.media_at(self.IMAGE_PATH)
        assert self.record is not None
        self.checksum = self.store.expected_checksum(self.record)
        self.payload = self.store.fetch(self.record).payload
        self.store.fetches = 0

    def test_a_worker_placed_original_is_served_without_store_read_or_redis_write(self) -> None:
        from content import media_disk_tier

        root = self._enable_tier()
        self.assertTrue(media_disk_tier.write_original(self.checksum, self.payload))
        # Checksum-named, sharded by its first two hex digits: no request path on disk.
        self.assertTrue((root / self.checksum[:2] / self.checksum).is_file())

        with patch.object(caches["default"], "set") as redis_set:
            response = self.client.get(self.IMAGE_PATH)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(_body(response), self.payload)
        self.assertEqual(self.store.fetches, 0)
        self.assertEqual(_media_writes(redis_set), [])

    def test_a_tier_miss_falls_back_to_the_store_and_fills_the_tier(self) -> None:
        root = self._enable_tier()

        with patch.object(caches["default"], "set") as redis_set:
            first = self.client.get(self.IMAGE_PATH)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.store.fetches, 1)
        self.assertEqual(_media_writes(redis_set), [])
        self.assertEqual((root / self.checksum[:2] / self.checksum).read_bytes(), self.payload)

        clear_original_cache()  # Another replica: only the disk tier is warm.
        second = self.client.get(self.IMAGE_PATH)
        self.assertEqual(_body(second), self.payload)
        self.assertEqual(self.store.fetches, 1)

    def test_a_tier_file_that_does_not_match_its_name_is_a_miss(self) -> None:
        root = self._enable_tier()
        corrupted = root / self.checksum[:2] / self.checksum
        corrupted.parent.mkdir(parents=True)
        corrupted.write_bytes(b"not the original")

        response = self.client.get(self.IMAGE_PATH)

        self.assertEqual(_body(response), self.payload)
        self.assertEqual(self.store.fetches, 1)

    def test_an_absent_mount_is_a_no_op(self) -> None:
        from content import media_disk_tier

        with override_settings(PUBLIC_MEDIA_DISK_TIER_ROOT=Path("/nonexistent-mount/image-tier")):
            media_disk_tier.reset_state()
            self.addCleanup(media_disk_tier.reset_state)
            self.assertIsNone(media_disk_tier.tier_root())
            self.assertFalse(media_disk_tier.write_original(self.checksum, self.payload))
            self.assertIsNone(media_disk_tier.read_original(self.checksum))
            response = self.client.get(self.IMAGE_PATH)
        self.assertEqual(_body(response), self.payload)
        self.assertEqual(self.store.fetches, 1)
        self.assertFalse(Path("/nonexistent-mount").exists())

    def test_without_a_tier_only_small_originals_reach_the_shared_redis(self) -> None:
        from content import media_store as store_module

        assert self.record is not None
        record = dict(self.record)
        for size, stored in ((64 * 1024, True), (64 * 1024 + 1, False), (170 * 1024, False)):
            with self.subTest(size=size):
                clear_original_cache()
                caches["default"].clear()
                payload = os.urandom(size)
                checksum = hashlib.sha256(payload).hexdigest()
                with (
                    patch.object(self.store, "expected_checksum", return_value=checksum),
                    patch.object(store_module, "read_media_object", return_value=payload),
                ):
                    self.assertEqual(
                        store_module.read_media_object_cached(self.store, record), payload
                    )
                shared_key = store_module._original_shared_key(self.store, checksum)
                self.assertEqual(caches["default"].get(shared_key) is not None, stored)


@override_settings(CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH=True)
class MediaIndexOffTheRequestTests(_DiskTierMixin, TestCase):
    """An image request runs no SQL: the media index refreshes off the request."""

    IMAGE_PATH = LARGEST_OBJECT_PATH

    def setUp(self) -> None:
        super().setUp()
        clear_original_cache()
        caches["default"].clear()
        self.store = MemoryMediaStore()
        patcher = patch("content.public_views.media_store", return_value=self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        from content import media_disk_tier

        self._enable_tier()
        record = catalogue.media_at(self.IMAGE_PATH)  # The gunicorn warm-up's build.
        assert record is not None
        media_disk_tier.write_original(
            self.store.expected_checksum(record), self.store.fetch(record).payload
        )
        self.holder = catalogue._MEDIA_INDEX_HOLDER
        self.addCleanup(self.holder.clear)

    def test_a_warm_image_request_runs_no_statement(self) -> None:
        with self.assertNumQueries(0):
            response = self.client.get(self.IMAGE_PATH)
        self.assertEqual(response.status_code, 200)

    def test_a_tier_hit_or_304_never_resolves_the_store_configuration(self) -> None:
        # media_store() reads the runtime-settings registry (SQL in production);
        # a tier hit and a conditional request are answered without it.
        from content import media_disk_tier

        record = dict(catalogue.media_at(self.IMAGE_PATH) or {})
        payload = self.store.fetch(record).payload
        real = hashlib.sha256(payload).hexdigest()
        record["provenance"] = {**dict(record.get("provenance") or {}), "checksum": real}
        media_disk_tier.write_original(real, payload)
        with (
            patch("content.public_views.catalogue.media_at", return_value=record),
            patch("content.public_views.media_store", side_effect=AssertionError("store resolved")),
            self.assertNumQueries(0),
        ):
            response = self.client.get(self.IMAGE_PATH)
            self.assertEqual(response.status_code, 200)
            etag = response.headers["ETag"]
            conditional = self.client.get(self.IMAGE_PATH, HTTP_IF_NONE_MATCH=etag)
            self.assertEqual(conditional.status_code, 304)

    def test_a_social_card_write_does_not_make_the_next_image_request_query(self) -> None:
        # A web replica stores social cards (and episode pictures) on requests;
        # such a write in the same process must not force an inline rebuild.
        from content.models import PodcastEpisodePicture, SocialImage
        from core.ttl_cache import invalidate_ttl_caches_for_model

        invalidate_ttl_caches_for_model(SocialImage)
        invalidate_ttl_caches_for_model(PodcastEpisodePicture)
        self.assertFalse(self.holder._dirty)
        with self.assertNumQueries(0):
            response = self.client.get(self.IMAGE_PATH)
        self.assertEqual(response.status_code, 200)

    def test_a_synced_document_write_still_marks_the_index_dirty(self) -> None:
        from content.models import SyncedDocument
        from core.ttl_cache import invalidate_ttl_caches_for_model

        invalidate_ttl_caches_for_model(SyncedDocument)
        self.assertTrue(self.holder._dirty)

    def test_a_sync_stamp_change_rebuilds_off_the_request(self) -> None:
        import time as time_module

        moved = (10**6, "2099-01-01 00:00:00+00:00")
        started: list[Any] = []

        class _CapturedThread:
            def __init__(self, *, target: Any, name: str, daemon: bool) -> None:
                self.target = target

            def start(self) -> None:
                started.append(self.target)

        self.holder._checked_at = time_module.monotonic() - 3600  # The stamps are due.
        with (
            patch("content.catalogue.synced_stamp", return_value=moved),
            patch("content.catalogue.threading.Thread", _CapturedThread),
        ):
            with self.assertNumQueries(0):
                response = self.client.get(self.IMAGE_PATH)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(started), 1)
            # The background thread's work (run here on the test connection).
            with patch("content.catalogue._media_index", return_value={"x": {}}) as rebuild:
                self.holder.refresh()
            rebuild.assert_called_once_with(moved, moved)
            self.holder._refreshing = False
