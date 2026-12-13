from __future__ import annotations

import copy
import re
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils.html import escape

from content.faq_data import (
    FAQ_CONTENT_KIND,
    FAQ_COURSE_ORDER,
    FAQ_ENGINE_SOURCE_SLUG,
    _faq_course_markdown,
    _faq_synced_catalogue,
    _rendered_faq_module,
    _rendered_faq_sections,
    faq_course_for_family_slug,
    faq_courses,
    faq_module_path,
    faq_questions,
    render_faq_answer,
    rendered_faq_module,
    rendered_faq_preview_questions,
    rendered_faq_sections,
)
from content.models import SyncedDocument
from core.ttl_cache import clear_all_ttl_caches, invalidate_ttl_caches_for_model


def _stored_questions() -> dict[str, tuple[str, str]]:
    """Every published question's source path and answer, exactly as stored.

    Rendering is a read. This is what "the renderer did not edit its source"
    means now that the questions are database rows rather than a file whose
    bytes could be compared.
    """

    return {
        question["id"]: (question["source_path"], question["answer"])
        for course in faq_courses()
        for question in faq_questions(course)
    }


class FaqRoutesTests(TestCase):
    def test_projection_has_stable_unique_question_ids(self) -> None:
        courses = faq_courses()
        self.assertEqual(tuple(course["slug"] for course in courses), FAQ_COURSE_ORDER)
        questions = [question for course in courses for question in faq_questions(course)]
        self.assertEqual(len({question["id"] for question in questions}), len(questions))
        self.assertTrue(
            all(re.fullmatch(r"[A-Za-z0-9]{10}", question["id"]) for question in questions)
        )

    def test_faq_hub_lists_every_course(self) -> None:
        response = self.client.get("/faq/")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Location", response.headers)
        self.assertContains(response, '<link rel="canonical" href="https://datatalks.club/faq/">')
        self.assertContains(
            response, '<meta property="og:url" content="https://datatalks.club/faq/">'
        )
        for course in faq_courses():
            self.assertContains(response, escape(course["name"]))
            self.assertContains(response, f'href="{course["public_path"]}"')

    def test_course_faq_homes_list_modules_with_canonical_and_breadcrumb_json_ld(self) -> None:
        for course in faq_courses():
            with self.subTest(course=course["slug"]):
                response = self.client.get(course["public_path"])
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self.assertContains(
                    response,
                    f'<link rel="canonical" href="https://datatalks.club{course["public_path"]}">',
                )
                self.assertContains(
                    response,
                    f'<meta property="og:url" content="https://datatalks.club{course["public_path"]}">',
                )
                self.assertContains(response, '"@type": "BreadcrumbList"')
                self.assertNotContains(response, '"@type": "FAQPage"')
                self.assertContains(response, 'id="course-faq-query"')
                for section in course["sections"]:
                    self.assertContains(response, f'href="{section["path"]}"')
                    self.assertContains(response, escape(section["name"]))
                # No question is drawn on the home: each keeps its own module page.
                for question in faq_questions(course):
                    self.assertNotIn(f'id="{question["id"]}"', body)
                self.assertEqual(self.client.head(course["public_path"]).status_code, 200)
                self.assertEqual(self.client.post(course["public_path"]).status_code, 405)

    def test_course_faq_modules_render_every_question_with_canonical_and_faq_json_ld(
        self,
    ) -> None:
        for course in faq_courses():
            for section in course["sections"]:
                with self.subTest(course=course["slug"], section=section["id"]):
                    response = self.client.get(section["path"])
                    self.assertEqual(response.status_code, 200)
                    body = response.content.decode()
                    self.assertContains(
                        response,
                        f'<link rel="canonical" href="https://datatalks.club{section["path"]}">',
                    )
                    self.assertContains(response, '"@type": "FAQPage"')
                    self.assertContains(response, '"@type": "BreadcrumbList"')
                    self.assertIn(f'id="section-{section["id"]}"', body)
                    self.assertNotIn("c8da1deea9e24945922702994de101dd90a5380a", body)
                    for question in section["questions"]:
                        self.assertIn(f'id="{question["id"]}"', body)
                        self.assertIn(escape(question["question"]), body)
                    self.assertEqual(self.client.head(section["path"]).status_code, 200)
                    self.assertEqual(self.client.post(section["path"]).status_code, 405)

    def test_course_faq_modules_link_to_their_siblings(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        sections = course["sections"]
        self.assertGreater(len(sections), 2)
        middle = self.client.get(sections[1]["path"])
        self.assertContains(middle, f'href="{sections[0]["path"]}"')
        self.assertContains(middle, f'href="{sections[2]["path"]}"')
        self.assertContains(middle, 'rel="prev"')
        self.assertContains(middle, 'rel="next"')
        first = self.client.get(sections[0]["path"])
        self.assertNotContains(first, 'rel="prev"')
        self.assertContains(first, 'rel="next"')
        last = self.client.get(sections[-1]["path"])
        self.assertContains(last, 'rel="prev"')
        self.assertNotContains(last, 'rel="next"')

    def test_course_faq_header_links_the_course_name_to_its_family_page(self) -> None:
        # A reader who wants dates, syllabus or registration leaves the FAQ
        # through the course name, which leads to the family page (the page
        # that owns them, never a noindex cohort page).
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        family_path = course["public_path"].removesuffix("/faq")
        course_link = f'<a href="{family_path}">{course["name"]}</a>'

        home = self.client.get(course["public_path"])
        self.assertContains(home, f"{course_link} learners.")
        module = self.client.get(course["sections"][0]["path"])
        self.assertContains(module, f"{course_link} FAQ.")

    def test_legacy_course_urls_redirect_permanently_to_the_faq_home(self) -> None:
        for course in faq_courses():
            with self.subTest(course=course["slug"]):
                legacy = f"/faq/{course['slug']}.html"
                response = self.client.get(legacy, follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], course["public_path"])
                head = self.client.head(legacy, follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head.headers["Location"], course["public_path"])
                self.assertEqual(self.client.post(legacy).status_code, 405)
                queried = self.client.get(f"{legacy}?utm_source=audit", follow=False)
                self.assertEqual(queried.status_code, 301)
                self.assertEqual(
                    queried.headers["Location"], f"{course['public_path']}?utm_source=audit"
                )
                followed = self.client.get(legacy, follow=True)
                self.assertEqual(followed.status_code, 200)
                self.assertEqual(followed.redirect_chain, [(course["public_path"], 301)])
                # The slash spelling of the retired address redirects the same way.
                slashed = self.client.get(f"/faq/{course['slug']}/", follow=False)
                self.assertEqual(slashed.status_code, 301)
                self.assertEqual(slashed.headers["Location"], course["public_path"])

    def test_course_faq_slash_variants_redirect_to_the_canonical(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        module_path = faq_module_path(course["slug"], course["sections"][0]["id"])
        query = "utm_source=audit&q=codespaces"
        for source, target in (
            (f"{course['public_path']}/", course["public_path"]),
            (f"{module_path}/", module_path),
        ):
            with self.subTest(source=source):
                response = self.client.get(f"{source}?{query}", follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], f"{target}?{query}")
                self.assertEqual(response.headers["Cache-Control"], "public, max-age=300")
                head = self.client.head(f"{source}?{query}", follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head.headers["Location"], f"{target}?{query}")
                self.assertEqual(head.content, b"")
                self.assertEqual(self.client.post(source).status_code, 405)

    def test_course_faq_search_returns_result_links_and_marks_results_noindex(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        response = self.client.get(f"{course['public_path']}?q=codespaces")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<meta name="robots" content="noindex, follow">')
        target = next(
            question for question in faq_questions(course) if question["id"] == "aa310de435"
        )
        self.assertContains(response, f'href="{target["path"]}"')
        # The plain home is indexable and lists the modules instead.
        home = self.client.get(course["public_path"])
        self.assertEqual(home.status_code, 200)
        self.assertNotContains(home, '<meta name="robots"')
        for section in course["sections"]:
            self.assertContains(home, f'href="{section["path"]}"')
        # A query with no hits is still a 200 with the modules to fall back on.
        empty = self.client.get(f"{course['public_path']}?q=zzzznoresult")
        self.assertEqual(empty.status_code, 200)
        self.assertContains(empty, "No results")
        self.assertContains(empty, '<meta name="robots" content="noindex, follow">')

    def test_course_json_feeds_match_the_legacy_schema(self) -> None:
        courses_response = self.client.get("/faq/json/courses.json")
        self.assertEqual(courses_response.status_code, 200)
        self.assertEqual(courses_response.headers["Content-Type"], "application/json")
        courses_payload = courses_response.json()
        self.assertEqual(
            courses_payload,
            [
                {
                    "course": course["slug"],
                    "course_name": course["name"],
                    "path": f"/json/{course['slug']}.json",
                    "questions_count": course["question_count"],
                }
                for course in faq_courses()
            ],
        )
        for course in faq_courses():
            with self.subTest(course=course["slug"]):
                response = self.client.get(f"/faq/json/{course['slug']}.json")
                self.assertEqual(response.status_code, 200)
                payload = response.json()
                self.assertEqual(len(payload), course["question_count"])
                self.assertEqual(set(payload[0]), {"id", "course", "section", "question", "answer"})
                expected = [
                    {
                        "id": question["id"],
                        "course": question["course"],
                        "section": question["section"],
                        "question": question["question"],
                        "answer": question["answer"],
                    }
                    for question in faq_questions(course)
                ]
                self.assertEqual(payload, expected)

    def test_literal_template_syntax_is_not_evaluated(self) -> None:
        course = next(
            course for course in faq_courses() if course["slug"] == "data-engineering-zoomcamp"
        )
        question = next(
            question for question in faq_questions(course) if question["id"] == "58586a16a6"
        )
        self.assertIn("{% macro", question["answer"])
        response = self.client.get(faq_module_path("data-engineering-zoomcamp", "templating"))
        body = response.content.decode()
        self.assertIn("{% macro", body)
        self.assertIn("{%- endmacro %}", body)

    def test_same_source_course_references_render_as_canonical_faq_permalinks(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        by_id = {question["id"]: question for question in faq_questions(course)}
        cases = (
            (
                "830f3d2018",
                "aa310de435",
                "026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md",
                "Can I run the course locally instead of Codespaces?",
            ),
            (
                "8e21752415",
                "152af39a53",
                "openai-error-ratelimiterror-error-code-429",
                "OpenAI: Error: RateLimitError: Error code: 429",
            ),
            (
                "d8b28c47a0",
                "649c280e6d",
                "../module-1-rag/023_649c280e6d_how-should-i-prepare-documents-for-rag.md",
                "How should I prepare documents for RAG?",
            ),
        )
        for source_id, target_id, reference, label in cases:
            with self.subTest(source_id=source_id):
                self.assertIn(f"]({reference})", by_id[source_id]["answer"])
                rendered = render_faq_answer(by_id[source_id])
                self.assertIn(
                    f'<a href="{by_id[target_id]["path"]}">{label}</a>',
                    rendered,
                )

    def test_faq_reference_rewrite_is_bounded_and_skips_non_question_links(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        question = next(
            question for question in faq_questions(course) if question["id"] == "830f3d2018"
        )
        other_course = next(
            course for course in faq_courses() if course["slug"] == "machine-learning-zoomcamp"
        )
        other_question = faq_questions(other_course)[0]
        answer = " ".join(
            (
                "[filename](026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md)",
                "[nested](../module-1-rag/023_649c280e6d_how-should-i-prepare-documents-for-rag.md)",
                "[slug](openai-error-ratelimiterror-error-code-429)",
                "[unknown](999_unknown.md)",
                "[cross-course](../machine-learning/"
                + other_question["source_path"].rsplit("/", 1)[-1]
                + ")",
                "[query](026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md?x=1)",
                "[fragment](026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md#other)",
                "[root](/026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md)",
                "[external](https://github.com/DataTalksClub/faq)",
                "`[code](026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md)`",
            )
        )
        rendered = render_faq_answer({**question, "answer": answer})
        module_path = faq_module_path("llm-zoomcamp", "cross-references")
        self.assertIn(f'href="{module_path}#aa310de435">filename</a>', rendered)
        self.assertIn(f'href="{module_path}#649c280e6d">nested</a>', rendered)
        self.assertIn(f'href="{module_path}#152af39a53">slug</a>', rendered)
        for reference in (
            "999_unknown.md",
            other_question["source_path"].rsplit("/", 1)[-1],
            "026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md?x=1",
            "026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md?",
            "026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md#other",
            "026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md#",
            "/026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md",
        ):
            self.assertIn(reference, rendered)
        self.assertIn('href="https://github.com/DataTalksClub/faq">external</a>', rendered)
        self.assertIn(
            "<code>[code](026_aa310de435_can-i-run-the-course-locally-instead-of-codespaces.md)</code>",
            rendered,
        )

    def test_workspace_slack_links_render_as_the_canonical_slack_page(self) -> None:
        """Both projected workspace links land on ``/slack``; other Slack hosts stay external."""

        cases = {
            "machine-learning-zoomcamp": ("https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA",),
            "llm-zoomcamp": ("https://datatalks-club.slack.com/archives/C0791HB4A58",),
        }
        seen = 0
        for course_slug, fragments in cases.items():
            course = next(course for course in faq_courses() if course["slug"] == course_slug)
            for question in faq_questions(course):
                if not any(fragment in question["answer"] for fragment in fragments):
                    continue
                seen += 1
                with self.subTest(course=course_slug, question=question["id"]):
                    rendered = render_faq_answer(question)
                    self.assertIn('href="/slack"', rendered)
                    self.assertNotIn("app.slack.com", rendered)
                    self.assertNotIn("datatalks-club.slack.com", rendered)
        self.assertEqual(seen, 2)

        ml_course = next(
            course for course in faq_courses() if course["slug"] == "machine-learning-zoomcamp"
        )
        help_question = next(
            question
            for question in faq_questions(ml_course)
            if "https://slack.com/help/" in question["answer"]
        )
        rendered = render_faq_answer(help_question)
        self.assertIn('href="https://slack.com/help/articles/205239967-Join-a-channel"', rendered)
        self.assertNotIn('href="/slack"', rendered)

    def test_faq_rendering_does_not_mutate_projection_or_question_source(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        question = next(
            question for question in faq_questions(course) if question["id"] == "830f3d2018"
        )
        stored = _stored_questions()
        source_path = question["source_path"]
        source_answer = question["answer"]

        render_faq_answer(question)

        self.assertEqual(_stored_questions(), stored)
        self.assertEqual(question["source_path"], source_path)
        self.assertEqual(question["answer"], source_answer)

    def test_referenced_image_assets_are_served_and_unknown_paths_are_not(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "mlops-zoomcamp")
        question = next(question for question in faq_questions(course) if question["images"])
        image = question["images"][0]
        response = self.client.get(image["public_path"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "image/png")
        page = self.client.get(question["path"].split("#")[0])
        self.assertContains(page, image["public_path"])
        self.assertEqual(
            self.client.get("/faq/images/mlops-zoomcamp/not-referenced.png").status_code,
            404,
        )
        self.assertEqual(
            self.client.get("/faq/assets/css/main.css")["Content-Type"],
            "text/css",
        )

    def test_legacy_image_tokens_are_removed_or_rendered_for_all_evidence_questions(self) -> None:
        evidence_ids = (
            "b4a5d32d6b",
            "c549d24645",
            "d01f2fb06b",
            "bcd4190972",
            "52d606a66e",
            "3b76daefb2",
            "f74891d445",
        )
        questions = {
            question["id"]: question
            for course in faq_courses()
            for question in faq_questions(course)
            if question["id"] in evidence_ids
        }
        self.assertEqual(set(questions), set(evidence_ids))
        for question_id in evidence_ids:
            with self.subTest(question_id=question_id):
                rendered = render_faq_answer(questions[question_id])
                self.assertNotIn("{IMAGE:", rendered)
                self.assertNotIn("<>", rendered)
                self.assertNotIn("![](", rendered)
        rendered = render_faq_answer(questions["f74891d445"])
        self.assertEqual(
            rendered.count('<img src="/faq/images/mlops-zoomcamp/image_09b2050c.png"'), 1
        )
        self.assertIn('alt="image #1" loading="lazy"', rendered)

    def test_image_token_forms_render_once_and_unknown_nested_wrappers_are_removed(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "mlops-zoomcamp")
        source_question = next(
            question for question in faq_questions(course) if question["id"] == "f74891d445"
        )
        image = source_question["images"][0]
        answer = "\n".join(
            (
                "before {IMAGE:image_1}",
                "<{IMAGE:image_1}>",
                "<>{IMAGE:image_1}",
                "![legacy label](<{IMAGE:image_1}>)",
                "after <{IMAGE:image_1}>",
                "![missing](<{IMAGE:missing}>)",
                "tail {IMAGE:missing}",
            )
        )
        rendered = render_faq_answer(
            {
                **source_question,
                "answer": answer,
                "images": [image],
            }
        )
        self.assertEqual(
            rendered.count('<img src="/faq/images/mlops-zoomcamp/image_09b2050c.png"'), 5
        )
        self.assertNotIn("missing", rendered)
        self.assertNotIn("{IMAGE:", rendered)
        self.assertNotIn("![](", rendered)
        self.assertNotIn("<>", rendered)

    def test_image_tokens_respect_markdown_code_and_ordinary_images(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "mlops-zoomcamp")
        source_question = next(
            question for question in faq_questions(course) if question["id"] == "f74891d445"
        )
        answer = (
            "![ordinary](/faq/images/mlops-zoomcamp/image_09b2050c.png)\n\n"
            "`<{IMAGE:image_1}>`\n\n"
            "```text\n<{IMAGE:image_1}>\n```\n\n"
            "visible {IMAGE:image_1}"
        )
        rendered = render_faq_answer(
            {
                **source_question,
                "answer": answer,
                "images": source_question["images"],
            }
        )
        self.assertEqual(rendered.count('src="/faq/images/mlops-zoomcamp/image_09b2050c.png"'), 2)
        self.assertIn("&lt;{IMAGE:image_1}&gt;", rendered)
        self.assertIn('<pre><code class="language-text">&lt;{IMAGE:image_1}&gt;', rendered)
        self.assertNotIn("visible {IMAGE:image_1}", rendered)

    def test_image_token_resolution_rejects_missing_or_untrusted_declared_assets(self) -> None:
        course = next(course for course in faq_courses() if course["slug"] == "mlops-zoomcamp")
        source_question = next(
            question for question in faq_questions(course) if question["id"] == "f74891d445"
        )
        answer = "before {IMAGE:missing} ![bad](<{IMAGE:missing}>) after {IMAGE:unsafe}"
        rendered = render_faq_answer(
            {
                **source_question,
                "answer": answer,
                "images": [
                    {
                        "id": "missing",
                        "description": "missing",
                        "public_path": "/faq/images/mlops-zoomcamp/nope.png",
                    },
                    {
                        "id": "unsafe",
                        "description": "unsafe",
                        "public_path": "https://example.com/a.png",
                    },
                ],
            }
        )
        self.assertEqual(rendered, "<p>before   after</p>\n")
        self.assertNotIn("src=", rendered)
        self.assertNotIn("nope.png", rendered)
        self.assertNotIn("example.com", rendered)

    def test_faq_rendering_keeps_the_stored_questions_and_feeds_identical(self) -> None:
        stored = _stored_questions()
        feed_bytes = {
            course["slug"]: self.client.get(f"/faq/json/{course['slug']}.json").content
            for course in faq_courses()
        }
        for course in faq_courses():
            for question in faq_questions(course):
                render_faq_answer(question)
        self.assertEqual(_stored_questions(), stored)
        for slug, before in feed_bytes.items():
            with self.subTest(course=slug):
                self.assertEqual(self.client.get(f"/faq/json/{slug}.json").content, before)

    def test_unknown_faq_records_are_404(self) -> None:
        llm = next(course for course in faq_courses() if course["slug"] == "llm-zoomcamp")
        for path in (
            "/faq/missing-course.html",
            "/faq/missing-course/",
            "/faq/json/missing-course.json",
            "/faq/images/missing-course/asset.png",
            "/faq/assets/missing-course/asset.png",
            "/courses/missing-course/faq",
            f"{llm['public_path']}/missing-section",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_family_slug_resolves_to_its_faq_document(self) -> None:
        # A family whose slug already names its FAQ document directly.
        direct = faq_course_for_family_slug("llm-zoomcamp")
        self.assertIsNotNone(direct)
        assert direct is not None
        self.assertEqual(direct["slug"], "llm-zoomcamp")

        # The abbreviated family slugs this course's own family record uses,
        # matched to the FAQ document their repository's questions live under.
        for family_slug, faq_slug in (
            ("de-zoomcamp", "data-engineering-zoomcamp"),
            ("ml-zoomcamp", "machine-learning-zoomcamp"),
            ("sma-zoomcamp", "stock-markets-analytics-zoomcamp"),
        ):
            with self.subTest(family_slug=family_slug):
                course = faq_course_for_family_slug(family_slug)
                self.assertIsNotNone(course)
                assert course is not None
                self.assertEqual(course["slug"], faq_slug)

        self.assertIsNone(faq_course_for_family_slug("no-such-family"))


class FaqPreRenderCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        clear_all_ttl_caches()
        _faq_synced_catalogue.cache_clear()
        _rendered_faq_sections.cache_clear()
        _rendered_faq_module.cache_clear()
        _faq_course_markdown.cache_clear()
        cache.clear()
        self.addCleanup(clear_all_ttl_caches)
        self.addCleanup(_faq_synced_catalogue.cache_clear)
        self.addCleanup(_rendered_faq_sections.cache_clear)
        self.addCleanup(_rendered_faq_module.cache_clear)
        self.addCleanup(_faq_course_markdown.cache_clear)
        self.addCleanup(cache.clear)

    def test_module_page_reuses_prerendered_html_without_reparsing_markdown(self) -> None:
        slug = "data-engineering-zoomcamp"
        module = rendered_faq_module(slug, "templating")
        self.assertIsNotNone(module)
        assert module is not None
        path = module["path"]
        self.assertTrue(module["questions"])
        first_question = module["questions"][0]
        self.assertIn("answer_html", first_question)
        self.assertIn("answer_text", first_question)
        self.assertTrue(first_question["answer_html"])
        self.assertTrue(first_question["answer_text"])

        with patch("content.faq_data.render_faq_answer", side_effect=AssertionError("re-parsed")):
            second_module = rendered_faq_module(slug, "templating")
            response = self.client.get(path)

        self.assertEqual(response.status_code, 200)
        self.assertIs(module, second_module)
        self.assertContains(response, first_question["answer_html"], html=False)

    def test_cache_invalidates_when_faq_sync_stamp_changes(self) -> None:
        slug = "data-engineering-zoomcamp"
        before_sections = rendered_faq_sections(slug)
        section_id = before_sections[0]["id"]
        path = faq_module_path(slug, section_id)

        # Warm full sections, the module, the preview, and the rendered page
        # at the initial stamp.
        before_module = rendered_faq_module(slug, section_id)
        before_preview = rendered_faq_preview_questions(slug, 2)
        before_response = self.client.get(path)
        self.assertEqual(before_response.status_code, 200)
        self.assertTrue(before_sections)
        self.assertIsNotNone(before_module)
        self.assertTrue(before_preview)
        self.assertNotIn(
            "Updated synced FAQ marker", before_sections[0]["questions"][0]["answer_html"]
        )

        row = SyncedDocument.objects.get(
            source__slug=FAQ_ENGINE_SOURCE_SLUG,
            content_kind=FAQ_CONTENT_KIND,
            stable_key=slug,
            is_published=True,
        )
        updated_record = copy.deepcopy(row.record)
        updated_record["sections"][0]["questions"][0]["body"] = (
            "Updated synced FAQ marker with **bold** detail."
        )
        # Save through the ORM (firing post_save) and advance updated_at
        # explicitly so the sync stamp always moves even within the same clock
        # tick, then clear the per-process TTL stamp guard for the direct
        # .update() bump.
        row.record = updated_record
        row.save(update_fields=["record", "updated_at"])
        SyncedDocument.objects.filter(pk=row.pk).update(
            updated_at=row.updated_at + timedelta(seconds=5),
        )
        invalidate_ttl_caches_for_model(SyncedDocument)

        after_sections = rendered_faq_sections(slug)
        after_module = rendered_faq_module(slug, section_id)
        after_preview = rendered_faq_preview_questions(slug, 2)
        response = self.client.get(path)

        self.assertIsNotNone(after_module)
        assert after_module is not None
        self.assertEqual(response.status_code, 200)
        self.assertIn(
            "Updated synced FAQ marker with <strong>bold</strong> detail.",
            after_sections[0]["questions"][0]["answer_html"],
        )
        self.assertIn(
            "Updated synced FAQ marker with bold detail.",
            after_sections[0]["questions"][0]["answer_text"],
        )
        self.assertIn(
            "Updated synced FAQ marker with <strong>bold</strong> detail.",
            after_module["questions"][0]["answer_html"],
        )
        self.assertIn(
            "Updated synced FAQ marker with <strong>bold</strong> detail.",
            after_preview[0][0]["answer_html"],
        )
        self.assertContains(
            response,
            "Updated synced FAQ marker with <strong>bold</strong> detail.",
        )

    def test_rendered_module_covers_one_section_and_misses_unknown_records(self) -> None:
        module = rendered_faq_module("llm-zoomcamp", "cross-references")
        self.assertIsNotNone(module)
        assert module is not None
        self.assertEqual(module["path"], faq_module_path("llm-zoomcamp", "cross-references"))
        self.assertEqual(module["question_count"], len(module["questions"]))
        self.assertEqual(
            [question["id"] for question in module["questions"]],
            ["aa310de435", "152af39a53", "649c280e6d", "830f3d2018", "8e21752415", "d8b28c47a0"],
        )
        for question in module["questions"]:
            self.assertEqual(question["path"], f"{module['path']}#{question['id']}")
        self.assertIsNone(rendered_faq_module("llm-zoomcamp", "no-such-section"))
        self.assertIsNone(rendered_faq_module("no-such-course", "cross-references"))

    def test_warm_request_hits_local_cache_within_tight_query_budget(self) -> None:
        path = faq_module_path("data-engineering-zoomcamp", "templating")

        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)

        with (
            patch("content.faq_data.render_faq_answer", side_effect=AssertionError("re-parsed")),
            CaptureQueriesContext(connection) as queries,
        ):
            second = self.client.get(path)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.content, first.content)
        self.assertLessEqual(
            len(queries),
            4,
            f"Warm FAQ render ran {len(queries)} SQL queries: {[q['sql'] for q in queries]}",
        )

    def test_module_page_shares_prerendered_html_across_process_restarts_and_prefetches_stamps(
        self,
    ) -> None:
        from core.ttl_cache import prefetch_shared_entries

        self.assertEqual(_rendered_faq_module.cache_info().maxsize, 256)
        slug = "data-engineering-zoomcamp"
        path = faq_module_path(slug, "templating")

        with patch("core.ttl_cache.prefetch_shared_entries", wraps=prefetch_shared_entries) as spy:
            first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertTrue(spy.called)

        # Simulate a cold worker restart: drop process-local LRU/TTL caches,
        # leaving SharedTTLCache in the shared cache backend.
        from content.tests.test_public_page_query_budgets import _drop_process_caches

        _drop_process_caches()
        _faq_synced_catalogue.cache_clear()
        _rendered_faq_sections.cache_clear()
        _rendered_faq_module.cache_clear()
        _faq_course_markdown.cache_clear()

        with (
            patch(
                "content.faq_data._build_rendered_faq_module",
                side_effect=AssertionError("rebuilt module on SharedTTLCache hit"),
            ),
            patch("content.faq_data.render_faq_answer", side_effect=AssertionError("re-parsed")),
        ):
            second = self.client.get(path)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.content, first.content)
