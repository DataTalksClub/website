"""The render fingerprint keys content-only pages across deploys (intake a76a3764)."""

from __future__ import annotations

import subprocess
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from core import render_fingerprint
from deploy.edge_refresh import release_file_changes_html

ROOT = Path(__file__).resolve().parents[2]


class RenderFingerprintTests(SimpleTestCase):
    def test_inputs_are_exactly_what_the_edge_refresh_treats_as_html(self) -> None:
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.splitlines()
        self.assertTrue(tracked)
        for path in tracked:
            edge = release_file_changes_html(path)
            origin = render_fingerprint.is_render_input(path)
            settings_module = (
                path.startswith("website/settings/")
                and path.endswith(".py")
                and not render_fingerprint._is_test_path(Path(path).parts)
            )
            with self.subTest(path=path):
                # Settings modules count whole here; the edge reads their diff.
                self.assertEqual(origin, edge or settings_module)

    def _tree(self, root: Path, files: dict[str, str]) -> None:
        for relative, text in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def test_digest_moves_with_markup_and_assets_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._tree(
                root,
                {
                    "templates/base.html": "<main></main>",
                    "content/views.py": "x = 1",
                    "website/settings/base.py": "DEBUG = False",
                    "core/static/site.css": "a{}",
                },
            )
            first = render_fingerprint.compute(root)
            self.assertEqual(first, render_fingerprint.compute(root))
            (root / "content/views.py").write_text("x = 2")
            self.assertEqual(first, render_fingerprint.compute(root))
            (root / "templates/base.html").write_text("<main>changed</main>")
            second = render_fingerprint.compute(root)
            self.assertNotEqual(first, second)
            (root / "core/static/site.css").write_text("b{}")
            self.assertNotEqual(second, render_fingerprint.compute(root))

    def test_a_collected_manifest_stands_in_for_static_sources(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._tree(
                root,
                {
                    "templates/base.html": "<main></main>",
                    "core/static/site.css": "a{}",
                    "staticfiles/staticfiles.json": '{"paths": {"site.css": "site.1.css"}}',
                },
            )
            first = render_fingerprint.compute(root)
            # A source edit that collectstatic has not seen yet changes nothing;
            # the manifest it produces does.
            (root / "core/static/site.css").write_text("b{}")
            self.assertEqual(first, render_fingerprint.compute(root))
            (root / "staticfiles/staticfiles.json").write_text(
                '{"paths": {"site.css": "site.2.css"}}'
            )
            self.assertNotEqual(first, render_fingerprint.compute(root))
