"""The site has one FAQ block, and every list of questions renders through it.

Owner rule (2026-11-26): "we have so many different ways of doing FAQ -- one
canonical one, documented in the design system."  The canonical block is
``templates/core/_faq.html``.  Owner decision (2026-12-09): the questions fold
again across the whole site -- each item a native ``<details>``, closed, the
question as a bold heading in its summary and the answer kept in the DOM -- in
one column held to the reading width ("one column but maybe not full width").
The ``FAQPage`` JSON-LD is written from the same items.  Its CSS lives once in
``core/static/core/css/design-system.css``.
See _docs/design/design-system.md, "FAQ".

These checks fail when a template writes its own FAQ again: its own question
markup or CSS, one of the retired FAQ class names, the disclosure fold used for
questions, or a ``FAQPage`` node built anywhere but the block's template tag.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

from django.template import Context, Template
from django.test import RequestFactory, SimpleTestCase

from core.templatetags.faq import (
    FAQ_STRUCTURED_DATA_MAX_ANSWER_CHARS,
    FAQ_STRUCTURED_DATA_MAX_ITEMS,
    answer_text,
    faq_page_node,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_ROOTS = (
    REPOSITORY_ROOT / "templates",
    *sorted(path for path in REPOSITORY_ROOT.glob("*/templates") if path.is_dir()),
)

PARTIAL = "templates/core/_faq.html"
DESIGN_SYSTEM = "core/static/core/css/design-system.css"
TEMPLATE_TAG = "core/templatetags/faq.py"

#: The disclosure fold (`.faq-panel` + `.faq-fold`) folds one long block that is
#: not a list of questions.  These are its only users; a new one is a design
#: decision, and a list of questions never is one.
DISCLOSURE_USERS = {
    # An episode's transcript.
    "templates/public/podcast_detail.html",
    # A dashboard's per-homework question breakdown (statistics, not answers).
    "courses/templates/courses/dashboard.html",
    # The invite page's folded staff-only reward setup panel (not a question).
    "courses/templates/courses/referrals.html",
    # A pending Slack request's sample post that asks for a vouch (#670): one
    # quoted post carrying the request's own link, kept under its copy field.
    "slack_access/templates/slack_access/_vouch_sharing.html",
    # The links an applicant shows members on the vouch page (intake 7e1fa8d3):
    # one optional form section folded away (not a list of questions), and the
    # "Add another post" fields inside it.
    "slack_access/templates/slack_access/_shared_links_fields.html",
    "slack_access/templates/slack_access/_shared_links_fold.html",
    # The same fold under a waiting request's vouch link.
    "slack_access/templates/slack_access/_approval_routes.html",
}
#: Owner (2026-12-09): the /slack FAQ is being removed by the agent that owns
#: that page, so it is not moved onto the section; drop this entry with it.
FAQ_BEING_REMOVED = {"templates/review/slack.html"}
DISCLOSURE_CLASSES = re.compile(r"\bfaq-(?:fold|panel)\b")

#: Class names of the FAQ implementations the canonical block replaced.
RETIRED_CLASSES = re.compile(
    r"(?<![\w-])\.?(?:faq-grid|faq-item|faq-note|family-faq-list|faq-permalink(?:-row)?"
    r"|faq-question-head|academy-faq)(?![\w-])"
)
COMPONENT_CLASS = re.compile(r"(?<![\w-])faq-list[\w-]*")
COMPONENT_SELECTOR = re.compile(r"\.faq-list[\w-]*[^{};]*\{")
#: A heading whose whole content is a question field: `<h3>{{ item.question }}</h3>`.
QUESTION_HEADING = re.compile(r"<h[1-6][^>]*>\s*\{\{\s*[\w.]+\.question\s*\}\}")


#: How a template draws the block: an include of the partial or the block tag.
FAQ_CALL = re.compile(r'\{%\s*include\s+"core/_faq\.html"[^%]*%\}|\{%\s*faq\b[^%]*%\}')
#: Blocks that sit under a heading the page already owns, so they take none.
HEADLESS_FAQ_USERS = {
    # An article's FAQ sits under the body's own "FAQ" heading.
    "templates/public/article_detail.html",
    # /academy/faq/: the page's h1 is the heading.
    "academy/templates/academy/faq.html",
    # The invite page's one "What counts as an invite?" rule.
    "courses/templates/courses/referrals.html",
    # A course FAQ module page: the page's h1 names the module.
    "templates/review/course_faq_module.html",
}


def _relative(path: Path) -> str:
    return str(path.relative_to(REPOSITORY_ROOT))


def _templates() -> list[Path]:
    paths: list[Path] = []
    for root in TEMPLATE_ROOTS:
        paths.extend(sorted(root.rglob("*.html")))
    return paths


def _python_sources() -> list[Path]:
    paths: list[Path] = []
    for top in sorted(REPOSITORY_ROOT.iterdir()):
        if top.is_dir() and not top.name.startswith(".") and top.name != "node_modules":
            paths.extend(sorted(top.rglob("*.py")))
    return paths


class FaqComponentContractTests(SimpleTestCase):
    def test_only_the_partial_draws_faq_markup(self) -> None:
        failures = []
        for path in _templates():
            name = _relative(path)
            if name in {PARTIAL, DESIGN_SYSTEM}:
                continue
            source = path.read_text(encoding="utf-8")
            for match in COMPONENT_CLASS.finditer(source):
                line = source.count("\n", 0, match.start()) + 1
                failures.append(f"{name}:{line} uses {match.group(0)}; include {PARTIAL}")
            for match in QUESTION_HEADING.finditer(source):
                line = source.count("\n", 0, match.start()) + 1
                failures.append(f"{name}:{line} draws its own question heading")
        self.assertEqual(failures, [])

    def test_only_the_design_system_styles_the_faq(self) -> None:
        failures = []
        for path in _templates():
            name = _relative(path)
            if name == DESIGN_SYSTEM:
                continue
            source = path.read_text(encoding="utf-8")
            if COMPONENT_SELECTOR.search(source):
                failures.append(f"{name} restyles .faq-list; change {DESIGN_SYSTEM}")
        self.assertEqual(failures, [])
        design_system = (REPOSITORY_ROOT / DESIGN_SYSTEM).read_text(encoding="utf-8")
        for selector in (".faq-list {", ".faq-list-item {", ".faq-list-summary {"):
            self.assertIn(selector, design_system)

    def test_every_faq_is_the_shared_section(self) -> None:
        """A page hands its heading to the block rather than drawing its own frame.

        Owner (2026-12-09): "analyze all the other FAQ sections across the
        website. They all should look the same, use the same include."
        """

        failures = []
        users = set()
        for path in _templates():
            name = _relative(path)
            if name == PARTIAL:
                continue
            source = path.read_text(encoding="utf-8")
            calls = [m.group(0) for m in FAQ_CALL.finditer(source)]
            if not calls:
                continue
            users.add(name)
            for call in calls:
                if "heading=" not in call and name not in HEADLESS_FAQ_USERS | FAQ_BEING_REMOVED:
                    failures.append(f"{name}: {call[:80]} draws no heading; pass heading=")
            if "ask away" in source:
                failures.append(f"{name}: the closing line reads 'Join Slack'")
        self.assertEqual(failures, [])
        self.assertTrue(HEADLESS_FAQ_USERS <= users, HEADLESS_FAQ_USERS - users)

    def test_retired_faq_classes_are_gone(self) -> None:
        failures = []
        for path in _templates():
            source = path.read_text(encoding="utf-8")
            for match in RETIRED_CLASSES.finditer(source):
                line = source.count("\n", 0, match.start()) + 1
                failures.append(f"{_relative(path)}:{line} {match.group(0)}")
        self.assertEqual(failures, [])

    def test_the_disclosure_fold_is_not_used_for_questions(self) -> None:
        users = set()
        for path in _templates():
            name = _relative(path)
            if name == DESIGN_SYSTEM:
                continue
            if DISCLOSURE_CLASSES.search(path.read_text(encoding="utf-8")):
                users.add(name)
        self.assertEqual(users - DISCLOSURE_USERS, set())

    def test_only_the_template_tag_builds_faqpage_data(self) -> None:
        failures = []
        for path in _python_sources():
            name = _relative(path)
            if name == TEMPLATE_TAG or "/tests/" in f"/{name}":
                continue
            if '"FAQPage"' in path.read_text(encoding="utf-8"):
                failures.append(name)
        for path in _templates():
            if _relative(path) != PARTIAL and "FAQPage" in path.read_text(encoding="utf-8"):
                failures.append(_relative(path))
        self.assertEqual(failures, [])


class FaqBlockRenderTests(SimpleTestCase):
    def _render(self, template: str, **context) -> str:
        return Template(template).render(Context(context))

    def test_items_render_as_closed_details_with_one_faqpage(self) -> None:
        items = [
            {
                "id": "faq-1",
                "question": "Is it free?",
                "answer_html": "<p>Yes, <a href='/x'>always</a>.</p>",
            },
            {"question": "Can I join late?", "answer": "Yes & welcome."},
        ]
        html = self._render('{% include "core/_faq.html" with items=items %}', items=items)
        self.assertIn('<details class="faq-list-item" id="faq-1">', html)
        self.assertIn('<details class="faq-list-item">', html)
        self.assertNotIn(" open", html.split("<script")[0])
        self.assertRegex(
            html,
            r'<summary class="faq-list-summary">\s*<h3 class="faq-list-question">Is it free\?</h3>',
        )
        self.assertIn('<span class="faq-list-marker" aria-hidden="true"></span>', html)
        # The answer is in the page (indexed), inside the fold, not fetched on open.
        self.assertIn("<a href='/x'>always</a>", html)
        self.assertIn("<p>Yes &amp; welcome.</p>", html)
        self.assertEqual(html.count('"@type": "FAQPage"'), 1)
        self.assertIn('"text": "Yes, always."', html)
        self.assertNotIn("faq-list-column", html)

    def test_structured_data_can_be_left_to_the_page(self) -> None:
        items = [{"question": "Q?", "answer": "A."}]
        html = self._render(
            '{% include "core/_faq.html" with items=items structured_data=False %}', items=items
        )
        self.assertNotIn("FAQPage", html)

    def test_closing_line_and_empty_list(self) -> None:
        items = [{"question": "Q?", "answer": "A."}]
        html = self._render(
            '{% include "core/_faq.html" with items=items closing="More?" '
            'closing_url="/slack" closing_label="Join Slack" %}',
            items=items,
        )
        self.assertIn('<p class="faq-list-closing">', html)
        self.assertIn('<a class="band-link" href="/slack">Join Slack</a>', html)
        self.assertEqual(
            self._render('{% include "core/_faq.html" with items=items %}', items=[]).strip(), ""
        )

    def test_one_centred_column_at_the_reading_width(self) -> None:
        css = (REPOSITORY_ROOT / DESIGN_SYSTEM).read_text(encoding="utf-8")
        rule = css[css.index(".faq-column {") :]
        rule = rule[: rule.index("}")]
        self.assertIn("max-width: var(--reading-width)", rule)
        # Owner (2026-12-09): the /courses FAQ sat pushed to the left; every
        # FAQ is centred in the column that holds it.
        self.assertIn("margin-inline: auto", rule)
        self.assertNotIn("grid-template-columns", rule)
        self.assertNotIn("faq-list-column", css)

    def test_a_heading_makes_the_block_a_labelled_section_with_the_slack_line(self) -> None:
        items = [{"question": "Q?", "answer": "A."}]
        html = self._render(
            '{% include "core/_faq.html" with items=items heading="Frequent questions" '
            'heading_id="x-faq-heading" section_id="questions" section_class="band-x" %}',
            items=items,
        )
        self.assertRegex(
            html,
            r'<section\s+class="faq band-x"\s+id="questions"\s+'
            r'aria-labelledby="x-faq-heading"\s+data-faq\s*>',
        )
        column = html[html.index('<div class="faq-column">') :]
        self.assertLess(
            column.index('<h2 id="x-faq-heading">Frequent questions</h2>'),
            column.index('<div class="faq-list">'),
        )
        # The default closing line: "Join Slack" is the whole link text.
        self.assertRegex(
            html,
            r'<p class="faq-list-closing">\s*Have more questions\?\s*'
            r'<a class="band-link" href="/slack">Join Slack</a>\s*</p>',
        )
        self.assertNotIn("ask away", html)

    def test_a_page_closing_line_replaces_the_slack_line(self) -> None:
        items = [{"question": "Q?", "answer": "A."}]
        own = self._render(
            '{% include "core/_faq.html" with items=items heading="H" closing_url="/faq/x" '
            'closing_label="See the full course FAQ →" %}',
            items=items,
        )
        self.assertIn(">See the full course FAQ →</a>", own)
        self.assertNotIn("Join Slack", own)
        off = self._render(
            '{% include "core/_faq.html" with items=items heading="H" more_questions=False %}',
            items=items,
        )
        self.assertNotIn("faq-list-closing", off)
        headless = self._render('{% include "core/_faq.html" with items=items %}', items=items)
        self.assertNotIn("<section", headless)
        self.assertNotIn("Join Slack", headless)

    def test_permalinks_sit_inside_the_fold(self) -> None:
        items = [{"id": "abc123", "question": "Q?", "answer": "A."}]
        html = self._render(
            '{% include "core/_faq.html" with items=items permalinks=True %}', items=items
        )
        details = html[html.index("<details") : html.index("</details>")]
        self.assertIn('<a class="faq-list-permalink" href="#abc123">', details)

    def test_a_deep_link_opens_its_item(self) -> None:
        script = (REPOSITORY_ROOT / "core/static/core/accessibility.js").read_text(encoding="utf-8")
        self.assertIn('closest("details.faq-list-item")', script)
        self.assertIn('addEventListener("hashchange", openFaqTarget)', script)


class FaqBlockTagTests(SimpleTestCase):
    """Copy written in a template goes through `{% faq %}`, not into Python."""

    def test_block_tag_collects_items_and_renders_the_partial(self) -> None:
        html = Template(
            "{% load faq %}"
            '{% faq items=items closing="More?" closing_url="/slack" closing_label="Join" %}'
            '{% faqitem question="Is it free?" unless_asked="free" %}Yes, always.{% endfaqitem %}'
            '{% faqitem question="Can I join?" %}<p>Any <a href="/x">time</a>.</p>{% endfaqitem %}'
            "{% endfaq %}"
        ).render(Context({"items": [{"question": "Q from data?", "answer": "A."}]}))
        self.assertIn('<h3 class="faq-list-question">Q from data?</h3>', html)
        self.assertIn('<h3 class="faq-list-question">Is it free?</h3>', html)
        self.assertIn("<p>Yes, always.</p>", html)
        self.assertIn('<h3 class="faq-list-question">Can I join?</h3>', html)
        self.assertIn('<p>Any <a href="/x">time</a>.</p>', html)
        self.assertIn('<a class="band-link" href="/slack">Join</a>', html)
        self.assertEqual(html.count('"@type": "FAQPage"'), 1)

    def test_unless_asked_drops_a_repeated_subject(self) -> None:
        html = Template(
            "{% load faq %}{% faq items=items %}"
            '{% faqitem question="Is it really free?" unless_asked="free" %}Yes.{% endfaqitem %}'
            "{% endfaq %}"
        ).render(Context({"items": [{"question": "Is the course free?", "answer": "Yes."}]}))
        self.assertNotIn("Is it really free?", html)
        self.assertIn("Is the course free?", html)

    def test_a_faqitem_outside_the_block_is_an_error(self) -> None:
        from django.template import TemplateSyntaxError

        with self.assertRaises(TemplateSyntaxError):
            Template('{% load faq %}{% faqitem question="Q?" %}A{% endfaqitem %}').render(
                Context({})
            )

    def test_faq_node_does_not_rerun_context_processors_and_keeps_request_url(self) -> None:
        request = RequestFactory().get("/courses/de-zoomcamp")
        template = Template(
            "{% load faq %}{% faq items=items %}"
            '{% faqitem question="Is it free?" id="free" %}Yes.{% endfaqitem %}'
            "{% endfaq %}"
        )
        with patch(
            "django.template.context.RequestContext",
            side_effect=AssertionError("FaqNode must not construct a RequestContext"),
        ):
            html = template.render(
                Context(
                    {
                        "request": request,
                        "items": [{"id": "q1", "question": "Q1?", "answer": "A1."}],
                    }
                )
            )
        self.assertIn('"@type": "FAQPage"', html)
        self.assertIn("/courses/de-zoomcamp#q1", html)
        self.assertIn("/courses/de-zoomcamp#free", html)

    def test_answer_text_uses_precomputed_value_without_restripping_html(self) -> None:
        item = {"answer_html": "<p>stale html</p>", "answer_text": "precomputed text"}
        self.assertEqual(answer_text(item), "precomputed text")

    def test_large_faq_structured_data_is_capped_and_slimmed(self) -> None:
        long_answer = "word " * 200
        items = [
            {
                "id": f"q{index:04d}",
                "question": f"Question {index}?",
                "answer_text": long_answer.strip(),
            }
            for index in range(FAQ_STRUCTURED_DATA_MAX_ITEMS + 20)
        ]
        node = faq_page_node(items, page_url="https://datatalks.club/faq/test.html")
        self.assertEqual(node["@type"], "FAQPage")
        self.assertEqual(len(node["mainEntity"]), FAQ_STRUCTURED_DATA_MAX_ITEMS)
        for entry in node["mainEntity"]:
            text = entry["acceptedAnswer"]["text"]
            self.assertLessEqual(len(text), FAQ_STRUCTURED_DATA_MAX_ANSWER_CHARS + 1)
            self.assertTrue(text.endswith("…"))
        # Payload stays compact instead of hundreds of kilobytes.
        self.assertLess(len(json.dumps(node, ensure_ascii=False)), 40_000)

    def test_small_faq_structured_data_keeps_full_answers_untruncated(self) -> None:
        long_answer = ("word " * 200).strip()
        items = [{"id": "q1", "question": "Question 1?", "answer_text": long_answer}]
        node = faq_page_node(items, page_url="https://datatalks.club/blog/test")
        self.assertEqual(len(node["mainEntity"]), 1)
        self.assertEqual(node["mainEntity"][0]["acceptedAnswer"]["text"], long_answer)
