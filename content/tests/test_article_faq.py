"""One article's frequently-asked-questions section, read from its own row.

Ten blog articles ended with a FAQ accordion on the legacy site, and the pairs
lived outside the article Markdown, so they were recovered once into a checked
capture file.  The pairs are now part of the article's own upstream frontmatter:
the content adapter validates them and carries them in the article document's
``adapter_metadata``, and this module reads them from there.

Three contracts are checked here.

The read contract: an article row that names a FAQ produces one, a row that does
not produces ``None``, and a row whose pairs cannot be rendered is refused
rather than half-rendered.

The composition contract: an article with a FAQ renders it after its body, and
an article without one renders no FAQ at all -- no heading of its own, no empty
region.

The page contract: every question and answer reaches the document with a unique,
linkable anchor, and the section publishes the FAQPage data the legacy accordion
published.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from django.db import DatabaseError
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from content.article_content import article_view, prose_sections
from content.article_faq import (
    FAQ_SECTION_ANCHOR,
    ArticleFaqError,
    article_faq,
    article_faq_answer_text,
    render_article_faq_answer,
)
from content.article_faq_format import faq_anchor_id
from content.models import SyncedDocument
from core.db_router import (
    READ_YOUR_OWN_WRITES_COOKIE,
    PrimaryReplicaRouter,
    ReadReplicaMiddleware,
)

# A slug the reviewed catalogue does not publish, so this module's rows are the
# only ones its assertions can be reading.
ARTICLE_SLUG = "a-synthetic-article-with-a-faq"
ARTICLE_PATH = f"/blog/{ARTICLE_SLUG}.html"
PAIRS = (
    {
        "question": "Is the course free?",
        "answer": "Yes. Ask in [Slack](https://datatalks.club/slack.html#llm) if unsure.",
    },
    {
        "question": "When does the next cohort start?",
        "answer": "Cohorts start in **June**.",
    },
)
BODY_BLOCKS = (
    {"kind": "heading", "id": "about", "level": 2, "text": "About the course"},
    {"kind": "text", "text": "A short course body."},
)
# A body whose source marked the FAQ's position (the legacy accordion include,
# translated at import into a typed `faq` block) under its own FAQ heading, with
# a closing note after it.
MARKED_BODY_BLOCKS = (
    *BODY_BLOCKS,
    {"kind": "heading", "id": "faqs", "level": 2, "text": "FAQs"},
    {"kind": "faq"},
    {"kind": "paragraph", "text": "A closing note."},
)


def _publish_article(
    *,
    faq: Sequence[Mapping[str, str]] | None = PAIRS,
    slug: str = ARTICLE_SLUG,
    is_published: bool = True,
    blocks: Sequence[Mapping[str, Any]] = BODY_BLOCKS,
    sponsor: Mapping[str, str] | None = None,
) -> None:
    """Publish one synced article row, the row the read model resolves.

    The FAQ travels with the article's record: the parser validated the pairs
    into ``{question, answer}`` rows, and the reader renders them from the
    synced row the page itself resolves.
    """

    from community_base.content_sync.models import ContentSource as EngineContentSource

    from content.models import SyncedDocument

    source = EngineContentSource.objects.get_or_create(
        slug="dtc-content",
        defaults={
            "repo_name": "DataTalksClub/content",
            "webhook_secret": "test-support-synthetic-secret",
        },
    )[0]
    source_path = f"articles/2026-01-15-{slug}.md"
    record: dict[str, Any] = {
        "slug": slug,
        "public_path": f"/blog/{slug}.html",
        "title": "LLM Zoomcamp",
        "subtitle": "",
        "description": "",
        "published": "2026-01-15",
        "authors": [],
        "blocks": [dict(block) for block in blocks],
        "faq": None if faq is None else [dict(pair) for pair in faq],
        "sponsor": None if sponsor is None else dict(sponsor),
        "image_source": "",
        "provenance": {
            "repository": "DataTalksClub/content",
            "revision": "a" * 40,
            "source_path": source_path,
            "source_key": slug,
            "checksum": "a" * 64,
        },
    }
    SyncedDocument.objects.update_or_create(
        source=source,
        content_kind="article",
        stable_key=slug,
        defaults={
            "slug": slug,
            "title": "LLM Zoomcamp",
            "summary": "",
            "public_path": f"/blog/{slug}.html",
            "source_path": source_path,
            "checksum": "a" * 64,
            "record": record,
            "is_published": is_published,
        },
    )


def _record(slug: str = ARTICLE_SLUG) -> dict[str, object]:
    """The projected article record the composition still reads its body from."""

    return {
        "slug": slug,
        "title": "LLM Zoomcamp",
        "public_path": f"/blog/{slug}.html",
        "published": "2026-01-15",
        "authors": [],
        "blocks": list(BODY_BLOCKS),
    }


class RecordingRouter:
    """Routes nothing, but records which models' reads asked the router."""

    models: list[str] = []

    def db_for_read(self, model: type[Any], **hints: Any) -> None:
        self.models.append(model.__name__)
        return None


