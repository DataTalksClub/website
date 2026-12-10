"""Module numbers, module titles, the extras heading and the lesson page head.

ML Zoomcamp has no ``07-`` module folder (week 7 is the midterm), so the rail
that counted modules called ``08-deep-learning`` module 7 while its homework
("Homework 8") and the FAQ call it module 8.  MLOps titles its modules
"Module 1: Introduction" where ML has no prefix.  A lesson page repeated its
``h1`` as the body's first ``h2``, shared its module's ``<title>`` shape and
described itself as "<Lesson>, part of <Module> in the current ...".
"""

from __future__ import annotations

from types import SimpleNamespace

from django.test import SimpleTestCase
from django.urls import reverse

from courses.course_page_content import family_syllabus_rows
from courses.models import SharedLesson, SharedModule
from courses.services.lesson_page_meta import (
    lesson_body_html,
    lesson_description,
    lesson_document_title,
)
from courses.services.module_numbering import module_display_title, module_number
from courses.services.module_syllabus import ModuleSyllabus
from courses.templatetags.course_rail import module_number_filter, module_title_filter
from courses.tests.test_shared_course_routes import SharedWorldTestCase, provenance

LINK = [{"title": "Notes", "url": "https://example.com/notes"}]


class ModuleNumberingTests(SimpleTestCase):
    def test_number_comes_from_the_slug_prefix(self) -> None:
        self.assertEqual(module_number("08-deep-learning", 7), 8)
        self.assertEqual(module_number("01-intro"), 1)
        self.assertEqual(module_number("10-kubernetes", 9), 10)

    def test_slug_without_a_prefix_falls_back(self) -> None:
        self.assertEqual(module_number("intro", 3), 3)
        self.assertIsNone(module_number("intro"))
        self.assertEqual(module_number("2024-cohort", 2), 2)

    def test_shared_module_number_property(self) -> None:
        self.assertEqual(SharedModule(slug="08-deep-learning", position=6).number, 8)
        self.assertEqual(SharedModule(slug="capstone", position=6).number, 7)

    def test_display_title_drops_a_module_prefix_only(self) -> None:
        self.assertEqual(module_display_title("Module 1: Introduction"), "Introduction")
        self.assertEqual(module_display_title("module 12 - Serving"), "Serving")
        self.assertEqual(
            module_display_title("Introduction to Machine Learning"),
            "Introduction to Machine Learning",
        )
        self.assertEqual(module_display_title("Module 1:"), "Module 1:")
        self.assertEqual(SharedModule(title="Module 2: Tracking").display_title, "Tracking")

    def test_template_filters_follow_the_same_rule(self) -> None:
        self.assertEqual(module_number_filter("08-deep-learning", 7), 8)
        self.assertEqual(module_title_filter("Module 3: Orchestration"), "Orchestration")

    def test_family_syllabus_index_uses_the_module_number(self) -> None:
        units = [
            SharedModule(slug="06-trees", title="Trees", position=5),
            SharedModule(slug="08-deep-learning", title="Deep Learning", position=6),
        ]

        rows = family_syllabus_rows(units)

        self.assertEqual([row.index for row in rows], ["06", "08"])

    def test_family_syllabus_index_of_other_units_counts_in_order(self) -> None:
        units = [SimpleNamespace(title="Homework 1: Intro", slug="hw1", summary="")]

        self.assertEqual(family_syllabus_rows(units)[0].index, "01")


class ExtrasHeadingTests(SimpleTestCase):
    def test_heading_names_only_what_the_module_has(self) -> None:
        self.assertEqual(ModuleSyllabus(notes=LINK).extras_heading, "")
        self.assertFalse(ModuleSyllabus(notes=LINK).has_extras)
        self.assertEqual(ModuleSyllabus(code_url="https://x").extras_heading, "Code")
        self.assertEqual(
            ModuleSyllabus(recordings=LINK, code_url="https://x").extras_heading,
            "Recordings and code",
        )
        self.assertEqual(
            ModuleSyllabus(recordings=LINK, further=LINK, code_url="https://x").extras_heading,
            "Recordings, further reading and code",
        )
        self.assertEqual(ModuleSyllabus().extras_heading, "")


