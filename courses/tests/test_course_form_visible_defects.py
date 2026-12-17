"""Page rules behind three visible course-page defects (design audit 2026-12-17)."""

from __future__ import annotations

import re
from pathlib import Path

from django.test import SimpleTestCase

from test_support.css_rules import declarations_for

TEMPLATES = Path(__file__).resolve().parents[1] / "templates"


def _source(name: str) -> str:
    return (TEMPLATES / name).read_text(encoding="utf-8")


class CoursePageVisibleDefectTests(SimpleTestCase):
    def test_the_time_spent_group_drops_the_browser_fieldset_frame(self) -> None:
        self.assertIn('<fieldset class="field-group">', _source("homework/_submission_form.html"))
        group = declarations_for(_source("homework/homework.html"), ".field-group")
        for declaration in ("border: 0", "margin: 0", "min-width: 0", "padding: 0"):
            self.assertIn(declaration, group)
