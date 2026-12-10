"""Homework embedded in the cohort-free course content (Course.embedded_homework)."""

from __future__ import annotations

from datetime import timedelta

from community_base.homework_steps.models import HomeworkDraft
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from core.page_cache import reset_page_cache_state
from courses.models import (
    Cohort,
    CohortSharedModule,
    DeliveryMode,
    Enrollment,
    Homework,
    Question,
    Submission,
)
from courses.models.homework import Answer, HomeworkState
from courses.services.module_homework import (
    PUBLIC_QUESTION_FIELDS,
    public_questions,
    split_question_sections,
)
from courses.tests.test_shared_course_routes import SharedWorldTestCase

FREE_FORM_KEY = "SECRET-ANSWER-7731"
CHOICE_LABELS = ("Option alpha", "Option beta", "Option gamma")


class EmbeddedHomeworkTestCase(SharedWorldTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.course.embedded_homework = True
        self.course.save()
        self.homework.homework_url_field = False
        self.homework.time_spent_lectures_field = False
        self.homework.time_spent_homework_field = False
        self.homework.faq_contribution_field = False
        self.homework.learning_in_public_cap = 0
        self.homework.save()
        self.choice = Question.objects.create(
            homework=self.homework,
            text="Which option is the right one?",
            question_type="MC",
            possible_answers="\n".join(CHOICE_LABELS),
            correct_answer="2",
        )
        self.free_form = Question.objects.create(
            homework=self.homework,
            text="Type the magic value.",
            question_type="FF",
            answer_type="EXS",
            correct_answer=FREE_FORM_KEY,
        )
        users = get_user_model()
        self.learner = users.objects.create_user(
            username="embedded-learner", email="embedded-learner@example.invalid"
        )

    def homework_page(self) -> str:
        return reverse(
            "shared_module_homework",
            kwargs={"course_slug": self.course.slug, "module_slug": self.module.slug},
        )

    def cohort_homework_page(self, homework: Homework | None = None) -> str:
        homework = homework or self.homework
        return reverse(
            "cohort_homework",
            args=[self.course.slug, homework.course.identifier, homework.slug],
        )

    def save_url(self, key: str) -> str:
        return reverse(
            "embedded_homework_answer",
            kwargs={"homework_id": self.homework.pk, "question_key": key},
        )

    def key(self, question: Question) -> str:
        return question.source_question_id or f"q-{question.pk}"


class AnonymousModuleHomeworkTests(EmbeddedHomeworkTestCase):
    def test_anonymous_sees_questions_and_options_without_answers(self) -> None:
        response = self.client.get(self.homework_page())

        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("Which option is the right one?", content)
        self.assertIn("Type the magic value.", content)
        for label in CHOICE_LABELS:
            self.assertIn(label, content)
        self.assertNotIn(FREE_FORM_KEY, content)
        self.assertNotIn("Correct answer", content)
        self.assertNotIn('name="answer-', content)
        self.assertIn("Log in to submit", content)
        self.assertNotIn("noindex", content)
        self.assertIn(
            f'<link rel="canonical" href="https://datatalks.club{self.homework_page()}">', content
        )

    def test_public_serializer_never_loads_the_answer_key(self) -> None:
        self.assertNotIn("correct_answer", PUBLIC_QUESTION_FIELDS)
        self.assertNotIn("answer_envelope", PUBLIC_QUESTION_FIELDS)
        rows = public_questions(self.homework)
        self.assertEqual([row.text for row in rows], [self.choice.text, self.free_form.text])
        for row in rows:
            self.assertFalse(hasattr(row, "correct_answer"))
            self.assertNotIn(FREE_FORM_KEY, repr(row))

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_cached_public_page_carries_no_answer_key(self) -> None:
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        first = self.client.get(self.homework_page())
        second = self.client.get(self.homework_page())

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        for response in (first, second):
            content = response.content.decode()
            self.assertIn("Type the magic value.", content)
            self.assertNotIn(FREE_FORM_KEY, content)
            self.assertNotIn("Correct answer", content)

    def test_anonymous_autosave_is_refused(self) -> None:
        response = self.client.post(self.save_url(self.key(self.free_form)), {"answer": "x"})
        self.assertEqual(response.status_code, 401)

    def test_module_rail_and_module_page_link_the_module_homework_page(self) -> None:
        response = self.client.get(self.module_url())
        self.assertContains(response, self.homework_page())
        self.assertNotContains(response, self.cohort_homework_page())

    def test_sitemap_lists_module_homework_with_lastmod(self) -> None:
        response = self.client.get("/sitemaps/courses.xml")
        content = response.content.decode()
        lastmod = self.shared.updated_at.date().isoformat()
        self.assertIn(
            f"<loc>https://datatalks.club{self.homework_page()}</loc><lastmod>{lastmod}</lastmod>",
            content,
        )

    def test_newest_cohort_homework_wins_and_rollover_switches(self) -> None:
        next_cohort = Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-2027",
            title="LLM Zoomcamp 2027",
            description="live",
            identifier="2027",
            year=2028,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.LIVE,
        )
        next_homework = Homework.objects.create(
            course=next_cohort,
            slug="hw1",
            title="Homework 1 (2027)",
            due_date=timezone.now() + timedelta(days=30),
        )
        Question.objects.create(
            homework=next_homework, text="A brand new question?", question_type="FF"
        )
        CohortSharedModule.objects.create(
            cohort=next_cohort,
            shared_module=self.module,
            position=0,
            terminal_homework=next_homework,
        )

        response = self.client.get(self.homework_page())

        self.assertContains(response, "A brand new question?")
        self.assertNotContains(response, "Type the magic value.")


class LiveModuleHomeworkTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def test_autosave_then_review_and_submit_creates_one_submission(self) -> None:
        page = self.client.get(self.homework_page())
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'name="answer-{self.key(self.choice)}"')
        self.assertContains(page, "Submit homework")
        # The GET draws an unsaved draft; the first autosave creates the row.
        self.assertFalse(HomeworkDraft.objects.exists())
        draft = page.context["embedded_draft"]

        saved = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"draft_token": str(draft.token), "revision": draft.revision, "answer": "forty-two"},
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["revision"], draft.revision + 1)
        stale = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"draft_token": str(draft.token), "revision": draft.revision, "answer": "late"},
        )
        self.assertEqual(stale.status_code, 409)

        submit = {
            "draft_token": str(draft.token),
            "intent": "submit",
            f"present-{self.key(self.choice)}": "1",
            f"answer-{self.key(self.choice)}": "2",
            f"present-{self.key(self.free_form)}": "1",
            f"answer-{self.key(self.free_form)}": "forty-two",
        }
        response = self.client.post(self.homework_page(), submit)
        self.assertRedirects(response, self.homework_page(), fetch_redirect_response=False)
        self.assertEqual(Submission.objects.filter(student=self.learner).count(), 1)
        submission = Submission.objects.get(student=self.learner)
        answers = {
            answer.question_id: answer.answer_text
            for answer in Answer.objects.filter(submission=submission)
        }
        self.assertEqual(answers, {self.choice.pk: "2", self.free_form.pk: "forty-two"})

        # Submitting again updates the one submission.
        draft = self.client.get(self.homework_page()).context["embedded_draft"]
        submit["draft_token"] = str(draft.token)
        submit[f"answer-{self.key(self.free_form)}"] = "forty-three"
        self.client.post(self.homework_page(), submit)
        self.assertEqual(Submission.objects.filter(student=self.learner).count(), 1)

    def test_open_live_cohort_page_redirects_to_module_homework(self) -> None:
        response = self.client.get(self.cohort_homework_page())
        self.assertRedirects(response, self.homework_page(), fetch_redirect_response=False)

    def test_closed_cohort_keeps_the_classic_page_with_the_submission(self) -> None:
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="mine")
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save()

        response = self.client.get(self.cohort_homework_page() + "?homework_view=classic")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "mine")
        self.assertContains(response, "This homework is closed.")
        self.assertFalse(
            Submission.objects.filter(student=self.learner).exclude(pk=submission.pk).exists()
        )

    def test_scored_answers_are_shown_to_the_learner_only(self) -> None:
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="nope")
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()

        own = self.client.get(self.homework_page())
        self.assertContains(own, FREE_FORM_KEY)
        self.client.logout()
        public = self.client.get(self.homework_page())
        self.assertNotContains(public, FREE_FORM_KEY)


class PracticeModeTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)
        self.client.force_login(self.learner)

    def test_self_paced_learner_practices_without_a_submission(self) -> None:
        page = self.client.get(self.homework_page())
        self.assertContains(page, "Practice mode.")
        self.assertContains(page, "Graded submissions open when the next cohort starts")
        self.assertNotContains(page, "Submit homework")
        draft = page.context["embedded_draft"]
        self.assertTrue(draft.assignment_key.startswith("dtc:practice:module:"))

        saved = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"draft_token": str(draft.token), "revision": draft.revision, "answer": "guess"},
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        submit = self.client.post(
            self.homework_page(),
            {
                "draft_token": str(draft.token),
                "intent": "submit",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "guess",
            },
        )
        self.assertEqual(submit.status_code, 302)
        self.client.post(
            self.homework_page(),
            {
                "draft_token": str(draft.token),
                "intent": "save",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "second guess",
            },
        )
        self.assertFalse(Submission.objects.exists())
        draft = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(draft.answers[self.key(self.free_form)], "second guess")
        # Practice never checks an answer against any cohort's key.
        self.assertNotContains(self.client.get(self.homework_page()), FREE_FORM_KEY)

    def test_practice_links_the_scored_archive_and_the_next_start(self) -> None:
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-next",
            title="LLM Zoomcamp next",
            description="live",
            identifier="next",
            year=2029,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.LIVE,
            start_date=timezone.localdate() + timedelta(days=40),
        )

        page = self.client.get(self.homework_page())

        self.assertContains(page, "2026 cohort archive: homework with answers")
        self.assertContains(page, self.cohort_homework_page())
        self.assertContains(page, " on ")


class LessonAnchorTests(EmbeddedHomeworkTestCase):
    def test_anchored_question_renders_on_its_lesson(self) -> None:
        self.free_form.lesson = self.lesson
        self.free_form.save()

        response = self.client.get(self.lesson_url())

        self.assertContains(response, "Type the magic value.")
        self.assertNotContains(response, "Which option is the right one?")
        self.assertNotContains(response, FREE_FORM_KEY)

    def test_lesson_without_anchors_has_no_question_block(self) -> None:
        response = self.client.get(self.lesson_url())
        self.assertNotContains(response, 'data-testid="lesson-questions"')


class ArchiveAnswerVisibilityTests(EmbeddedHomeworkTestCase):
    def test_scored_archive_page_hides_answers_from_anonymous(self) -> None:
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()

        response = self.client.get(self.cohort_homework_page() + "?homework_view=classic")

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, FREE_FORM_KEY)
        self.assertNotContains(response, "Correct answers")
        self.assertNotRegex(response.content.decode(), r"value=\"\d+\"\s+checked")
        stats = self.client.get(
            reverse(
                "cohort_homework_statistics",
                args=[self.course.slug, self.cohort_2026.identifier, self.homework.slug],
            )
        )
        self.assertNotContains(stats, "correct answer</span>")


class FlagOffTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.course.embedded_homework = False
        self.course.save()

    """Without the flag a running cohort answers on its cohort page; the
    module homework page is still there as content and practice."""

    def run_cohort(self) -> None:
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()

    def test_flag_off_running_cohort_keeps_its_cohort_homework_page(self) -> None:
        self.run_cohort()
        self.assertEqual(self.client.get(self.cohort_homework_page()).status_code, 200)
        module = self.client.get(self.module_url())
        self.assertContains(module, self.cohort_homework_page())
        self.assertNotContains(module, self.homework_page())
        # The enrolled learner's open homework is submitted on the cohort page.
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        response = self.client.get(self.homework_page())
        self.assertRedirects(response, self.cohort_homework_page(), fetch_redirect_response=False)
        saved = self.client.post(
            self.save_url(self.key(self.free_form)),
            {"answer": "x", "revision": "0", "draft_token": ""},
        )
        self.assertEqual(saved.status_code, 403)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())

    def test_flag_off_self_paced_page_serves_the_homework_as_content(self) -> None:
        """No cohort running: questions for everyone, practice when signed in."""

        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        public = self.client.get(self.homework_page())
        self.assertEqual(public.status_code, 200)
        self.assertContains(public, "Type the magic value.")
        self.assertNotContains(public, FREE_FORM_KEY)
        module = self.client.get(self.module_url())
        self.assertContains(module, self.homework_page())
        self.assertNotContains(module, self.cohort_homework_page())
        sitemap = self.client.get("/sitemaps/courses.xml").content.decode()
        self.assertIn(self.homework_page(), sitemap)

        self.client.force_login(self.learner)
        practice = self.client.get(self.homework_page())
        self.assertEqual(practice.status_code, 200)
        self.assertEqual(practice.context["embedded_mode"], "practice")
        self.assertTrue(practice.context["rail_self_paced"])
        self.assertIsNone(practice.context["rail_homework_state"])
        self.assertNotContains(practice, FREE_FORM_KEY)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())


