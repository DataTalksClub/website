"""The shared stage-cards sequence renders one unified component across landings.

Homepage ("From following tutorials to building your own projects.") and course
family landings ("Three stages of the course") include `core/_stage_cards.html`
(which loops over `core/_stage_card.html`) and share one set of rules in
`design-system.css`; pages never restyle the card on their own.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[2]
DESIGN_SYSTEM = (ROOT / "core/static/core/css/design-system.css").read_text()
COURSE_FAMILY_CSS = (ROOT / "core/static/core/css/course-family.css").read_text()
HOME_PAGE = (ROOT / "templates/core/home.html").read_text()
# The family landing draws its public chapters from one partial (intake 912defc0).
FAMILY_PAGE = (ROOT / "courses/templates/courses/course_family.html").read_text() + (
    ROOT / "courses/templates/courses/_family_public_body.html"
).read_text()


class StageCardPartialTests(SimpleTestCase):
    def test_both_landings_render_the_shared_stage_cards_include(self):
        self.assertIn('{% include "core/_stage_cards.html"', HOME_PAGE)
        self.assertIn('{% include "core/_stage_cards.html"', FAMILY_PAGE)

    def test_stage_media_and_figure_align_cards_on_one_baseline(self):
        figure_match = re.search(r"\.stage-card-figure \{([^}]*)\}", DESIGN_SYSTEM)
        self.assertIsNotNone(figure_match)
        assert figure_match is not None
        figure = figure_match.group(1)
        self.assertIn("align-items: flex-end", figure)
        self.assertIn("justify-content: center", figure)
        heading = re.search(r"\.stage-card h3 \{([^}]*)\}", DESIGN_SYSTEM)
        self.assertIsNotNone(heading)
        assert heading is not None
        self.assertIn("line-height: 1.3", heading.group(1))
        self.assertIn("text-wrap: balance", heading.group(1))

    def test_three_columns_from_48rem_and_single_column_on_small_tablet(self):
        self.assertRegex(
            DESIGN_SYSTEM,
            r"@media \(min-width: 48rem\) \{\s*"
            r"\.card-grid-3:has\(> \.stage-card\) \{"
            r"\s*grid-template-columns: repeat\(3, minmax\(0, 1fr\)\);",
        )

    def test_the_family_page_does_not_restyle_the_card(self):
        for override in (
            ".journey-grid .stage-card h3",
            ".journey-grid .stage-card > p",
            ".journey-grid .stage-card-step",
            ".stage-list",
            ".stage-row",
        ):
            self.assertNotIn(override, FAMILY_PAGE)
            self.assertNotIn(override, COURSE_FAMILY_CSS)