class _RoutedAway(DatabaseError):
    """Stops the read once the router has chosen its alias."""


class AliasRecordingRouter(PrimaryReplicaRouter):
    """The production router, recording the alias it picks for article rows."""

    aliases: list[str] = []

    def db_for_read(self, model: type[Any], **hints: Any) -> str:
        alias = super().db_for_read(model, **hints)
        if model is SyncedDocument:
            self.aliases.append(alias)
            raise _RoutedAway(alias)
        return alias


@override_settings(
    DATABASES={
        "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        "replica": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
    },
    DATABASE_ROUTERS=["content.tests.test_article_faq.AliasRecordingRouter"],
)
class ArticleFaqProductionRoutingTests(SimpleTestCase):
    """The FAQ read under production's router, inside the request middleware."""

    def _alias_for_blog_get(self, cookies: dict[str, str]) -> list[str]:
        AliasRecordingRouter.aliases.clear()
        seen: list[str] = []

        def view(_request: Any) -> HttpResponse:
            self.assertIsNone(article_faq(ARTICLE_SLUG))
            seen.append(PrimaryReplicaRouter().db_for_read(object))
            return HttpResponse("ok")

        request = RequestFactory().get(f"/blog/{ARTICLE_SLUG}.html")
        request.COOKIES.update(cookies)
        ReadReplicaMiddleware(view)(request)
        return [*AliasRecordingRouter.aliases, *seen]

    def test_a_public_render_reads_the_faq_from_the_standby(self) -> None:
        self.assertEqual(self._alias_for_blog_get({}), ["replica", "replica"])

    def test_a_pinned_render_still_reads_the_faq_from_the_standby(self) -> None:
        # A read-your-own-writes pin (the replica has not replayed the
        # visitor's write) moves the request's other reads to the primary;
        # the FAQ row is never the visitor's own write, so it stays local.
        self.assertEqual(
            self._alias_for_blog_get({READ_YOUR_OWN_WRITES_COOKIE: "1"}),
            ["replica", "default"],
        )


