"""Shared-sheet rules behind four visible defects (design audit 2026-12-17).

Each was a one-declaration slip that no test noticed: the footer's version
label ran into the build id, a text page drew two seams above the footer, and
on the dark theme an empty radio or checkbox was a solid light disc.
"""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

from test_support.css_rules import declarations_for

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = (REPOSITORY_ROOT / "core/static/core/css/design-system.css").read_text(
    encoding="utf-8"
)
#: The course pages keep three of the audit's defects in their own page rules.
COURSE_TEMPLATES = REPOSITORY_ROOT / "courses/templates"


def _source(name: str) -> str:
    return (COURSE_TEMPLATES / name).read_text(encoding="utf-8")


class SharedSheetVisibleDefectTests(SimpleTestCase):
    def test_the_footer_version_keeps_a_gap_between_label_and_build_id(self) -> None:
        # The link is a flex row, which drops the space between its two spans:
        # without a gap at every width the footer read "Version20261217-...".
        self.assertIn("display: inline-flex", declarations_for(DESIGN_SYSTEM, ".footer-version"))
        self.assertIn(
            "gap: var(--space-1)",
            declarations_for(DESIGN_SYSTEM, ".site-footer .footer-version"),
        )

    def test_a_text_page_draws_one_seam_above_the_footer(self) -> None:
        # The text page and the 404 wrap their bands in one <article>, so the
        # last band is not main's own child; it still must not add a second
        # dashed line to the footer's.
        self.assertIn(
            "border-bottom: 0",
            declarations_for(DESIGN_SYSTEM, "main > article:last-child > .band:last-child"),
        )

    def test_an_empty_choice_control_is_drawn_for_the_dark_theme(self) -> None:
        self.assertIn(
            "color-scheme: dark",
            declarations_for(DESIGN_SYSTEM, "body.dark-mode .form-check-input"),
        )


class CoursePageVisibleDefectTests(SimpleTestCase):
    def test_a_project_notice_is_one_flowing_paragraph(self) -> None:
        # As a grid, "Please <a>log in</a> to see your project results." broke
        # into three rows: the text before the link, the link, the text after.
        notice = declarations_for(_source("projects/_base.html"), ".notice")
        self.assertIn("padding:", notice)
        self.assertNotIn("display:", notice)

    def test_the_time_spent_group_drops_the_browser_fieldset_frame(self) -> None:
        self.assertIn('<fieldset class="field-group">', _source("homework/_submission_form.html"))
        group = declarations_for(_source("homework/homework.html"), ".field-group")
        for declaration in ("border: 0", "margin: 0", "min-width: 0", "padding: 0"):
            self.assertIn(declaration, group)

    def test_the_statistics_tables_fit_a_phone_column(self) -> None:
        source = _source("homework/stats.html")
        narrow = source[source.index("@media (max-width: 47.99rem)") :]
        narrow = narrow[: narrow.index("{% endblock %}")]
        # Tighter column gaps and a wrapping metric name keep all seven columns
        # in view; the keyboard-reachable scroll frame stays as the fallback.
        self.assertRegex(
            narrow,
            r"\.stats-table th,\s*\.stats-table td \{\s*padding-inline-end: var\(--space-1\);",
        )
        self.assertRegex(narrow, r"\.stats-table tbody th \{\s*white-space: normal;")
        self.assertEqual(len(re.findall(r'class="stats-scroll"\s+tabindex="0"', source)), 3)