class SectionSplitTests(EmbeddedHomeworkTestCase):
    def test_question_sections_bind_in_order_and_skip_fences(self) -> None:
        markdown = (
            "## Homework\n\nIntro text.\n\n"
            "### Question 1: First\n\nBody one.\n\n```\n## Question 9 in code\n```\n\n"
            "### Question 2: Second\n\nBody two.\n\n"
            "## Submit the results\n\nSubmit here.\n"
        )
        intro, sections, closing = split_question_sections(markdown)

        self.assertIn("Intro text.", intro)
        self.assertEqual([number for number, _, _ in sections], [1, 2])
        self.assertIn("## Question 9 in code", sections[0][2])
        self.assertTrue(closing.startswith("## Submit the results"))

    def test_q_headings_and_parts_between_questions_keep_their_order(self) -> None:
        markdown = (
            "# Homework 1\n\nIntro.\n\n## Q1. Pandas version\n\nWhich version?\n\n"
            "## Getting the data\n\nDownload it.\n\n## Q2. Records count\n\nHow many?\n\n"
            "## Submit the results\n\nSubmit here.\n"
        )
        intro, sections, closing = split_question_sections(markdown)

        self.assertEqual([number for number, _, _ in sections], [1, 2])
        self.assertEqual(sections[0][1], "")
        self.assertTrue(sections[1][1].startswith("## Getting the data"))
        self.assertTrue(sections[1][2].startswith("## Q2. Records count"))
        self.assertTrue(closing.startswith("## Submit the results"))

    def test_bound_prompt_is_drawn_once_with_its_heading_as_label(self) -> None:
        self.homework.instructions_markdown = (
            "Intro words.\n\n"
            "### Question 1: Pick one\n\nPick the right option.\n\n"
            "- Option alpha\n- Option beta\n- Option gamma\n\n"
            "### Question 2: Magic\n\nType it.\n"
        )
        self.homework.save()

        content = self.client.get(self.homework_page()).content.decode()

        self.assertEqual(content.count("Question 1: Pick one"), 1)
        self.assertEqual(content.count("Pick the right option."), 1)
        self.assertEqual(content.count("Intro words."), 1)
        # The authored prompt lists the options; the public view adds no second list.
        self.assertEqual(content.count("Option gamma"), 1)