class LessonMetaTests(SimpleTestCase):
    def test_opening_heading_that_repeats_the_title_is_dropped(self) -> None:
        html = "<h2>Introduction to Machine Learning</h2>\n<p>Body.</p>"

        self.assertEqual(lesson_body_html(html, "Introduction to Machine Learning"), "<p>Body.</p>")
        self.assertEqual(lesson_body_html("<h1>1.1 Setup</h1><p>x</p>", "Setup"), "<p>x</p>")

    def test_a_different_opening_heading_stays(self) -> None:
        html = "<h2>The problem</h2><p>Body.</p>"

        self.assertEqual(lesson_body_html(html, "Introduction"), html)
        self.assertEqual(
            lesson_body_html("<p>a</p><h2>Intro</h2>", "Intro"), "<p>a</p><h2>Intro</h2>"
        )

    def test_legacy_notes_sections_are_stripped(self) -> None:
        html = (
            "<h2>What's next</h2><p>Stay tuned.</p>"
            "<h2>Notes</h2><hr><h3>Summary</h3><p>Old student notes.</p>"
        )
        self.assertEqual(
            lesson_body_html(html, "Summary"), "<h2>What's next</h2><p>Stay tuned.</p>"
        )

        with_following = (
            "<p>Intro.</p><h2>Community notes</h2><ul><li>Link</li></ul>"
            "<h2>Exercises</h2><p>Do 1.</p>"
        )
        self.assertEqual(
            lesson_body_html(with_following, "Intro"),
            "<p>Intro.</p><h2>Exercises</h2><p>Do 1.</p>",
        )

    def test_description_is_the_first_real_paragraph_cut_near_155(self) -> None:
        long_text = "In this first lesson we introduce machine learning " * 6
        html = (
            '<h2>Intro</h2><p><img src="x.png" alt=""></p>'
            f"<p>{long_text}</p><p>Second paragraph.</p>"
        )

        description = lesson_description(html)

        self.assertTrue(description.startswith("In this first lesson"))
        self.assertLessEqual(len(description), 155)
        self.assertTrue(description.endswith("…"))

    def test_short_paragraph_is_kept_whole_and_entities_are_plain(self) -> None:
        html = "<p>Cars &amp; prices: <a href='#'>a model</a> that predicts.</p>"

        self.assertEqual(lesson_description(html), "Cars & prices: a model that predicts.")

    def test_description_falls_back_when_there_is_no_paragraph(self) -> None:
        self.assertEqual(lesson_description("<h2>x</h2>", fallback="Summary"), "Summary")

    def test_document_title_names_lesson_module_and_short_course(self) -> None:
        course = SimpleNamespace(title="Machine Learning Zoomcamp", short_title="ML Zoomcamp")
        lesson = SimpleNamespace(title="What is ML")
        module = SimpleNamespace(title="Module 1: Introduction to Machine Learning")

        self.assertEqual(
            lesson_document_title(lesson, module, course),
            "What is ML — Introduction to Machine Learning · ML Zoomcamp",
        )

    def test_lesson_body_rewrites_managed_raster_images_to_responsive_webp(self) -> None:
        lesson_id = "5ea05b76-964e-4833-a595-b1a833dce6ca"
        checksum = "6" * 64
        html = (
            f'<p><img src="/course-assets/lessons/{lesson_id}/{checksum}/spam.jpg" '
            'alt="Spam diagram"></p>'
        )

        result = lesson_body_html(html, "ML vs Rules")

        self.assertIn(f'src="/images/_course/1200/{lesson_id}/{checksum}/spam.jpg.webp"', result)
        self.assertIn(f"/images/_course/480/{lesson_id}/{checksum}/spam.jpg.webp 480w", result)
        self.assertIn(f"/images/_course/800/{lesson_id}/{checksum}/spam.jpg.webp 800w", result)
        self.assertIn(f"/images/_course/1200/{lesson_id}/{checksum}/spam.jpg.webp 1200w", result)
        self.assertIn(f"/images/_course/1600/{lesson_id}/{checksum}/spam.jpg.webp 1600w", result)
        self.assertIn('sizes="(max-width: 768px) calc(100vw - 2rem), 768px"', result)
        self.assertIn('loading="lazy"', result)
        self.assertIn('decoding="async"', result)

    def test_lesson_body_keeps_svg_src_but_adds_lazy_and_async(self) -> None:
        lesson_id = "5ea05b76-964e-4833-a595-b1a833dce6ca"
        checksum = "7" * 64
        src = f"/course-assets/lessons/{lesson_id}/{checksum}/flow.svg"
        html = f'<p><img src="{src}" alt="Flow"></p>'

        result = lesson_body_html(html, "ML vs Rules")

        self.assertIn(f'src="{src}"', result)
        self.assertNotIn("srcset=", result)
        self.assertIn('loading="lazy"', result)
        self.assertIn('decoding="async"', result)


