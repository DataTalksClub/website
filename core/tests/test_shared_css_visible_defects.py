"""Shared-sheet rules behind four visible defects (design audit 2026-12-17).

Each was a one-declaration slip that no test noticed: the footer's version
label ran into the build id, a text page drew two seams above the footer, and
on the dark theme an empty radio or checkbox was a solid light disc.
"""

from __future__ import annotations

from pathlib import Path

from django.test import SimpleTestCase

from test_support.css_rules import declarations_for

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = (REPOSITORY_ROOT / "core/static/core/css/design-system.css").read_text(
    encoding="utf-8"
)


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
