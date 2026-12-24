"""Design contracts for the homework questions embedded in course content.

The text answer and the choice tiles are two drawings of one control ("your
answer"), so they wear one surface in every state a reader meets them in
(owner feedback 2026-12-11: a beige box on one step, white tiles on the next).
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from django.template.loader import get_template
from django.test import SimpleTestCase

from test_support import css_audit

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
EMBEDDED_STYLESHEET = REPOSITORY_ROOT / "core/static/core/css/embedded-homework.css"
SHARED_STYLESHEET = REPOSITORY_ROOT / "core/static/core/css/design-system.css"


def _declarations(path: Path, selector: str) -> dict[str, str]:
    """What a stylesheet's top-level rules declare for one selector."""
    found: dict[str, str] = {}
    # The parser reads a rule's lead comment as part of its selector.
    css = re.sub(r"/\*.*?\*/", "", path.read_text(encoding="utf-8"), flags=re.DOTALL)
    for rule in css_audit.rules(css):
        if not rule.context and selector in css_audit.selector_list(rule.selector):
            found.update(dict(css_audit.declarations(rule.body)))
    return found


def _render(mode: str) -> str:
    """One text question and one choice question, as a reader in `mode` gets them."""
    questions = [
        SimpleNamespace(
            key="q1",
            kind="long_text",
            pk=975,
            number=1,
            points=1,
            text="Why this topic?",
            input_type="text",
            input_step=None,
            options=[],
        ),
        SimpleNamespace(
            key="q2",
            kind="choice",
            pk=976,
            number=2,
            points=1,
            text="Which modality?",
            input_type="text",
            input_step=None,
            options=[SimpleNamespace(key="image", label="Image")],
        ),
    ]
    rows = [
        SimpleNamespace(
            question=question,
            value="",
            selected=[],
            prompt_html="",
            prompt_label="",
            lead_html="",
            result=None,
            closest_match_note="",
            save_url="",
        )
        for question in questions
    ]
    return get_template("courses/_embedded_questions.html").render(
        {"embedded_rows": rows, "embedded_mode": mode, "embedded_editable": mode == "live"}
    )


class EmbeddedAnswerSurfaceTests(SimpleTestCase):
    def test_disabled_text_answer_shares_the_option_tiles_surface(self) -> None:
        shared = _declarations(SHARED_STYLESHEET, ".field-input[disabled]")["background"]
        tiles = _declarations(EMBEDDED_STYLESHEET, ".eh-inline-option")["background"]
        answer = _declarations(EMBEDDED_STYLESHEET, ".eh-answer .field-input[disabled]")[
            "background"
        ]

        self.assertEqual(tiles, "var(--card)")
        self.assertEqual(answer, tiles)
        # The point of the rule: the forms' shared disabled fill is not this one.
        self.assertEqual(shared, "var(--sand)")

    def test_a_disabled_option_tile_is_not_repainted(self) -> None:
        self.assertNotIn(
            "background",
            _declarations(EMBEDDED_STYLESHEET, ".eh-inline-option:has(input:disabled)"),
        )

    def test_signed_out_markup_matches_both_rules(self) -> None:
        for mode in ("public", "blocked"):
            with self.subTest(mode=mode):
                html = _render(mode)

                self.assertRegex(
                    html,
                    r'(?s)<fieldset class="eh-answer">.*?<textarea class="field-input" rows="4"'
                    r"[^>]*\bdisabled\b",
                )
                self.assertRegex(
                    html,
                    r'<label class="eh-inline-option"><input class="eh-inline-control"'
                    r' type="radio"[^>]*\bdisabled\b',
                )

    def test_an_editable_answer_is_not_disabled(self) -> None:
        html = _render("live")

        self.assertRegex(html, r'<textarea class="field-input" rows="4" name="answer-q1"')
        self.assertNotRegex(html, r'<textarea class="field-input"[^>]*\bdisabled\b')
