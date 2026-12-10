"""The shared stage card fixes its own narrow-slot layout; pages never restyle it upward.

Design review A3 (2026-12): in the family page's narrower column the card's
headings wrapped to three lines beside a badge centred on the whole block, and
the page made the type bigger.  The fix lives in the component.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = (ROOT / "core/static/core/css/design-system.css").read_text()
# The family landing draws its public chapters from one partial (intake 912defc0).
FAMILY_PAGE = (ROOT / "courses/templates/courses/course_family.html").read_text() + (
    ROOT / "courses/templates/courses/_family_public_body.html"
).read_text()


class StageCardPartialTests(SimpleTestCase):
    def test_badge_is_top_aligned_with_the_first_heading_line_centred_on_it(self):
        step_match = re.search(r"\.stage-card-step \{([^}]*)\}", DESIGN_SYSTEM)
        assert step_match is not None
        step = step_match.group(1)
        self.assertIn("align-items: start", step)
        heading = re.search(r"\.stage-card:not\(\.stage-card-rail\) h3 \{([^}]*)\}", DESIGN_SYSTEM)
        self.assertIsNotNone(heading)
        assert heading is not None
        self.assertIn("padding-top: calc((var(--step-badge-size) - 1lh) / 2)", heading.group(1))
        self.assertIn("line-height: 1.25", heading.group(1))
        self.assertIn("text-wrap: balance", heading.group(1))

    def test_cards_in_a_row_share_rows_from_48rem(self):
        self.assertRegex(
            DESIGN_SYSTEM,
            r"@media \(min-width: 48rem\) \{\s*"
            r"\.card-grid-3:has\(> \.stage-card:not\(\.stage-card-rail\)\) \{"
            r"\s*grid-template-rows: auto auto 1fr;",
        )
        self.assertIn("grid-template-rows: subgrid;", DESIGN_SYSTEM)

    def test_the_family_page_does_not_restyle_the_card(self):
        for override in (
            ".journey-grid .stage-card h3",
            ".journey-grid .stage-card > p",
            ".journey-grid .stage-card-step",
        ):
            self.assertNotIn(override, FAMILY_PAGE)
