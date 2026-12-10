"""The interface has no monospace: the code font belongs to code alone.

Owner decision 2026-12-06: labels, status pills, dates, times, counts and
countdowns are set in the body face (`--font-sans`).  The one monospace stack
left is `--font-code`, defined once in `core/static/core/css/design-system.css`
and allowed only on selectors that style real code: `<pre>`/`<code>` inside a
rendered body, and the Studio's JSON/token block literal.  The retired
`--font-mono` token must not come back under its old name either.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = ROOT / "core/static/core/css/design-system.css"
SKIP_PARTS = {
    ".git",
    ".tmp",
    ".venv",
    "node_modules",
    "vendor",
    "tests",
    "fixtures",
    "staticfiles",
    ".claude",
}
# Selectors that style code, and so may use the code font.
CODE_SELECTORS = {
    ".prose code",
    ".prose pre",
    ".admin-code",
    # The FAQ export stylesheet's inline code span.
    ".inline-code",
}
CODE_FONT = re.compile(r"var\(--font-code\)|\bmonospace\b|ui-monospace")
COMMENT = re.compile(r"/\*.*?\*/", re.S)


def styled_files():
    for pattern in ("**/*.html", "**/*.css"):
        for path in ROOT.glob(pattern):
            relative = path.relative_to(ROOT)
            if SKIP_PARTS.intersection(relative.parts):
                continue
            yield path
    yield ROOT / "scripts/banners/render.py"


def selector_before(text: str, position: int) -> str:
    """The selector of the rule whose block holds `position`."""
    brace = text.rfind("{", 0, position)
    start = max(text.rfind("}", 0, brace), text.rfind(">", 0, brace), text.rfind(";", 0, brace))
    return " ".join(text[start + 1 : brace].split())


def code_font_uses(text: str):
    """(selector, declaration) for every font declaration that sets the code font."""
    text = COMMENT.sub(lambda m: " " * len(m.group(0)), text)
    for match in re.finditer(r"(?<![\w-])(font-family|font)\s*:\s*([^;}{]+)", text):
        if CODE_FONT.search(match.group(2)):
            yield selector_before(text, match.start()), match.group(0).strip()


class NoMonospaceUiTests(SimpleTestCase):
    def test_the_code_font_token_is_defined_once_in_the_design_system(self) -> None:
        source = DESIGN_SYSTEM.read_text()
        self.assertEqual(len(re.findall(r"--font-code\s*:", source)), 1)
        self.assertRegex(source, r"--font-code:[^;]*monospace;")

    def test_the_retired_mono_token_is_gone(self) -> None:
        offenders = [
            str(p.relative_to(ROOT)) for p in styled_files() if "--font-mono" in p.read_text()
        ]
        self.assertEqual(offenders, [])

    def test_only_code_selectors_use_the_code_font(self) -> None:
        offenders = []
        for path in styled_files():
            for selector, declaration in code_font_uses(path.read_text()):
                selectors = [part.strip() for part in selector.split(",") if part.strip()]
                if not selectors or not all(part in CODE_SELECTORS for part in selectors):
                    offenders.append(f"{path.relative_to(ROOT)}: {selector} {{ {declaration} }}")
        self.assertEqual(offenders, [])

    def test_no_inline_style_sets_a_monospace_face(self) -> None:
        inline = re.compile(r"style=\"[^\"]*(monospace|--font-code)", re.I)
        offenders = [
            str(p.relative_to(ROOT)) for p in styled_files() if inline.search(p.read_text())
        ]
        self.assertEqual(offenders, [])

    def test_the_guard_sees_a_ui_rule_that_borrows_the_code_font(self) -> None:
        sample = "<style>.mono-label { color: red; font-family: var(--font-code); }</style>"
        self.assertEqual(
            list(code_font_uses(sample)),
            [(".mono-label", "font-family: var(--font-code)")],
        )

    def test_projects_gallery_and_course_landing_have_no_monospace_or_code_tags(self) -> None:
        for rel in (
            "courses/templates/projects/site_gallery.html",
            "courses/templates/courses/_family_public_body.html",
        ):
            source = (ROOT / rel).read_text()
            self.assertNotIn("<code", source, rel)
            self.assertNotIn("tabular-nums", source, rel)
            self.assertNotRegex(source, CODE_FONT, rel)
