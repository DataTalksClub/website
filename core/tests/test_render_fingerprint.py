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
            settings_module = render_fingerprint.is_settings_module(path)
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


class RenderInputPinTests(SimpleTestCase):
    """What is and is not a render input (intake 78b03d11).

    10 of 17 releases on 9 Dec 2026 evening re-keyed every stored page; 3 of
    the last 8 changed nothing a cached public page uses (account and
    onboarding templates, settings that do not shape markup).
    """

    INPUTS = (
        "templates/public/event_detail.html",
        "templates/base.html",
        "core/templatetags/site_shell.py",
        "course_platform_templates/base.html",
        "accounts/templates/account/_sign_in_body.html",
        "accounts/templates/account/downloads/index.html",
        "core/static/core/css/design-system.css",
        "uv.lock",
        "Dockerfile",
        "website/settings/base.py",
        "website/settings/production.py",
        "website/settings/collectstatic.py",
    )
    NOT_INPUTS = (
        "accounts/templates/account/signup.html",
        "accounts/templates/account/password_reset.html",
        "accounts/templates/accounts/login.html",
        "course_platform_templates/accounts/account_settings.html",
        "onboarding/templates/onboarding/start.html",
        "templates/community_base/mail/email.html",
        "templates/email/base.html",
        "email_templates/welcome.md",
        "website/settings/test.py",
        "website/settings/worker.py",
        "website/settings/development.py",
        "courses/views/course.py",
        "core/tests/templates/fixture.html",
    )

    def test_pinned_inputs_and_non_inputs(self) -> None:
        for path in self.INPUTS:
            with self.subTest(input=path):
                self.assertTrue(render_fingerprint.is_render_input(path))
        for path in self.NOT_INPUTS:
            with self.subTest(not_input=path):
                self.assertFalse(render_fingerprint.is_render_input(path))

    def _compute(self, files: dict[str, str]) -> str:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative, text in files.items():
                target = root / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
            return render_fingerprint.compute(root)

    BASE = {
        "templates/public/base.html": "<main></main>",
        "accounts/templates/account/signup.html": "<form></form>",
        "onboarding/templates/onboarding/start.html": "<form></form>",
        "templates/community_base/mail/email.html": "<p></p>",
        "website/settings/base.py": (
            'DATABASES = {"default": {}}\nCACHE_TTL = 60\n'
            'TEMPLATES = [{"OPTIONS": {"context_processors": []}}]\n'
        ),
        "website/settings/worker.py": "JOBS = 1\n",
        "website/settings/test.py": "DEBUG = True\n",
        "staticfiles/staticfiles.json": '{"paths": {"a.css": "a.1.css"}}',
    }

    def _changed(self, path: str, text: str) -> str:
        return self._compute({**self.BASE, path: text})

    def test_private_template_and_non_rendering_setting_changes_keep_the_fingerprint(
        self,
    ) -> None:
        first = self._compute(self.BASE)
        settings_tuned = self.BASE["website/settings/base.py"].replace(
            "CACHE_TTL = 60", "CACHE_TTL = 90"
        )
        for path, text in (
            ("accounts/templates/account/signup.html", "<form>changed</form>"),
            ("onboarding/templates/onboarding/start.html", "<form>changed</form>"),
            ("templates/community_base/mail/email.html", "<p>changed</p>"),
            ("website/settings/base.py", settings_tuned),
            ("website/settings/worker.py", "JOBS = 2\n"),
            ("website/settings/test.py", "DEBUG = False\n"),
        ):
            with self.subTest(path=path):
                self.assertEqual(self._changed(path, text), first)

    def test_public_template_manifest_and_rendering_setting_changes_move_it(self) -> None:
        first = self._compute(self.BASE)
        rendering = self.BASE["website/settings/base.py"].replace(
            '"context_processors": []', '"context_processors": ["x"]'
        )
        for path, text in (
            ("templates/public/base.html", "<main>changed</main>"),
            ("staticfiles/staticfiles.json", '{"paths": {"a.css": "a.2.css"}}'),
            ("website/settings/base.py", rendering),
        ):
            with self.subTest(path=path):
                self.assertNotEqual(self._changed(path, text), first)

    #: The private rules this intake added; a public template drawing one of
    #: them would keep a stale page after a release changes it.
    ACCOUNT_AND_MAIL_PREFIXES = (
        "accounts/templates/",
        "course_platform_templates/accounts/",
        "onboarding/templates/",
        "templates/community_base/mail/",
    )

    def test_no_public_template_includes_an_account_or_mail_private_one(self) -> None:
        import re

        tracked = subprocess.run(
            ["git", "ls-files", "*.html"], cwd=ROOT, capture_output=True, text=True, check=True
        ).stdout.splitlines()
        by_name: dict[str, list[str]] = {}
        for path in tracked:
            parts = path.split("/")
            for index, part in enumerate(parts):
                if part == "templates" or (index == 0 and part.endswith("_templates")):
                    by_name.setdefault("/".join(parts[index + 1 :]), []).append(path)
                    break
        reference = re.compile(r"\{%-?\s*(?:include|extends|import|from)\s+[\"']([^\"']+)[\"']")
        for path in tracked:
            if render_fingerprint.is_private_template(path) or path not in {
                p for paths in by_name.values() for p in paths
            }:
                continue
            text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
            for name in reference.findall(text):
                for target in by_name.get(name, []):
                    if not target.startswith(self.ACCOUNT_AND_MAIL_PREFIXES):
                        continue  # studio and admin surfaces include each other
                    with self.subTest(template=path, includes=target):
                        self.assertFalse(render_fingerprint.is_private_template(target))
