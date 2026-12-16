"""The border system, as a check instead of a memory.

Every ``border``, ``border-*`` side, ``border-radius``, ``box-shadow`` and
``outline`` in page and partial CSS is one of the tokens defined on
``:root, body`` in ``core/static/core/css/design-system.css`` (see
``_docs/design/design-system.md#borders``): ``--border-soft``,
``--border-strong``, ``--border-field``, ``--border-quiet``, ``--rule``,
``--seam``, the five ``--radius-*`` steps, the ``--shadow-popover`` blur and
``--outline-focus``.  Before the system the site mixed 1px/1.5px/2px/3px edges,
ink and soft colours, a dozen radii and hard shadows on cards as well as
buttons; the hard offset CTA shadows were retired outright (owner
2026-12-16) and the one token shadow left is the popover blur.

This test fails on any raw length (``px``/``rem``/``em``) or raw colour in one
of those declarations, except:

* ``0`` / ``none`` -- switching a border off;
* percentage radii (``50%``, the ``--drawn-circle*`` shapes);
* ``border-color`` / ``border-style`` / ``border-width`` and the other
  longhands -- states (hover, invalid, active) recolour a token edge;
* the reviewed rows in ``ALLOWED`` below: shapes drawn out of borders (a tick, a
  chevron, a chart key), not frames.
"""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

from test_support.css_rules import declarations_for

ROOT = Path(__file__).resolve().parents[2]

TEMPLATE_GLOBS = ("templates/**/*.html", "*/templates/**/*.html")

EXCLUDED_PREFIXES = (
    # The Django admin skin, outside the public design system.
    "templates/unfold/",
)
EXCLUDED_FILES = frozenset(
    {
        # HTML email: mail clients do not support CSS custom properties, and
        # the partial that defines the tokens is not part of an email.
        "templates/community_base/mail/email.html",
        "core/templates/accessibility/email.html",
    }
)

