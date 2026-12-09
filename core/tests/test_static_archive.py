"""Earlier releases' hashed static files survive the next image (intake 9da950e8)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from core import static_archive
from core.static_archive import LEDGER_NAME, RETAIN_SECONDS, collect, merge

NOW = 1_800_000_000.0
OLD_CSS = "core/css/design-system.b0d4b0acb577.css"
NEW_CSS = "core/css/design-system.1c1a1d685cf0.css"
OLD_JS = "core/accessibility.c9fe4914896f.js"


def _release(root: Path, paths: dict[str, str], ledger: dict[str, float] | None = None) -> Path:
    root.mkdir(parents=True)
    (root / "staticfiles.json").write_text(json.dumps({"paths": paths, "version": "1.1"}))
    for hashed in paths.values():
        if ".." in hashed:
            continue
        target = root / hashed
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(hashed)
        (root / (hashed + ".gz")).write_text("gz")
    for original in paths:
        (root / original).write_text("unhashed")
    if ledger is not None:
        (root / LEDGER_NAME).write_text(json.dumps(ledger))
    return root


class StaticArchiveTests(SimpleTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def test_previous_release_files_are_carried_with_compressed_variants(self) -> None:
        previous = _release(self.tmp / "previous", {"core/css/design-system.css": OLD_CSS})

        ledger = collect([previous], self.tmp / "carried", NOW)

        carried = self.tmp / "carried"
        self.assertEqual(ledger, {OLD_CSS: NOW})
        self.assertTrue((carried / OLD_CSS).is_file())
        self.assertTrue((carried / (OLD_CSS + ".gz")).is_file())
        # Unhashed names could shadow the current source during collectstatic.
        self.assertFalse((carried / "core/css/design-system.css").exists())
        self.assertFalse((carried / "staticfiles.json").exists())

    def test_files_from_older_releases_stay_until_the_retention_window_ends(self) -> None:
        previous = _release(
            self.tmp / "previous",
            {"core/css/design-system.css": NEW_CSS},
            ledger={OLD_CSS: NOW - 3600, OLD_JS: NOW - RETAIN_SECONDS - 1},
        )
        for name in (OLD_CSS, OLD_JS):
            (previous / name).parent.mkdir(parents=True, exist_ok=True)
            (previous / name).write_text(name)

        ledger = collect([previous], self.tmp / "carried", NOW)

        self.assertEqual(ledger, {NEW_CSS: NOW, OLD_CSS: NOW - 3600})
        self.assertFalse((self.tmp / "carried" / OLD_JS).exists())

    def test_merge_stamps_the_current_manifest_and_drops_missing_files(self) -> None:
        root = _release(
            self.tmp / "static",
            {"core/css/design-system.css": NEW_CSS},
            ledger={OLD_CSS: NOW - 60, OLD_JS: NOW - 60},
        )
        (root / OLD_CSS).write_text("old")  # carried; OLD_JS was never carried

        ledger = merge(root, NOW)

        self.assertEqual(ledger, {NEW_CSS: NOW, OLD_CSS: NOW - 60})
        self.assertEqual(json.loads((root / LEDGER_NAME).read_text()), ledger)

    def test_three_consecutive_releases_keep_the_first_release_files(self) -> None:
        first = _release(self.tmp / "first", {"core/css/design-system.css": OLD_CSS})
        second_carried = self.tmp / "second-carried"
        collect([first], second_carried, NOW)
        second = _release(self.tmp / "second", {"core/css/design-system.css": NEW_CSS})
        for path in second_carried.rglob("*"):
            if path.is_file():
                target = second / path.relative_to(second_carried)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(path.read_bytes())
        merge(second, NOW + 600)

        collect([second], self.tmp / "third-carried", NOW + 1200)

        self.assertTrue((self.tmp / "third-carried" / OLD_CSS).is_file())
        self.assertTrue((self.tmp / "third-carried" / NEW_CSS).is_file())

    def test_unsafe_names_and_missing_sources_are_ignored(self) -> None:
        previous = _release(
            self.tmp / "previous",
            {"x.css": "../escape.0123456789ab.css", "core/a.css": "core/a.0123456789ab.css"},
        )

        ledger = collect([previous, self.tmp / "absent"], self.tmp / "carried", NOW)

        self.assertEqual(set(ledger), {"core/a.0123456789ab.css"})
        self.assertFalse((self.tmp / "escape.0123456789ab.css").exists())

    def test_command_line_collect_with_no_sources_writes_an_empty_ledger(self) -> None:
        dest = self.tmp / "carried"

        self.assertEqual(static_archive.main(["collect", "--dest", str(dest)]), 0)

        self.assertEqual(json.loads((dest / LEDGER_NAME).read_text()), {})


class CurrentReleaseAssetSubstituteTests(SimpleTestCase):
    """A hashed name this replica lacks is answered with its own copy, never cached."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "core/css").mkdir(parents=True)
        (self.root / NEW_CSS).write_text("body{color:red}")

    def _get(self, path: str):  # type: ignore[no-untyped-def]
        from unittest import mock

        from django.contrib.staticfiles.storage import staticfiles_storage
        from django.test import override_settings

        with (
            override_settings(STATIC_ROOT=str(self.root)),
            mock.patch.object(
                staticfiles_storage,
                "hashed_files",
                {"core/css/design-system.css": NEW_CSS},
                create=True,
            ),
        ):
            return self.client.get(path)

    def test_unknown_hash_of_a_known_asset_gets_the_current_file_uncached(self) -> None:
        response = self._get(f"/static/{OLD_CSS}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"body{color:red}")
        self.assertTrue(response["Content-Type"].startswith("text/css"))
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response["X-Static-Substitute"], "current-release")

    def test_unknown_asset_and_unhashed_names_stay_404(self) -> None:
        for path in (
            "/static/core/css/missing.0123456789ab.css",
            "/static/core/css/design-system.css",
            "/static/../../etc/passwd.0123456789ab.css",
        ):
            with self.subTest(path=path):
                self.assertEqual(self._get(path).status_code, 404)