class SharedPagesNumberingTests(SharedWorldTestCase):
    """The rail and module page number modules by slug; the lesson page head is its own."""

    def setUp(self) -> None:
        super().setUp()
        self.course.seo_heading = "LLM Zoomcamp 2026"
        self.course.save(update_fields=["seo_heading"])
        self.module_3 = SharedModule.objects.create(
            curriculum=self.shared,
            position=1,
            slug="03-deep-learning",
            title="Module 3: Deep Learning",
            community_notes=LINK,
            **provenance("24444444-4444-4444-8444-444444444444", "03-deep-learning/module.yaml"),
        )
        SharedLesson.objects.create(
            module=self.module_3,
            position=0,
            slug="01-cnn",
            title="CNN",
            **provenance("37777777-7777-4777-8777-777777777777", "03-deep-learning/01.md"),
        )
        self.lesson.rendered_html = (
            "<h2>Introduction</h2>\n<p>We build an agent that answers course questions "
            "from the FAQ.</p>\n<h2>Setup</h2>"
        )
        self.lesson.save(update_fields=["rendered_html"])

    def test_rail_and_module_page_use_the_slug_number(self) -> None:
        url = reverse("shared_module", args=[self.course.slug, self.module_3.slug])

        response = self.client.get(url)
        body = response.content.decode()

        self.assertEqual([item.number for item in response.context["rail"].modules], [1, 3])
        rail = body[body.index('data-testid="course-rail"') :]
        self.assertIn("Module 3 ·", rail)
        self.assertIn("Module 3 ·", body[: body.index('data-testid="course-rail"')])
        self.assertContains(response, '<h1 id="module-heading">Deep Learning</h1>', html=False)
        self.assertContains(response, "<title>Deep Learning — LLM Zoomcamp")
        self.assertNotContains(response, "Community notes")
        self.assertNotContains(response, "Recordings, code and notes")
        self.assertNotContains(response, 'data-testid="module-extras"')

    def test_continue_to_next_module_uses_the_next_rail_row(self) -> None:
        from django.contrib.auth import get_user_model

        from courses.models import SharedLessonReadState

        user = get_user_model().objects.create_user(username="numbering-learner")
        SharedLessonReadState.objects.create(user=user, shared_lesson=self.lesson)
        self.client.force_login(user)

        response = self.client.get(self.module_url())

        action = response.context["primary_action"]
        self.assertEqual(action["label"], "Continue to module 3")
        self.assertTrue(
            action["url"].startswith(
                reverse("shared_module", args=[self.course.slug, self.module_3.slug])
            )
        )

    def test_lesson_page_has_its_own_title_description_and_one_heading(self) -> None:
        response = self.client.get(self.lesson_url())

        self.assertContains(response, "<title>Introduction — Agentic RAG · LLM Zoomcamp</title>")
        self.assertContains(
            response,
            '<meta name="description" content="We build an agent that answers course '
            'questions from the FAQ.">',
        )
        self.assertNotContains(response, "<h2>Introduction</h2>")
        self.assertContains(response, "<h2>Setup</h2>")
        self.assertNotContains(response, "in the current LLM Zoomcamp curriculum")

    def test_module_overview_renders_intro_and_non_license_sections(self) -> None:
        self.module.overview_intro_markdown = (
            "In this module we build an agent. Start with [Intro](01-intro.md)."
        )
        self.module.overview_sections = [
            {"heading": "License", "markdown": "CC-BY 4.0 boilerplate."},
            {"heading": "Setup guides", "markdown": "- [Local setup](https://example.com/setup)"},
        ]
        self.module.save(update_fields=["overview_intro_markdown", "overview_sections"])

        response = self.client.get(self.module_url())

        self.assertContains(response, 'data-testid="module-build"')
        self.assertContains(response, "In this module we build an agent.")
        self.assertContains(response, f'href="{self.lesson_url()}"')
        self.assertContains(response, "Setup guides")
        self.assertNotContains(response, "CC-BY 4.0 boilerplate.")

    def test_lesson_page_renders_github_edit_pr_link(self) -> None:
        self.course.github_repo_url = "https://github.com/DataTalksClub/llm-zoomcamp"
        self.course.save(update_fields=["github_repo_url"])
        self.module.code_url = (
            "https://github.com/DataTalksClub/llm-zoomcamp/tree/master/01-agentic-rag"
        )
        self.module.save(update_fields=["code_url"])

        response = self.client.get(self.lesson_url())

        self.assertContains(response, 'data-testid="lesson-edit-pr"')
        self.assertContains(response, "Send a PR to update this lesson")
        self.assertContains(
            response,
            f'href="https://github.com/DataTalksClub/llm-zoomcamp/edit/master/{self.lesson.source_path}"',
        )