DECLARATION = re.compile(
    r"(?<![\w-])(?P<prop>border(?:-(?:top|right|bottom|left|block|inline)(?:-(?:start|end))?)?"
    r"|border-radius|box-shadow|outline)\s*:\s*(?P<value>[^;{}\"]+)",
)
RAW_LENGTH = re.compile(r"(?<![\w.-])-?(?P<num>\d*\.?\d+)(?:px|rem|em)\b")
RAW_COLOUR = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\(|\bhsla?\(")

# Reviewed exceptions: (relative path, selector, declaration) -> why.
ALLOWED: dict[tuple[str, str, str], str] = {
    (
        "core/static/core/css/design-system.css",
        ".faq-fold-marker, .row-fold-marker",
        "border-bottom: 2px solid var(--indigo)",
    ): "Two borders rotated 45 degrees draw the fold chevron.",
    (
        "core/static/core/css/design-system.css",
        ".faq-fold-marker, .row-fold-marker",
        "border-right: 2px solid var(--indigo)",
    ): "Two borders rotated 45 degrees draw the fold chevron.",
    (
        "templates/core/home.html",
        ".build-check::after",
        "border-bottom: 0.13rem solid var(--card)",
    ): "Two borders rotated 45 degrees draw the check glyph.",
    (
        "templates/core/home.html",
        ".build-check::after",
        "border-left: 0.13rem solid var(--card)",
    ): "Two borders rotated 45 degrees draw the check glyph.",
    (
        "core/static/core/css/design-system.css",
        ".masthead .theme-toggle .dot",
        "border: 2px solid currentColor",
    ): "The half-filled theme-toggle glyph is drawn as a ring in the text colour.",
    (
        "core/static/core/css/design-system.css",
        ".event-day-dot",
        "border: 2px solid var(--muted)",
    ): "The hollow day marker on the events timeline -- a glyph, not a frame.",
    (
        "core/static/core/css/design-system.css",
        ".event-timeline::before",
        "border-left: 2px dotted var(--line-soft)",
    ): "The dotted timeline rail behind the events days.",
    (
        "core/static/core/css/design-system.css",
        ".archive-row:not(.archive-row-undated)::before",
        "border-left: 2px dotted var(--line-soft)",
    ): "The dotted timeline rail behind dated archive rows.",
    (
        "core/static/core/css/design-system.css",
        ".graph-node",
        "border: 2px solid var(--indigo)",
    ): "A node of the knowledge-graph drawing; the legend swatch repeats it.",
    (
        "core/static/core/css/design-system.css",
        ".legend-swatch",
        "border: 1.5px solid var(--line)",
    ): "Legend key for the graph drawing.",
    (
        "courses/templates/courses/course_list.html",
        ".step",
        "border-top: 3px solid var(--line)",
    ): "The ink bar that heads each numbered step on /courses -- a drawn mark.",
    (
        "courses/templates/courses/dashboard.html",
        ".metric-help-button",
        "border: 1px solid currentColor",
    ): "The circled 'i' glyph of the metric help control.",
    (
        "courses/templates/courses/dashboard.html",
        ".range-mean",
        "border: 2px solid var(--ink)",
    ): "Mean marker drawn on the range chart.",
    (
        "courses/templates/courses/dashboard.html",
        ".k-mean",
        "border: 2px solid var(--ink)",
    ): "Mean marker in the range chart key.",
    (
        "courses/templates/projects/stats.html",
        ".distribution-marker-average",
        "border: 1px solid var(--line)",
    ): "Average marker drawn on the distribution chart.",
    (
        "courses/templates/projects/stats.html",
        ".key-middle",
        "border: 1px solid var(--line)",
    ): "Chart key swatch.",
    (
        "courses/templates/projects/stats.html",
        ".key-average",
        "border: 1px solid var(--line)",
    ): "Chart key swatch.",
    (
        "courses/templates/projects/site_gallery.html",
        ".gallery-select-shell::after",
        "border-bottom: 2px solid currentColor",
    ): "Two borders rotated 45 degrees draw the select chevron.",
    (
        "courses/templates/projects/site_gallery.html",
        ".gallery-select-shell::after",
        "border-right: 2px solid currentColor",
    ): "Two borders rotated 45 degrees draw the select chevron.",
    (
        "courses/templates/courses/dashboard.html",
        ".share > div + div",
        "border-inline-start: 2px solid var(--card)",
    ): "The gap between segments of one stacked share bar, cut in the card colour.",
    (
        "courses/templates/courses/dashboard.html",
        ".time-split .hw",
        "border-inline-start: 2px solid var(--card)",
    ): "The gap between the two halves of the time-split bar, cut in the card colour.",
}

COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
TEMPLATE_TAG = re.compile(r"\{[%{#].*?[%}#]\}", re.DOTALL)
TEMPLATE_COMMENT = re.compile(r"\{% comment %\}.*?\{% endcomment %\}", re.DOTALL)


def _blank(match: re.Match[str]) -> str:
    return re.sub(r"[^\n]", " ", match.group(0))


def _template_files():
    seen = set()
    for pattern in TEMPLATE_GLOBS:
        # Sorted: glob order is filesystem-dependent and the search-box test
        # compares an ordered list.
        for path in sorted(ROOT.glob(pattern)):
            rel = path.relative_to(ROOT).as_posix()
            if rel in seen or rel.startswith(EXCLUDED_PREFIXES) or rel in EXCLUDED_FILES:
                continue
            if any(part.startswith(".") for part in path.relative_to(ROOT).parts):
                continue
            seen.add(rel)
            yield rel, path


def _selector_for(text: str, position: int) -> str:
    opening = text.rfind("{", 0, position)
    if opening == -1:
        return "<no rule>"
    start = max(
        text.rfind("}", 0, opening), text.rfind("{", 0, opening), text.rfind(";", 0, opening)
    )
    return " ".join(text[start + 1 : opening].split())


def off_system_declarations():
    found = []
    for rel, path in _template_files():
        text = path.read_text(encoding="utf-8")
        if not any(word in text for word in ("border", "box-shadow", "outline")):
            continue
        text = TEMPLATE_TAG.sub(_blank, TEMPLATE_COMMENT.sub(_blank, COMMENT.sub(_blank, text)))
        for match in DECLARATION.finditer(text):
            value = " ".join(match["value"].split())
            declaration = f"{match['prop']}: {value}"
            raw = [n for n in RAW_LENGTH.finditer(value) if float(n["num"]) != 0]
            if not raw and not RAW_COLOUR.search(value):
                continue
            selector = _selector_for(text, match.start())
            if (rel, selector, declaration.removesuffix(" !important")) in ALLOWED:
                continue
            line = text.count("\n", 0, match.start()) + 1
            found.append(f"{rel}:{line}: {selector} {{ {declaration} }}")
    return found


class BorderTokenTests(SimpleTestCase):
    def test_border_radius_shadow_and_outline_use_the_tokens(self):
        offenders = off_system_declarations()
        self.assertEqual(
            offenders,
            [],
            "Raw border/radius/shadow/outline value found; use a border-system token "
            "(see _docs/design/design-system.md#borders):\n" + "\n".join(offenders),
        )

    def test_tokens_are_defined_once_in_the_partial(self):
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")
        for declaration in (
            "--border-soft: 1px solid var(--line-soft);",
            "--border-strong: 2px solid var(--line);",
            "--border-field: 1px solid var(--field-edge);",
            "--border-quiet: 1.5px dashed var(--line-soft);",
            "--rule: 1px solid var(--line-soft);",
            "--seam: 2px dashed var(--line-soft);",
            "--radius-sm: 0.4rem;",
            "--radius-control: 0.6rem;",
            "--radius-media: 0.75rem;",
            "--radius-card: 1rem;",
            "--radius-pill: 999px;",
            "--shadow-popover: 0 0.75rem 1.75rem var(--shadow-soft);",
            "--outline-focus: 3px solid var(--focus);",
        ):
            self.assertEqual(partial.count(declaration), 1, declaration)

    def test_the_offset_cta_shadows_are_retired(self):
        """Owner 2026-12-16: the hard offset ``--shadow-cta*`` shadows are
        retired outright -- no definition, no use anywhere.  A control
        separates by fill and edge; the popover blur is the one token
        shadow, and the event art keeps its drawn ``--art-shadow`` offset."""
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")
        self.assertNotIn("--shadow-cta", partial)
        self.assertNotIn("var(--shadow)", partial.replace("var(--shadow-soft)", ""))
        for selector in (".cta", ".cta-secondary", ".signup-button", ".card", ".event-item"):
            self.assertNotIn("box-shadow", declarations_for(partial, selector), selector)
        for selector in (".card", ".event-item"):
            block = declarations_for(partial, selector)
            self.assertIn("border: var(--border-soft);", block, selector)
        player = (ROOT / "core/static/core/css/podcast-player.css").read_text(encoding="utf-8")
        self.assertNotIn("box-shadow", declarations_for(player, ".player-play"))
        # No template restyles a retired shadow back on.
        for rel, path in _template_files():
            self.assertNotIn("--shadow-cta", path.read_text(encoding="utf-8"), rel)

    def test_secondary_is_the_flat_light_edge_button(self):
        """Role "Button / CTA": the secondary action wears the approved flat
        light-edge look -- card fill, soft 1px edge, no shadow -- while the
        primary keeps the green fill and the 2px ink edge."""
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")

        secondary = declarations_for(partial, ".cta-secondary")
        for declaration in (
            "background: var(--card);",
            "border: var(--border-soft);",
            "color: var(--ink);",
        ):
            self.assertIn(declaration, secondary)
        primary = declarations_for(partial, ".cta-primary")
        self.assertIn("background: var(--green);", primary)
        base = declarations_for(partial, ".cta")
        self.assertIn("border: var(--border-strong);", base)

    def test_the_search_field_is_drawn_as_one_control_with_its_button(self):
        """Role "Search field": the input takes the button's ink edge, radius and
        height, carries no shadow, and every search box is the one partial."""
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")

        def block(selector: str) -> str:
            return declarations_for(partial, selector)

        field = block(".search-row > .field-input")
        button = block(".search-row > .cta")
        for declaration in (
            "border: var(--border-strong);",
            "border-radius: var(--radius-control);",
            "box-shadow: none;",
            "min-height: 3.25rem;",
        ):
            self.assertIn(declaration, field)
        for declaration in ("border-radius: var(--radius-control);", "min-height: 3.25rem;"):
            self.assertIn(declaration, button)
        focus = block(".search-row > .field-input:focus-visible")
        self.assertIn("outline: var(--outline-focus);", focus)

        public_search_boxes = [
            rel
            for rel, path in _template_files()
            if not rel.startswith("studio_courses/")
            and 'type="search"' in path.read_text(encoding="utf-8")
        ]
        # The one exception is the episode transcript's in-page filter: it
        # narrows the open transcript as the reader types and submits nothing,
        # so it has no Search button to be drawn with.
        self.assertEqual(
            public_search_boxes,
            ["templates/core/_search_row.html", "templates/public/podcast_transcript.html"],
        )

    def test_the_copy_field_is_drawn_as_one_control_with_its_button(self):
        """Role "Copy field": the joined pair carries one edge weight — the
        flat light edge with the secondary Copy link, the ink edge when the
        joined button is the primary — and the invite block is the one
        partial."""
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")

        def block(selector: str) -> str:
            return declarations_for(partial, selector)

        field = block(".copy-field > .field-input")
        for declaration in (
            "border: var(--border-soft);",
            "border-inline-end: 0;",
            "border-end-end-radius: 0;",
            "border-start-end-radius: 0;",
        ):
            self.assertIn(declaration, field)
        self.assertNotIn("box-shadow", field)
        joined = block(".copy-field:has(> .cta-primary) > .field-input")
        self.assertIn("border: var(--border-strong);", joined)
        # The ink shorthand must leave the seam shut: the field still gives up
        # its inline-end edge, so the pair carries one edge, not two.
        self.assertIn("border-inline-end: 0;", joined)
        button = block(".copy-field > .cta")
        for declaration in ("border-end-start-radius: 0;", "border-start-start-radius: 0;"):
            self.assertIn(declaration, button)

        copy_fields = [
            rel
            for rel, path in _template_files()
            if "copy-field" in path.read_text(encoding="utf-8")
        ]
        self.assertEqual(copy_fields, ["courses/templates/courses/_invite_link.html"])

    def test_the_newsletter_signup_is_the_shared_signup_form(self):
        """The newsletter signup is the course registration form (owner,
        2026-12-09: one form everywhere), not a search-row pairing."""
        form = (ROOT / "templates/core/_newsletter_signup_form.html").read_text(encoding="utf-8")

        self.assertIn('{% include "forms/_signup_form.html"', form)
        self.assertNotIn("search-row", form)

    def test_person_portraits_wear_the_soft_ring(self):
        """Role "Portrait": a person's face sits in the soft 1px edge, never the
        2px ink ring of a drawn mark (owner feedback 2026-11-26: the ink ring
        read as too heavy).  The hand-drawn number discs keep theirs."""
        for rel, selector in (
            ("core/static/core/css/design-system.css", ".avatar"),
            ("core/static/core/css/design-system.css", ".person-chip-portrait"),
            ("templates/public/person_detail.html", ".person-portrait"),
            ("templates/public/article_detail.html", ".article-portrait"),
            ("academy/templates/academy/_styles.html", ".academy-person img"),
        ):
            with self.subTest(selector=selector):
                text = (ROOT / rel).read_text(encoding="utf-8")
                block = declarations_for(text, selector)
                self.assertIn("border: var(--border-soft);", block)
        partial = (ROOT / "core/static/core/css/design-system.css").read_text(encoding="utf-8")
        # One drawn badge rule for the stage card and the numbered-steps list.
        start = partial.index("\n.step-number,\n.steps-badge {")
        self.assertIn("var(--border-strong)", partial[start : partial.index("}", start)])