class ArticleFaqReadTests(TestCase):
    def test_a_row_that_names_a_faq_renders_its_questions_in_order(self) -> None:
        _publish_article()

        faq = article_faq(ARTICLE_SLUG)

        assert faq is not None
        self.assertEqual(faq.slug, ARTICLE_SLUG)
        self.assertEqual(faq.heading_id, FAQ_SECTION_ANCHOR)
        self.assertEqual(
            [question.question for question in faq.questions],
            [pair["question"] for pair in PAIRS],
        )

    def test_a_row_without_a_faq_has_none(self) -> None:
        _publish_article(faq=None)

        self.assertIsNone(article_faq(ARTICLE_SLUG))

    def test_an_article_no_row_publishes_has_none(self) -> None:
        self.assertIsNone(article_faq("an-article-nothing-published"))

    def test_an_unpublished_row_is_not_read(self) -> None:
        _publish_article(is_published=False)

        self.assertIsNone(article_faq(ARTICLE_SLUG))

    @override_settings(DATABASE_ROUTERS=["content.tests.test_article_faq.RecordingRouter"])
    def test_the_read_goes_through_the_router_not_the_primary(self) -> None:
        # Production's router sends a public GET's reads to the standby; a
        # hard-coded alias bypassed it and made every blog render one primary
        # round trip (intake 3503a4c2).
        _publish_article()
        RecordingRouter.models.clear()

        faq = article_faq(ARTICLE_SLUG)

        self.assertIsNotNone(faq)
        self.assertIn("SyncedDocument", RecordingRouter.models)

    def test_anchors_are_derived_from_the_question_and_are_unique(self) -> None:
        _publish_article()

        faq = article_faq(ARTICLE_SLUG)

        assert faq is not None
        anchors = [question.id for question in faq.questions]
        self.assertEqual(anchors, [faq_anchor_id(pair["question"]) for pair in PAIRS])
        self.assertEqual(len(set(anchors)), len(anchors))
        for anchor in anchors:
            self.assertTrue(anchor.startswith("faq-"))

    def test_two_questions_deriving_one_anchor_are_refused(self) -> None:
        """A colliding anchor would make one of the two deep links unreachable."""

        _publish_article(
            faq=(
                {"question": "Is it free?", "answer": "Yes."},
                {"question": "Is it free???", "answer": "Still yes."},
            )
        )

        with self.assertRaises(ArticleFaqError):
            article_faq(ARTICLE_SLUG)

    def test_a_pair_missing_its_question_or_answer_is_refused(self) -> None:
        for pairs in (
            ({"question": "  ", "answer": "Yes."},),
            ({"question": "Is it free?", "answer": ""},),
            ({"question": "Is it free?"},),
            (),
        ):
            with self.subTest(pairs=pairs):
                _publish_article(faq=pairs)
                with self.assertRaises(ArticleFaqError):
                    article_faq(ARTICLE_SLUG)


class ArticleFaqAnswerTests(SimpleTestCase):
    def test_an_answer_renders_from_markdown_and_keeps_its_emphasis(self) -> None:
        html = render_article_faq_answer("Cohorts start in **June**.")

        self.assertIn("<strong>June</strong>", html)

    def test_a_legacy_slack_address_becomes_this_site_s_slack_page(self) -> None:
        html = render_article_faq_answer("Ask in [Slack](https://datatalks.club/slack.html#llm).")

        self.assertIn('href="/slack#llm"', html)
        self.assertNotIn("slack.html", html)

    def test_answer_text_is_the_rendered_answer_without_its_markup(self) -> None:
        html = render_article_faq_answer("Cohorts start in **June**.")

        self.assertEqual(article_faq_answer_text(html), "Cohorts start in June.")


class ArticleFaqCompositionTests(TestCase):
    def test_an_article_with_a_faq_renders_it_after_the_whole_body(self) -> None:
        _publish_article()
        faq = article_faq(ARTICLE_SLUG)
        assert faq is not None

        view = article_view(_record(), {}, faq)

        self.assertEqual(view.sections, prose_sections(list(BODY_BLOCKS)))
        self.assertEqual(len(view.faq), len(PAIRS))

    def test_an_article_without_a_faq_renders_no_faq_region(self) -> None:
        view = article_view(_record(), {})

        self.assertEqual(view.faq, ())
        self.assertEqual(view.sections, prose_sections(list(BODY_BLOCKS)))


