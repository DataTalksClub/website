"""How the design system reaches a page: hashed static sheets, minified, linked.

See _docs/design/design-system.md#how-a-page-carries-its-stylesheet.
"""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from django.core.files.base import ContentFile
from django.template import Context, Template, TemplateSyntaxError
from django.test import SimpleTestCase, override_settings

from core.staticfiles import MinifiedCssManifestStaticFilesStorage, minify_css
from core.templatetags.design_system import CORE_STYLESHEET, FEATURE_STYLESHEETS

ROOT = Path(__file__).resolve().parents[2]
CSS_DIR = ROOT / "core/static/core/css"
TEMPLATE_ROOTS = (
    "templates",
    "accounts/templates",
    "course_platform_templates",
    "courses/templates",
)

#: A partial that draws a feature, and the feature sheet every page including it loads.
FEATURE_PARTIALS = {
    "public/_event_art.html": "event-art",
    "public/_podcast_player.html": "podcast-player",
    "core/_wiki_graph_explorer.html": "graph-explorer",
    "public/_wiki_search_form.html": "wiki-finder",
}


class MinifyCssTests(SimpleTestCase):
    def test_strips_comments_and_collapses_whitespace(self) -> None:
        source = (
            "/* why */\n.a  {\n  color: red;   /* inline */\n  margin: 0;\n}\n\n"
            ".b, .c {\n  top: 0;\n}\n"
        )
        self.assertEqual(minify_css(source), ".a{color: red;margin: 0}.b,.c{top: 0}")

    def test_keeps_the_spaces_selectors_and_calc_depend_on(self) -> None:
        source = ".a :hover { width: calc(100% - 2 * var(--x)); } .b > .c + .d ~ .e { top: 0 }"
        minified = minify_css(source)

        self.assertIn(".a :hover", minified)
        self.assertIn("calc(100% - 2 * var(--x))", minified)
        self.assertIn(".b > .c + .d ~ .e", minified)

    def test_copies_strings_verbatim(self) -> None:
        source = (
            '.a::before { content: "/* not a comment */  ;  {" } '
            '.b { font-family: "Quicksand  Fallback" }'
        )
        minified = minify_css(source)

        self.assertIn('"/* not a comment */  ;  {"', minified)
        self.assertIn('"Quicksand  Fallback"', minified)

    def test_the_shipped_sheets_minify_to_the_same_rules(self) -> None:
        for sheet in CSS_DIR.glob("*.css"):
            source = sheet.read_text(encoding="utf-8")
            minified = minify_css(source)
            stripped = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
            # Same rule count and no comment left behind.
            self.assertEqual(minified.count("{"), stripped.count("{"), sheet.name)
            self.assertNotIn("/*", minified, sheet.name)


class MinifyingStorageTests(SimpleTestCase):
    def test_minifies_only_the_design_system_sheets(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            storage = MinifiedCssManifestStaticFilesStorage(location=root, base_url="/static/")
            storage._save("core/css/x.css", ContentFile(b"/* doc */\n.a {\n  top: 0;\n}\n"))
            storage._save("other/y.css", ContentFile(b"/* doc */\n.a {\n  top: 0;\n}\n"))

            self.assertEqual((Path(root) / "core/css/x.css").read_text(), ".a{top: 0}")
            self.assertIn("/* doc */", (Path(root) / "other/y.css").read_text())


class DesignSystemTagTests(SimpleTestCase):
    def render(self, arguments: str) -> str:
        return Template("{% load design_system %}{% design_system_css " + arguments + " %}").render(
            Context()
        )

    def test_links_the_core_sheet_and_preloads_no_font(self) -> None:
        html = self.render("")

        self.assertEqual(
            re.findall(r'<link rel="(\w+)" href="([^"]+)"', html),
            [("stylesheet", f"/static/{CORE_STYLESHEET}")],
        )
        # Measured: a font preload delayed the throttled first paint and the
        # metric-matched fallback already keeps the swap from moving text.
        self.assertNotIn("preload", html)

    def test_signed_out_pages_mark_a_dark_theme_before_the_body_exists(self) -> None:
        html = self.render("")
        self.assertIn("classList.add('dark-mode-boot')", html)
        # No stored choice: the OS preference decides (designer review 620a9e02).
        self.assertIn("d===null&&matchMedia('(prefers-color-scheme: dark)').matches", html)
        self.assertNotIn("}}", html)
        self.assertLess(html.index("dark-mode-boot"), html.index('rel="stylesheet"'))

        class Member:
            is_authenticated = True

        class Request:
            user = Member()

        signed_in = Template("{% load design_system %}{% design_system_css %}").render(
            Context({"request": Request()})
        )
        # A member's theme is rendered on the body server-side.
        self.assertNotIn("dark-mode-boot", signed_in)
        self.assertIn('rel="stylesheet"', signed_in)

    def test_feature_sheets_follow_the_core_in_one_fixed_order(self) -> None:
        html = self.render('"wiki-finder" "graph"')

        self.assertEqual(
            re.findall(r'rel="stylesheet" href="/static/([^"]+)"', html),
            [CORE_STYLESHEET, FEATURE_STYLESHEETS["graph"], FEATURE_STYLESHEETS["wiki-finder"]],
        )

    def test_an_unknown_feature_is_a_template_error(self) -> None:
        with self.assertRaises(TemplateSyntaxError):
            self.render('"no-such-feature"')

    def test_every_registered_sheet_exists(self) -> None:
        for path in (CORE_STYLESHEET, *FEATURE_STYLESHEETS.values()):
            self.assertTrue((ROOT / "core/static" / path).is_file(), path)

    @override_settings(STATIC_URL="/assets/")
    def test_urls_follow_the_static_storage(self) -> None:
        self.assertIn(f'href="/assets/{CORE_STYLESHEET}"', self.render(""))


class FeatureSheetUseTests(SimpleTestCase):
    """A page that draws a feature loads its sheet; nothing inlines the old partials."""

    def templates(self):
        for base in TEMPLATE_ROOTS:
            yield from (ROOT / base).rglob("*.html")

    def test_every_page_drawing_a_feature_loads_its_sheet(self) -> None:
        for template in self.templates():
            source = template.read_text(encoding="utf-8")
            for partial, feature in FEATURE_PARTIALS.items():
                if f'{{% include "{partial}"' not in source or template.name == Path(partial).name:
                    continue
                tags = re.findall(r"\{% design_system_css([^%]*)%\}", source)
                if not tags:
                    # A partial included by a page; the page itself is checked.
                    continue
                self.assertIn(f'"{feature}"', tags[0], f"{template} draws {partial}")

    def test_no_page_inlines_the_design_system_any_more(self) -> None:
        for template in self.templates():
            source = template.read_text(encoding="utf-8")
            self.assertNotIn("core/_design_system.html", source, template)

    def test_every_page_with_the_shell_links_the_design_system(self) -> None:
        for template in self.templates():
            source = template.read_text(encoding="utf-8")
            if "<head>" in source and '{% include "core/_site_shell_head.html" %}' in source:
                self.assertIn("{% design_system_css", source, template)