class CurrentCohortRedirectTests(EmbeddedHomeworkTestCase):
    def test_every_current_cohort_homework_url_lands_on_the_module_page(self) -> None:
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        step = reverse(
            "cohort_homework_step",
            args=[self.course.slug, self.cohort_2026.identifier, self.homework.slug, "review"],
        )
        for url in (self.cohort_homework_page(), step):
            response = self.client.get(url)
            self.assertRedirects(response, self.homework_page(), fetch_redirect_response=False)
        classic = self.client.get(self.cohort_homework_page() + "?homework_view=classic")
        self.assertEqual(classic.status_code, 200)

    def test_a_finished_cohort_keeps_its_classic_page(self) -> None:
        Cohort.objects.filter(pk=self.cohort_2026.pk).update(finished=True)

        self.assertEqual(self.client.get(self.cohort_homework_page()).status_code, 200)

    def test_signed_in_page_is_one_document_with_inline_answers(self) -> None:
        self.homework.instructions_markdown = (
            "Intro words.\n\n### Question 1: Pick one\n\nPick it.\n\n"
            "### Question 2: Magic\n\nType it.\n\n## Submit\n\nSubmit here.\n"
        )
        self.homework.save()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

        content = self.client.get(self.homework_page()).content.decode()

        self.assertEqual(content.count('class="prose prose-reading eh-doc"'), 1)
        intro, rest = content.split("Question 1: Pick one", 1)
        self.assertIn("Intro words.", intro)
        first, second = rest.split("Question 2: Magic", 1)
        self.assertIn(f'name="answer-{self.key(self.choice)}"', first)
        self.assertIn(f'name="answer-{self.key(self.free_form)}"', second)
        self.assertIn("Submit here.", second)
        self.assertRegex(content, r"data-answered-count>0</span> of 2 answered")
        self.assertNotIn("Step 1 of", content)

    def test_live_existing_submission_shows_confirmation_banner_and_prefilled_answers(self) -> None:
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=enrollment,
            homework_link="https://github.com/example/hw1",
        )
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="42")
        self.client.force_login(self.learner)

        response = self.client.get(self.homework_page())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Submission recorded.")
        self.assertContains(response, "Update submission")
        self.assertRegex(response.content.decode(), r"data-answered-count>2</span> of 2 answered")

    def test_relative_links_rewrite_to_lessons_and_github_and_header_links_github(self) -> None:
        self.course.github_repo_url = "https://github.com/DataTalksClub/example-course"
        self.course.save(update_fields=["github_repo_url"])
        self.module.source_content_id = "11111111-1111-4111-8111-111111111111"
        self.module.source_path = "01-intro/module.yaml"
        self.module.source_commit_sha = "a" * 40
        self.module.source_checksum = "b" * 64
        self.module.save()
        self.lesson.source_content_id = "22222222-2222-4222-8222-222222222222"
        self.lesson.source_path = "01-intro/01-welcome.md"
        self.lesson.source_commit_sha = "a" * 40
        self.lesson.source_checksum = "b" * 64
        self.lesson.save()
        self.homework.source_content_id = "33333333-3333-4333-8333-333333333333"
        self.homework.source_path = "cohorts/2026/homework/01-intro/homework.yaml"
        self.homework.source_commit_sha = "a" * 40
        self.homework.source_checksum = "b" * 64
        self.homework.instructions_source_path = "cohorts/2026/homework/01-intro/homework.md"
        self.homework.instructions_url = (
            "https://github.com/DataTalksClub/example-course/blob/main/"
            "cohorts/2026/homework/01-intro/homework.md"
        )
        self.homework.instructions_markdown = (
            "See [Module 1](../../../../01-intro/README.md), "
            "[Lesson 1](../../../../01-intro/01-welcome.md), and "
            "[Notebook](../../../../01-intro/code/demo.ipynb).\n\n"
            "### Question 1\n\nPick one.\n\n"
            "### Question 2\n\nType one.\n"
        )
        self.homework.save()

        content = self.client.get(self.homework_page()).content.decode()

        self.assertIn("View&nbsp;on&nbsp;GitHub", content)
        self.assertIn(self.homework.instructions_url, content)
        self.assertIn(f'href="/courses/{self.course.slug}/{self.module.slug}"', content)
        self.assertIn(
            f'href="/courses/{self.course.slug}/{self.module.slug}/{self.lesson.slug}"',
            content,
        )
        expected_nb = (
            f"https://github.com/DataTalksClub/example-course/blob/{'a' * 40}/"
            "01-intro/code/demo.ipynb"
        )
        self.assertIn(f'href="{expected_nb}"', content)

    def test_draft_key_remap_preserves_answers_when_cmp_questions_gain_repo_ids(self) -> None:
        from courses.services.curriculum_import import _CurriculumImporter

        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        legacy_q_choice = self.choice
        legacy_q_choice.source_question_id = None
        legacy_q_choice.source_option_ids = None
        legacy_q_choice.save(update_fields=["source_question_id", "source_option_ids"])
        draft = HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=f"dtc:cohort:{self.cohort_2026.pk}:homework:{self.homework.pk}",
            answers={f"q-{legacy_q_choice.pk}": "2"},
        )

        _CurriculumImporter._remap_adopted_homework_drafts(
            self.homework,
            [(f"q-{legacy_q_choice.pk}", "q1", ["opt-a", "opt-b", "opt-c"])],
        )
        draft.refresh_from_db()

        self.assertEqual(draft.answers, {"q1": "opt-b"})