class ArticleFaqPositionTests(TestCase):
    def test_a_marked_body_is_split_at_the_marker(self) -> None:
        _publish_article(blocks=MARKED_BODY_BLOCKS)
        faq = article_faq(ARTICLE_SLUG)
        record = {**_record(), "blocks": list(MARKED_BODY_BLOCKS)}

        view = article_view(record, {}, faq)

        self.assertEqual(view.sections, prose_sections(list(MARKED_BODY_BLOCKS[:3])))
        self.assertEqual(view.sections[-1].text, "FAQs")
        self.assertEqual(view.sections_after_faq, prose_sections(list(MARKED_BODY_BLOCKS[4:])))

    def test_an_unmarked_body_keeps_the_faq_after_the_whole_body(self) -> None:
        view = article_view(_record(), {}, None)

        self.assertEqual(view.sections_after_faq, ())

    def test_the_page_draws_the_faq_between_its_heading_and_the_closing_note(self) -> None:
        _publish_article(blocks=MARKED_BODY_BLOCKS)

        body = self.client.get(ARTICLE_PATH).content.decode()

        heading = body.index('id="faqs"')
        panel = body.index('class="faq article-faq')
        note = body.index("A closing note.")
        self.assertLess(heading, panel)
        self.assertLess(panel, note)


class ArticleSponsorTests(TestCase):
    def test_a_sponsored_article_discloses_its_sponsor_above_the_body(self) -> None:
        _publish_article(sponsor={"name": "Arize", "url": "https://arize.com/"})

        body = self.client.get(ARTICLE_PATH).content.decode()

        disclosure = " ".join(body[body.index("This post is sponsored by") :].split())
        self.assertTrue(
            disclosure.startswith(
                'This post is sponsored by <a href="https://arize.com/" rel="sponsored noopener">'
                "Arize</a>. We thank the Arize team for their ongoing support of the community."
            )
        )
        self.assertEqual(body.count("This post is sponsored by"), 1)
        self.assertLess(body.index("article-sponsor"), body.index("A short course body."))

    def test_an_unsponsored_article_draws_no_disclosure(self) -> None:
        _publish_article()

        body = self.client.get(ARTICLE_PATH).content.decode()

        self.assertNotIn("This post is sponsored by", body)


class ArticleFaqPageRenderTests(TestCase):
    """The rendered page: no bare "#" permalink, but the anchor still works.

    The owner asked for the visible "#" permalink mark after each answer to
    go away (it read as unlabelled clutter).  The FAQ item already carries
    the question's id, so the deep link a shared `#faq-…` URL relies
    on keeps working without that extra anchor.
    """

    def test_the_answer_carries_no_bare_hash_permalink(self) -> None:
        _publish_article()

        body = self.client.get(ARTICLE_PATH).content.decode()

        self.assertNotIn('class="faq-list-permalink"', body)

    def test_the_question_s_own_id_still_anchors_the_item(self) -> None:
        _publish_article()
        faq = article_faq(ARTICLE_SLUG)
        assert faq is not None

        body = self.client.get(ARTICLE_PATH).content.decode()

        for question in faq.questions:
            self.assertIn(f'<details class="faq-list-item" id="{question.id}">', body)


def _faq_pages(body: str) -> list[dict]:
    documents = [
        json.loads(match)
        for match in re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.S)
    ]
    return [document for document in documents if document.get("@type") == "FAQPage"]


class ArticleFaqStructuredDataTests(TestCase):
    """The FAQ block publishes the FAQPage from the questions it draws."""

    def test_the_section_publishes_one_faqpage_of_its_own_questions(self) -> None:
        _publish_article()
        faq = article_faq(ARTICLE_SLUG)
        assert faq is not None

        nodes = _faq_pages(self.client.get(ARTICLE_PATH).content.decode())

        self.assertEqual(len(nodes), 1)
        node = nodes[0]
        canonical = f"https://datatalks.club{ARTICLE_PATH}"
        self.assertEqual(node["url"], canonical)
        self.assertEqual(
            [entry["name"] for entry in node["mainEntity"]],
            [pair["question"] for pair in PAIRS],
        )
        for entry, question in zip(node["mainEntity"], faq.questions, strict=True):
            self.assertEqual(entry["url"], f"{canonical}#{question.id}")
            self.assertEqual(entry["acceptedAnswer"]["text"], question.answer_text)