class LessonTitlesAreUniqueTests(SharedWorldTestCase):
    """Crawl, 9 Dec: "Summary — Machine Learning Zoomcamp" was the <title> of 16
    lesson pages, one per module.  The module in the title tells them apart."""

    def test_no_two_lesson_pages_of_a_course_share_a_title(self) -> None:
        import re

        modules = [self.module]
        for number, title in ((2, "Regression"), (3, "Classification")):
            modules.append(
                SharedModule.objects.create(
                    curriculum=self.shared,
                    position=number - 1,
                    slug=f"0{number}-module",
                    title=title,
                    **provenance(
                        f"2{number}{number}00000-0000-4000-8000-000000000000", f"0{number}/m.yaml"
                    ),
                )
            )
        lessons = []
        for index, module in enumerate(modules):
            for position, title in enumerate(("Summary", "Explore more"), start=5):
                lessons.append(
                    SharedLesson.objects.create(
                        module=module,
                        position=position,
                        slug=f"0{position}-{title.lower().replace(' ', '-')}",
                        title=title,
                        rendered_html=f"<p>{title} of module {index}.</p>",
                        **provenance(
                            f"3{index}{position}00000-0000-4000-8000-000000000000",
                            f"{module.slug}/{position}.md",
                        ),
                    )
                )

        titles = []
        for lesson in SharedLesson.objects.filter(module__curriculum=self.shared):
            url = reverse("shared_lesson", args=[self.course.slug, lesson.module.slug, lesson.slug])
            body = self.client.get(url).content.decode()
            match = re.search(r"<title>(.*?)</title>", body, re.DOTALL)
            assert match is not None, url
            titles.append(match.group(1).strip())

        self.assertEqual(len(titles), 7)
        self.assertEqual(len(set(titles)), len(titles), titles)
