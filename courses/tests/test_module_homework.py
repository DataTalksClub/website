"""Homework embedded in the cohort-free course content (Course.embedded_homework)."""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import timedelta
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from community_base.homework_steps.models import HomeworkDraft
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve, reverse
from django.utils import timezone

from core.page_cache import (
    force_sync_render,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from courses.models import (
    Cohort,
    CohortSharedModule,
    DeliveryMode,
    Enrollment,
    Homework,
    Project,
    ProjectState,
    Question,
    Submission,
)
from courses.models.homework import Answer, HomeworkState
from courses.services.learner_state import DraftSnapshot
from courses.services.module_homework import (
    PUBLIC_QUESTION_FIELDS,
    public_questions,
    split_question_sections,
)
from courses.services.module_homework import (
    homework_sections as build_homework_sections,
)
from courses.tests.test_homework_project_page_reads import (
    _app_queries,
    _drop_local_ttl_caches,
    _drop_process_caches,
    _reads_of,
    primary_routing,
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

    def homework_step_page(self, step: str) -> str:
        return reverse(
            "shared_module_homework_step",
            kwargs={
                "course_slug": self.course.slug,
                "module_slug": self.module.slug,
                "homework_step": step,
            },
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
        for label in CHOICE_LABELS:
            self.assertIn(label, content)
        self.assertIn('data-eh-option-list="true"', content)
        self.assertIn('class="eh-inline-control" type="radio"', content)
        self.assertIn('data-testid="homework-rail-steps"', content)
        self.assertNotIn(FREE_FORM_KEY, content)
        self.assertNotIn("Correct answer", content)
        self.assertNotIn('name="answer-', content)
        self.assertIn("Log in to submit", content)
        self.assertNotIn("noindex", content)
        self.assertIn(
            f'<link rel="canonical" href="https://datatalks.club{self.homework_page()}">', content
        )
        # Second question lives on its own subpart step.
        second = self.client.get(self.homework_step_page(self.key(self.free_form)))
        self.assertEqual(second.status_code, 200)
        second_content = second.content.decode()
        self.assertIn("Type the magic value.", second_content)
        self.assertNotIn(FREE_FORM_KEY, second_content)
        self.assertNotIn('name="answer-', second_content)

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
            self.assertIn("Which option is the right one?", content)
            self.assertNotIn(FREE_FORM_KEY, content)
            self.assertNotIn("Correct answer", content)

    def test_anonymous_autosave_is_refused(self) -> None:
        response = self.client.post(self.save_url(self.key(self.free_form)), {"answer": "x"})
        self.assertEqual(response.status_code, 401)

    def test_signed_out_post_keeps_answers_in_a_private_recovery_response(self) -> None:
        path = self.homework_step_page(self.key(self.free_form))
        self.client.force_login(self.learner)
        scope = self.client.get(path).context["homework_recovery_scope"]
        self.client.cookies.pop(settings.SESSION_COOKIE_NAME)
        field = f"answer-{self.key(self.free_form)}"
        answer = "A private answer with </script> in it"

        response = self.client.post(
            path,
            {field: answer, "recovery_scope": scope, "draft_token": "do-not-echo"},
        )

        self.assertContains(response, "You were signed out.", status_code=401)
        self.assertNotContains(response, "This homework is not open", status_code=401)
        self.assertNotContains(response, "do-not-echo", status_code=401)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(response.context["recovery"]["fields"][field], [answer])
        self.assertEqual(response.context["recovery"]["scope"], scope)
        self.assertEqual(parse_qs(urlsplit(response.context["login_url"]).query)["next"], [path])
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())
        self.assertNotContains(self.client.get(path), "A private answer")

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


class AnonymousHomeworkAssertionRegressionTests(EmbeddedHomeworkTestCase):
    """Anonymous homework GETs must not 500 on ``assert user.pk is not None``.

    Regression cover for the c9d62eed production 500s where the assert ran
    before the ``is_authenticated`` guard in ``_embedded_homework_from_bundle``
    and ``_embedded_homework``. Covers the bare module page, the stepped
    module page reached through the ambiguous cohort route, the classic
    cohort homework page, and the non-bundle ``_embedded_homework`` fallback.
    """

    def test_anonymous_bare_module_homework_bundle_path(self) -> None:
        response = self.client.get(self.homework_page())

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/module_homework.html")
        content = response.content.decode()
        self.assertIn("Which option is the right one?", content)
        self.assertNotIn(FREE_FORM_KEY, content)

    def test_anonymous_stepped_module_homework_via_ambiguous_cohort_route(self) -> None:
        # ``<family>/<module>/homework/<step>`` matches the cohort_homework
        # route and dispatches to the module bundle (production shape:
        # ``.../ai-native-workflow/homework/reflection``).
        url = f"/courses/{self.course.slug}/{self.module.slug}/homework/{self.key(self.free_form)}"
        self.assertEqual(resolve(url).url_name, "cohort_homework")

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/module_homework.html")
        self.assertContains(response, "Type the magic value.")
        self.assertNotContains(response, FREE_FORM_KEY)

    def test_anonymous_classic_cohort_homework_page(self) -> None:
        response = self.client.get(self.cohort_homework_page())

        # The family answers embedded homework on the module page, so the
        # classic URL redirects there; either way it must not 500.
        self.assertIn(response.status_code, (200, 302))
        if response.status_code == 302:
            followed = self.client.get(self.cohort_homework_page(), follow=True)
            self.assertEqual(followed.status_code, 200)
            self.assertNotContains(followed, FREE_FORM_KEY)
        else:
            self.assertTemplateUsed(response, "homework/homework.html")
            self.assertNotContains(response, FREE_FORM_KEY)

    def test_anonymous_lesson_falls_back_to_non_bundle_embedded_homework(self) -> None:
        from django.http import Http404

        self.free_form.lesson = self.lesson
        self.free_form.save()

        with mock.patch(
            "courses.views.module_homework._module_homework_bundle",
            side_effect=Http404,
        ):
            response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Type the magic value.")
        self.assertNotContains(response, FREE_FORM_KEY)

    def test_anonymous_helpers_return_public_without_assertion(self) -> None:
        from django.contrib.auth.models import AnonymousUser
        from django.test import RequestFactory

        from courses.views.module_homework import (
            PUBLIC,
            _embedded_homework,
            _embedded_homework_from_bundle,
            _module_homework_bundle,
        )

        user = AnonymousUser()
        bundle = _module_homework_bundle(self.course.slug, self.module.slug, user=user)
        request = RequestFactory().get(self.homework_page())
        request.user = user  # type: ignore[attr-defined]

        resolved = _embedded_homework_from_bundle(request, bundle)
        self.assertIsNotNone(resolved)
        assert resolved is not None
        found_bundle, _item = resolved
        self.assertEqual(found_bundle.mode, PUBLIC)

        found = _embedded_homework(request, self.course, self.module)
        self.assertIsNotNone(found)
        assert found is not None
        self.assertEqual(found.mode, PUBLIC)


class HomeworkFieldHelpTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.homework.homework_url_field = True
        self.homework.faq_contribution_field = True
        self.homework.learning_in_public_cap = 2
        self.homework.save()
        self.client.force_login(self.learner)

    def assert_field_help(self, response, *, prefix, public_input):
        html = response.content.decode()
        for field_id, hint_id, copy in (
            (
                f"{prefix}homework_url",
                f"{prefix}homework_url-hint",
                "Link to your public GitHub repository or folder with your solution.",
            ),
            (
                f"{prefix}faq_contribution_url",
                f"{prefix}faq_contribution_url-hint",
                "Optional. Link to a pull request or issue where you added to the course FAQ.",
            ),
            (
                public_input,
                "learning-in-public-hint",
                "Optional. Links to your public posts about this homework earn bonus points.",
            ),
        ):
            with self.subTest(field=field_id):
                self.assertContains(response, copy)
                self.assertRegex(
                    html,
                    rf'<(?:input|textarea)\b[^>]*id="{field_id}"[^>]*aria-describedby="{hint_id}"',
                )
        self.assertContains(response, "FAQ contribution PR or issue URL (optional)")
        self.assertContains(response, "Learning in public links (optional)")
        self.assertContains(
            response, 'href="/docs/courses/course-management-platform/learning-in-public"'
        )

    def test_embedded_review_explains_submission_fields(self):
        response = self.client.get(self.homework_step_page("review"))

        self.assertTemplateUsed(response, "courses/module_homework.html")
        self.assert_field_help(response, prefix="final-", public_input="learning-in-public")
        self.assertContains(response, "Homework URL (required)")
        self.assertContains(response, "Paste one HTTP or HTTPS URL per line, up to 2.")

    def test_classic_form_explains_submission_fields(self):
        response = self.client.get(f"{self.cohort_homework_page()}?homework_view=classic")

        self.assertTemplateUsed(response, "homework/_submission_form.html")
        self.assert_field_help(response, prefix="", public_input="learning-in-public-link-1")


class LiveModuleHomeworkTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def test_closed_review_explains_availability_and_studio_open_updates_get_and_post(self) -> None:
        from django.test import Client

        from accounts.studio_test_support import grant_studio_role
        from courses.views.module_homework import _MODULE_HOMEWORK_WRITE_META_CACHE

        self.enterContext(mock.patch("courses.services.module_homework._monotonic", return_value=1))
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save(update_fields=["start_date"])
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.starts_at = timezone.now().replace(microsecond=0) + timedelta(minutes=10)
        self.homework.opens_at = self.homework.starts_at + timedelta(minutes=5)
        self.homework.save(update_fields=["state", "starts_at", "opens_at"])
        later = Homework.objects.create(
            course=self.cohort_self_paced,
            slug="later",
            title="Self-paced homework",
            due_date=timezone.now() + timedelta(days=14),
        )
        CohortSharedModule.objects.create(
            cohort=self.cohort_self_paced,
            shared_module=self.module,
            terminal_homework=later,
            position=0,
        )
        review_url = self.homework_step_page("review")
        for _ in range(2):
            page = self.client.get(review_url)
            self.assertContains(page, "This homework is not open yet.")
            self.assertContains(
                page, f'Opens <time datetime="{self.homework.opens_at.isoformat()}"'
            )
            self.assertNotContains(page, f'datetime="{self.homework.starts_at.isoformat()}"')
            self.assertNotContains(page, "Graded submissions open when the next cohort starts")
            self.assertNotContains(page, "Submit homework")

        # A request served by a learner worker warms the state-sensitive POST cache.
        practice_token = str(page.context["embedded_draft"].token)
        self.client.post(self.homework_page(), {"intent": "save", "draft_token": practice_token})

        staff_user = get_user_model().objects.create_user(
            username="opening-staff", email="opening-staff@example.invalid", is_staff=True
        )
        grant_studio_role(staff_user, "course_operator")
        staff = Client()
        staff.force_login(staff_user)
        # The Studio and learner processes share Redis but not local memory.
        with mock.patch.object(_MODULE_HOMEWORK_WRITE_META_CACHE, "clear"):
            opened = staff.post(
                reverse(
                    "studio_courses_homework_open", args=[self.cohort_2026.slug, self.homework.slug]
                )
            )
        self.assertEqual(opened.status_code, 302)
        self.homework.refresh_from_db()
        self.assertIsNone(self.homework.opens_at)
        self.assertEqual(self.homework.state, HomeworkState.OPEN.value)

        # Submit immediately using the GET's draft token. This reaches the
        # same POST handler used by the review form.
        with mock.patch("courses.views.module_homework._seed_module_homework_write_meta"):
            review = self.client.get(review_url)
        self.assertContains(review, "Submit homework")
        self.assertNotContains(review, "homework-availability")
        draft = review.context["embedded_draft"]
        response = self.client.post(
            self.homework_page(),
            {
                "draft_token": str(draft.token),
                "intent": "submit",
                f"present-{self.key(self.choice)}": "1",
                f"answer-{self.key(self.choice)}": "2",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "forty-two",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            Submission.objects.filter(student=self.learner, homework=self.homework).exists()
        )

    def test_autosave_route_reads_the_standby_until_it_writes(self) -> None:
        self.assertIn("embedded_homework_answer", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

    def test_homework_recovery_scope_is_stable_when_the_draft_is_cached(self) -> None:
        path = self.homework_step_page(self.key(self.free_form))
        page = self.client.get(path)
        draft = page.context["embedded_draft"]
        scope = page.context["homework_recovery_scope"]
        snapshot = DraftSnapshot(
            id=1,
            assignment_key=draft.assignment_key,
            answers={self.key(self.free_form): "saved answer"},
            final_fields={},
            revision=1,
            token=draft.token,
        )
        with mock.patch("courses.views.module_homework._reader_draft", return_value=snapshot):
            cached = self.client.get(path)
        self.assertTrue(scope)
        self.assertEqual(cached.context["homework_recovery_scope"], scope)
        self.assertContains(cached, "saved answer")

    def test_review_requires_confirmation_for_the_current_unanswered_questions(self) -> None:
        review = self.homework_step_page("review")
        key = self.key(self.free_form)
        post = {
            "draft_token": str(self.client.get(review).context["embedded_draft"].token),
            "intent": "submit",
            f"present-{self.key(self.choice)}": "1",
            f"answer-{self.key(self.choice)}": "2",
            f"present-{key}": "1",
            f"answer-{key}": "   ",
        }
        response = self.client.post(review, post, follow=True)
        self.assertContains(
            response, "Review the unanswered questions and confirm before submitting."
        )
        [unanswered] = response.context["empty_review_rows"]
        self.assertEqual(unanswered["key"], key)
        self.assertContains(response, "Submit with these questions unanswered")
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())

        post["confirm_empty"] = json.dumps([self.key(self.choice)])
        self.assertRedirects(self.client.post(review, post), review)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())

        post["confirm_empty"] = response.context["empty_confirmation"]
        self.assertRedirects(self.client.post(review, post), self.homework_page())
        self.assertTrue(Submission.objects.filter(student=self.learner).exists())

    def test_review_requires_confirmation_before_clearing_a_submitted_answer(self) -> None:
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        previous = Answer.objects.create(
            submission=submission, question=self.free_form, answer_text="forty-two"
        )
        review = self.homework_step_page("review")
        draft = self.client.get(review).context["embedded_draft"]
        response = self.client.post(
            review,
            {
                "draft_token": str(draft.token),
                "intent": "submit",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "",
            },
            follow=True,
        )
        previous.refresh_from_db()
        self.assertEqual(previous.answer_text, "forty-two")
        self.assertContains(response, "Update with these questions unanswered")
        [unanswered] = response.context["empty_review_rows"]
        self.assertEqual(unanswered["key"], self.key(self.free_form))

    def test_form_routes_read_the_standby_until_they_write(self) -> None:
        for name in (
            "cohort_homework",
            "homework",
            "shared_module_homework",
            "shared_module_homework_step",
        ):
            self.assertIn(name, settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

    def test_steady_state_autosave_skips_submission_and_answers(self) -> None:
        """A save onto an existing draft reads neither submission nor answer rows.

        The first write seeds the draft from the submission; every later
        autosave merges into the draft row directly (one SELECT, one UPDATE).
        """

        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        page = self.client.get(self.homework_page())
        draft = page.context["embedded_draft"]
        url = self.save_url(self.key(self.free_form))

        first = self.client.post(
            url, {"draft_token": str(draft.token), "revision": 0, "answer": "forty-two"}
        )
        self.assertEqual(first.status_code, 200, first.content)
        revision = first.json()["revision"]

        with CaptureQueriesContext(connection) as captured:
            # One joined auth read plus a guarded draft UPDATE on PostgreSQL.
            # SQLite also reads the user state separately.
            saved = self.client.post(
                url,
                {"draft_token": str(draft.token), "revision": revision, "answer": "forty-three"},
            )
        self.assertEqual(
            len(captured), 2 if transaction.get_connection().vendor == "postgresql" else 3
        )
        self.assertFalse(
            any(
                "courses_submission" in q["sql"] or "courses_answer" in q["sql"]
                for q in captured.captured_queries
            )
        )
        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json()["revision"], revision + 1)
        # The other question's seeded answer survives the merge.
        draft = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(draft.answers[self.key(self.choice)], "2")
        self.assertEqual(draft.answers[self.key(self.free_form)], "forty-three")

    def test_autosave_then_review_and_submit_creates_one_submission(self) -> None:
        page = self.client.get(self.homework_page())
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f'name="answer-{self.key(self.choice)}"')
        self.assertContains(page, "Save &amp; continue")
        review_page = self.client.get(self.homework_step_page("review"))
        self.assertContains(review_page, "Submit homework")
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

    def test_submit_reads_questions_once_and_skips_render_sections(self) -> None:
        """The form POST redirects, so it never renders the instruction sections.

        The submit reads the full questions once and updates the draft once
        even when the form includes multiple answers.
        """

        page = self.client.get(self.homework_page())
        draft = page.context["embedded_draft"]
        submit = {
            "draft_token": str(draft.token),
            "intent": "submit",
            f"present-{self.key(self.choice)}": "1",
            f"answer-{self.key(self.choice)}": "2",
            f"present-{self.key(self.free_form)}": "1",
            f"answer-{self.key(self.free_form)}": "forty-two",
        }

        with (
            mock.patch(
                "courses.views.module_homework.homework_sections",
                wraps=build_homework_sections,
            ) as sections,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.post(self.homework_page(), submit)

        self.assertEqual(response.status_code, 302)
        sections.assert_not_called()
        queries = _app_queries(captured)
        # The preceding GET warmed the write-meta cache, so POST needs 0 question SQL reads.
        self.assertEqual(_reads_of(queries, "courses_question"), 0, queries)
        self.assertEqual(
            sum(
                sql.startswith(
                    (
                        'INSERT INTO "cb_homework_steps_homeworkdraft"',
                        'UPDATE "cb_homework_steps_homeworkdraft"',
                    )
                )
                for sql in queries
            ),
            0,
            queries,
        )

    def test_invalid_module_form_keeps_the_earlier_valid_answer(self) -> None:
        draft = self.client.get(self.homework_page()).context["embedded_draft"]
        response = self.client.post(
            self.homework_page(),
            {
                "draft_token": str(draft.token),
                "intent": "submit",
                f"present-{self.key(self.choice)}": "1",
                f"answer-{self.key(self.choice)}": "2",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "x" * 10001,
            },
        )

        self.assertRedirects(response, self.homework_page(), fetch_redirect_response=False)
        self.assertFalse(Submission.objects.exists())
        saved = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(saved.revision, 1)
        self.assertEqual(saved.answers, {self.key(self.choice): "2", self.key(self.free_form): ""})

    def test_invalid_learning_in_public_update_shows_error_without_erasing_draft(self) -> None:
        self.homework.learning_in_public_cap = 2
        self.homework.save(update_fields=["learning_in_public_cap"])
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
            learning_in_public_links=[],
        )
        review = self.homework_step_page("review")
        page = self.client.get(review)
        self.assertContains(page, f'<form method="post" action="{review}"')
        self.assertContains(page, "Paste one HTTP or HTTPS URL per line")
        draft = page.context["embedded_draft"]
        draft_text = "https://example.com/post\n\nI wrote a post about what I learned."
        original_submitted_at = submission.submitted_at

        for path in (review, self.homework_page()):
            with self.subTest(path=path):
                response = self.client.post(
                    path,
                    {
                        "draft_token": str(draft.token),
                        "intent": "submit",
                        "learning-in-public": draft_text,
                        "confirm_empty": page.context["empty_confirmation"],
                    },
                    follow=True,
                )
                self.assertRedirects(response, path)
                self.assertContains(
                    response,
                    '<div class="callout callout-attention" role="alert">'
                    "<p>Learning in public links must be valid HTTP or HTTPS URLs. "
                    "Check line 3.</p>"
                    "</div>",
                    html=True,
                )

        saved = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(saved.answers["learning-in-public"], draft_text)
        self.assertEqual(self.client.get(review).context["learning_in_public"]["value"], draft_text)
        submission.refresh_from_db()
        self.assertEqual(submission.submitted_at, original_submitted_at)
        self.assertEqual(submission.learning_in_public_links, [])

    def test_submitted_homework_page_computes_no_rail_state(self) -> None:
        """The homework page's own rail row carries no learner status.

        The rail shows the status only beside a row that is not the current
        page; on the homework page the row is this homework, so no state is
        computed for it and no draft is read for it.  Submitted means the
        drafts are gone with the submit, and the page never seeds one on a
        GET, so the page has no draft row to look up at all.
        """

        self.run_cohort()
        enrollment = Enrollment.objects.get(student=self.learner, course=self.cohort_2026)
        submission = Submission.objects.create(
            homework=self.homework, student=self.learner, enrollment=enrollment
        )
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="mine")
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save()
        self.client.get(self.homework_page())  # warms the shared rows

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_page())

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["rail_homework_state"])
        self.assertEqual(
            _reads_of(_app_queries(captured), "cb_homework_steps_homeworkdraft"),
            0,
            [query["sql"][:160] for query in captured],
        )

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

    def test_graded_callout_links_to_the_classic_cohort_page(self) -> None:
        """The "Full results" link must reach the classic page, not loop back here.

        A live cohort's homework URL redirects to this module page, so a bare
        cohort URL as the link target lands back on this same page.
        """

        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()

        review = self.client.get(self.homework_step_page("review"))
        self.assertContains(review, "Your submission has been graded.")
        self.assertContains(review, "Full results on the cohort page")
        classic_url = self.cohort_homework_page() + "?homework_view=classic"
        self.assertIn(f'href="{classic_url}"', review.content.decode())

        classic = self.client.get(classic_url)
        self.assertEqual(classic.status_code, 200)
        self.assertContains(classic, "Your submission has been graded.")


class ActivePracticeTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def test_active_practice_shows_no_banner_or_archive_or_submit(self) -> None:
        page = self.client.get(self.homework_page())
        self.assertEqual(page.context["embedded_mode"], "practice")
        self.assertFalse(page.context["rail_self_paced"])
        self.assertNotContains(page, "practice-banner")
        self.assertNotContains(page, "archive-link")
        self.assertNotContains(page, "Submit homework")
        self.assertIn("embedded_draft", page.context)

        review = self.client.get(self.homework_step_page("review"))
        self.assertEqual(review.context["embedded_mode"], "practice")
        self.assertFalse(review.context["rail_self_paced"])
        self.assertNotContains(review, "practice-banner")
        self.assertNotContains(review, "archive-link")
        self.assertNotContains(review, "Submit homework")
        self.assertIn("embedded_draft", review.context)


class PracticeModeTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)
        self.client.force_login(self.learner)

    def test_running_cohort_learner_practices_without_practice_banner(self) -> None:
        self.run_cohort()
        page = self.client.get(self.homework_page())
        self.assertEqual(page.context["embedded_mode"], "practice")
        self.assertNotContains(page, "Practice mode.")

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


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PracticeHomeworkQueryTests(EmbeddedHomeworkTestCase):
    """A signed-in practice render stays within its query budget (speed intake).

    Between cohorts the homework page is practice: the reader holds no live
    enrollment, so the reader's own placement lookup is skipped in favour of
    the shared rail placement, and the practice archive and next-cohort start
    ride the shared cache after the first render.
    """

    def test_self_paced_practice_reads_each_row_once(self) -> None:
        from content.tests.test_public_page_query_budgets import _drop_process_caches
        from core.page_cache import reset_page_cache_state

        _drop_process_caches()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)
        self.client.force_login(self.learner)
        self.client.get(self.homework_page())  # warms the shared rows
        self.client.get(self.homework_page())

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.homework_page())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["embedded_mode"], "practice")
        queries = _app_queries(captured)
        self.assertEqual(
            _reads_of(queries, "courses_cohortsharedmodule"),
            0,
            [query[:160] for query in queries],
        )
        self.assertEqual(
            _reads_of(queries, "courses_question"),
            0,
            [query[:160] for query in queries],
        )
        self.assertLessEqual(len(queries), 8, [query[:160] for query in queries])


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

    def test_anchored_lesson_reuses_homework_rows_for_the_rail_state(self) -> None:
        """A running cohort's anchored lesson reads the submission and draft once.

        The lesson's question block and the rail's homework status used to
        read the reader's submission and draft each; the rail state now
        reuses the block's rows.
        """

        self.free_form.lesson = self.lesson
        self.free_form.save()
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        # The shared learner value would serve the submission and draft with
        # no statement; the reuse below is about the live-read path, so the
        # value stays off for both renders.
        with mock.patch("courses.services.learner_state.learner_value_active", return_value=False):
            self.client.get(self.lesson_url())  # warms the shared rows

            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(self.lesson_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Type the magic value.")
        self.assertIsNotNone(response.context["rail_homework_state"])
        queries = _app_queries(captured)
        self.assertEqual(
            _reads_of(queries, "courses_submission"),
            1,
            [query[:160] for query in queries],
        )
        self.assertEqual(
            _reads_of(queries, "cb_homework_steps_homeworkdraft"),
            1,
            [query[:160] for query in queries],
        )

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_warm_signed_in_anchored_lesson_meets_sql_and_cache_budget(self) -> None:
        """Warm signed-in lesson with anchored homework uses 0 app SQL and 1 default.get_many."""

        from django.core.cache import caches

        self.free_form.lesson = self.lesson
        self.free_form.save()
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

        default_cache = caches["default"]
        anon_cache = caches["anonymous_pages"]

        for mode_label, hw_state in (
            ("live", HomeworkState.OPEN.value),
            ("practice", HomeworkState.CLOSED.value),
        ):
            with self.subTest(mode=mode_label):
                self.homework.state = hw_state
                self.homework.save(update_fields=["state"])

                for _ in range(3):
                    warm = self.client.get(self.lesson_url())
                    self.assertEqual(warm.status_code, 200)

                def_ops: list[str] = []
                pub_ops: list[str] = []
                orig_def_get = default_cache.get
                orig_def_get_many = default_cache.get_many
                orig_def_set = default_cache.set
                orig_pub_get = anon_cache.get
                orig_pub_get_many = anon_cache.get_many

                def _track_def_get(*a, _orig=orig_def_get, _ops=def_ops, **kw):
                    _ops.append("get")
                    return _orig(*a, **kw)

                def _track_def_get_many(*a, _orig=orig_def_get_many, _ops=def_ops, **kw):
                    _ops.append("get_many")
                    return _orig(*a, **kw)

                def _track_def_set(*a, _orig=orig_def_set, _ops=def_ops, **kw):
                    _ops.append("set")
                    return _orig(*a, **kw)

                def _track_pub_get(*a, _orig=orig_pub_get, _ops=pub_ops, **kw):
                    _ops.append("get")
                    return _orig(*a, **kw)

                def _track_pub_get_many(*a, _orig=orig_pub_get_many, _ops=pub_ops, **kw):
                    _ops.append("get_many")
                    return _orig(*a, **kw)

                with (
                    mock.patch.object(default_cache, "get", side_effect=_track_def_get),
                    mock.patch.object(default_cache, "get_many", side_effect=_track_def_get_many),
                    mock.patch.object(default_cache, "set", side_effect=_track_def_set),
                    mock.patch.object(anon_cache, "get", side_effect=_track_pub_get),
                    mock.patch.object(anon_cache, "get_many", side_effect=_track_pub_get_many),
                    CaptureQueriesContext(connection) as captured,
                ):
                    response = self.client.get(self.lesson_url())

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, "Type the magic value.")
                queries = _app_queries(captured)
                # 0 app SQL (only session + accounts_user).
                self.assertLessEqual(len(queries), 2, queries)
                self.assertEqual(_reads_of(queries, "courses_cohortsharedmodule"), 0, queries)
                self.assertEqual(pub_ops, [], f"unexpected anonymous_pages ops: {pub_ops}")
                self.assertLessEqual(def_ops.count("get_many"), 1, def_ops)
                self.assertNotIn("set", def_ops)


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
        self.assertContains(public, "Which option is the right one?")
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


class HomeworkStepDispatchTests(EmbeddedHomeworkTestCase):
    """``<family>/<segment>/homework/<tail>`` is a cohort's homework or a module's step.

    The ``cohort_homework`` route shadows ``shared_module_homework_step`` for
    every slug-shaped step key; the segment's owner decides the page.
    """

    def test_module_step_resolves_to_the_dispatcher_and_renders_the_module_step(self) -> None:
        step_url = self.homework_step_page(self.key(self.free_form))
        self.assertEqual(resolve(step_url).url_name, "cohort_homework")

        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(step_url)

        self.assertEqual(response.status_code, 200)
        # No failed cohort homework lookup before the cold module bundle.
        self.assertEqual(_reads_of(_app_queries(captured), "courses_homework"), 0)
        self.assertTemplateUsed(response, "courses/module_homework.html")
        self.assertContains(response, "Type the magic value.")
        self.assertNotContains(response, FREE_FORM_KEY)
        self.assertEqual(
            getattr(response.wsgi_request, "cache_view_override", None),
            "courses.views.module_homework.module_homework_view",
        )

    def test_owned_cohort_homework_path_keeps_the_cohort_page(self) -> None:
        Cohort.objects.filter(pk=self.cohort_2026.pk).update(finished=True)

        response = self.client.get(self.cohort_homework_page())

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "homework/homework.html")
        self.assertTemplateNotUsed(response, "courses/module_homework.html")
        self.assertIsNone(getattr(response.wsgi_request, "cache_view_override", None))

    def test_a_segment_owned_by_neither_is_not_found(self) -> None:
        for url in (
            f"/courses/{self.course.slug}/no-such-segment/homework/review",
            f"/courses/{self.course.slug}/{self.cohort_2026.identifier}/homework/no-such-homework",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)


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

        intro_content = self.client.get(self.homework_page()).content.decode()
        self.assertEqual(intro_content.count("Intro words."), 1)
        self.assertIn("Start questions", intro_content)
        self.assertIn('data-testid="homework-rail-steps"', intro_content)

        q1_content = self.client.get(
            self.homework_step_page(self.key(self.choice))
        ).content.decode()
        self.assertIn('<h3 id="eh-label-', q1_content)
        self.assertEqual(q1_content.count("Pick the right option."), 1)
        # The authored prompt's bullet list is transformed in-place into inline radio controls
        # with no duplicate option list.
        self.assertEqual(q1_content.count("Option gamma"), 1)
        self.assertIn('data-eh-option-list="true"', q1_content)
        self.assertIn('class="eh-inline-control" type="radio"', q1_content)

    def test_submit_results_block_is_stripped_and_closest_match_note_shown_on_intro_and_float_mcq(
        self,
    ) -> None:
        float_q = Question.objects.create(
            homework=self.homework,
            text="What's the maximum fuel efficiency?",
            question_type="MC",
            possible_answers="21.2\n31.2\n41.2\n51.2",
            correct_answer="3",
        )
        int_q = Question.objects.create(
            homework=self.homework,
            text="How many fuel types?",
            question_type="MC",
            possible_answers="1\n2\n3\n4",
            correct_answer="2",
        )
        self.homework.instructions_markdown = (
            "## Setup\n\nInstall pandas.\n\n"
            "## Q1. Pick one\n\nPick.\n\n- Option alpha\n- Option beta\n- Option gamma\n\n"
            "## Q2. Magic\n\nType it.\n\n"
            "## Q3. Max fuel efficiency\n\nWhat is the max?\n\n- 21.2\n- 31.2\n- 41.2\n- 51.2\n\n"
            "## Q4. Fuel types\n\nHow many?\n\n- 1\n- 2\n- 3\n- 4\n\n"
            "## Learning in Public\n\nShare your progress.\n\n"
            "## Submit the results\n\n"
            "* Submit your results here: https://datatalks.club/courses/ml-zoomcamp-2026/homework/hw01\n"
            "* If your answer doesn't match any option exactly, select the closest one.\n"
        )
        self.homework.save()

        intro = self.client.get(self.homework_step_page("intro")).content.decode()
        self.assertIn('data-testid="homework-closest-match-note"', intro)
        self.assertIn("select the closest one", intro)

        float_step = self.client.get(self.homework_step_page(self.key(float_q))).content.decode()
        self.assertIn('data-testid="question-closest-match-note"', float_step)
        self.assertIn("select the closest one", float_step)

        int_step = self.client.get(self.homework_step_page(self.key(int_q))).content.decode()
        self.assertNotIn('data-testid="question-closest-match-note"', int_step)

        review = self.client.get(self.homework_step_page("review")).content.decode()
        self.assertIn("Learning in Public", review)
        self.assertNotIn("Submit the results", review)
        self.assertNotIn("Submit your results here:", review)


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

    def test_classic_practice_reuses_the_cached_self_paced_flag(self) -> None:
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)
        self.client.force_login(self.learner)
        with mock.patch("courses.services.self_paced._family_runs_self_paced") as has_self_paced:
            response = self.client.get(self.cohort_homework_page() + "?homework_view=classic")
        self.assertContains(response, "Practice mode.")
        has_self_paced.assert_not_called()

    def test_a_finished_cohort_keeps_its_classic_page(self) -> None:
        Cohort.objects.filter(pk=self.cohort_2026.pk).update(finished=True)

        self.assertEqual(self.client.get(self.cohort_homework_page()).status_code, 200)

    def test_signed_in_page_is_split_into_subparts_with_inline_answers(self) -> None:
        self.homework.instructions_markdown = (
            "Intro words.\n\n### Question 1: Pick one\n\nPick it.\n\n"
            "- Option alpha\n- Option beta\n- Option gamma\n\n"
            "### Question 2: Magic\n\nType it.\n\n## Learning in Public\n\nShare here.\n"
        )
        self.homework.save()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

        intro_content = self.client.get(self.homework_page()).content.decode()
        self.assertIn("Intro words.", intro_content)
        self.assertIn("Step 1 of 4", intro_content)
        self.assertIn('data-testid="homework-rail-steps"', intro_content)
        self.assertRegex(intro_content, r"data-answered-count[^>]*>0</span> of 2 answered")

        q1_content = self.client.get(
            self.homework_step_page(self.key(self.choice))
        ).content.decode()
        self.assertIn("Step 2 of 4", q1_content)
        self.assertIn(f'name="answer-{self.key(self.choice)}"', q1_content)
        self.assertIn('data-eh-option-list="true"', q1_content)
        self.assertNotIn(f'name="answer-{self.key(self.free_form)}"', q1_content)

        # Save & continue advances to Q2.
        draft = self.client.get(self.homework_step_page(self.key(self.choice))).context[
            "embedded_draft"
        ]
        nav = self.client.post(
            self.homework_step_page(self.key(self.choice)),
            {
                "draft_token": str(draft.token),
                "intent": "save",
                "next_step": self.key(self.free_form),
                f"present-{self.key(self.choice)}": "1",
                f"answer-{self.key(self.choice)}": "2",
            },
        )
        self.assertRedirects(
            nav, self.homework_step_page(self.key(self.free_form)), fetch_redirect_response=False
        )

        q2_content = self.client.get(
            self.homework_step_page(self.key(self.free_form))
        ).content.decode()
        self.assertIn("Step 3 of 4", q2_content)
        self.assertIn(f'name="answer-{self.key(self.free_form)}"', q2_content)

        review_content = self.client.get(self.homework_step_page("review")).content.decode()
        self.assertIn("Step 4 of 4", review_content)
        self.assertIn("Option beta", review_content)
        self.assertIn("Share here.", review_content)
        self.assertIn("Submit homework", review_content)

    def test_live_submit_keeps_existing_answers_and_does_not_create_draft(self) -> None:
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

        page = self.client.get(self.homework_step_page("review"))
        draft = page.context["embedded_draft"]
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())
        response = self.client.post(
            self.homework_step_page("review"),
            {"draft_token": str(draft.token), "intent": "submit"},
        )
        assert response.status_code == 302
        answers = dict(
            Answer.objects.filter(submission=submission).values_list("question_id", "answer_text")
        )
        self.assertEqual(answers[self.choice.id], "2")
        self.assertEqual(answers[self.free_form.id], "42")
        self.assertEqual(Submission.objects.filter(student=self.learner).count(), 1)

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
        self.assertContains(response, "Option beta")
        self.assertContains(response, "42")
        self.assertRegex(
            response.content.decode(), r"data-answered-count[^>]*>2</span> of 2 answered"
        )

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


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ModuleHomeworkReadAndCacheBudgetTests(EmbeddedHomeworkTestCase):
    """Budgets for anonymous stepped module-homework hits and warm signed-in renders."""

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        self.homework.instructions_markdown = (
            "Intro words.\n\n### Question 1: Pick one\n\nPick it.\n\n"
            "- Option alpha\n- Option beta\n- Option gamma\n\n"
            "### Question 2: Magic\n\nType it.\n\n## Learning in Public\n\nShare here.\n"
        )
        self.homework.save()
        # Unplaced cohort projects exist on live cohorts in production and must
        # not trigger per-request PeerReview queries on module-homework renders.
        Project.objects.create(
            course=self.cohort_2026,
            slug="unplaced-capstone",
            title="Capstone",
            submission_due_date=timezone.now() + timedelta(days=14),
            peer_review_due_date=timezone.now() + timedelta(days=21),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    @staticmethod
    def _non_auth_queries(captured: CaptureQueriesContext) -> list[str]:
        return [
            sql
            for sql in _app_queries(captured)
            if 'FROM "accounts_user"' not in sql and 'FROM "django_session"' not in sql
        ]

    def test_cold_intro_defers_hidden_question_markdown_until_its_step(self) -> None:
        from courses.registration import render_markdown
        from courses.views.module_homework import _render_question_fragment

        _render_question_fragment.cache_clear()
        self.addCleanup(_render_question_fragment.cache_clear)
        self.homework.instructions_markdown = (
            "Read this intro.\n\n### Question 1: Pick one\n\n"
            "Visible **prompt**. <script>alert(1)</script>\n\n"
            "### Question 2: Magic\n\nHidden prompt.\n"
        )
        self.homework.save()
        with mock.patch("courses.registration.render_markdown", wraps=render_markdown) as render:
            intro = self.client.get(self.homework_page())
            self.assertContains(intro, "Read this intro.")
            self.assertFalse(any("prompt" in call.args[0] for call in render.call_args_list))
            _drop_process_caches()
            _drop_local_ttl_caches()
            step = self.client.get(self.homework_step_page(self.key(self.choice)))
            self.assertContains(step, "Visible <strong>prompt</strong>.")
            self.assertNotContains(step, "<script>alert(1)</script>")
            self.assertNotContains(step, FREE_FORM_KEY)
            self.assertEqual(
                [call.args[0] for call in render.call_args_list if "prompt" in call.args[0]],
                ["Visible **prompt**. <script>alert(1)</script>"],
            )

    def test_repeat_anonymous_stepped_module_homework_hits_page_cache_and_invalidates(
        self,
    ) -> None:
        from django.core.cache import caches

        step_url = self.homework_step_page(self.key(self.choice))
        self.assertEqual(resolve(step_url).url_name, "cohort_homework")

        first = self.client.get(step_url)
        self.assertEqual(first.status_code, 200)
        self.assertNotEqual(first.headers.get("X-Page-Cache"), "HIT")
        self.assertNotIn(FREE_FORM_KEY, first.content.decode())

        default_backend = caches["default"]
        with (
            mock.patch.object(default_backend, "get_many") as default_get_many,
            mock.patch.object(default_backend, "get") as default_get,
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
        ):
            second = self.client.get(step_url)

        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(primary, [])
        self.assertEqual(_app_queries(captured), [])
        default_get_many.assert_not_called()
        default_get.assert_not_called()
        self.assertEqual(second.content, first.content)

        self.choice.possible_answers = "Option alpha\nOption delta\nOption gamma"
        self.choice.save()
        invalidate_anonymous_page_cache(reason="courses.question", family="courses")
        with force_sync_render():
            refreshed = self.client.get(step_url)
        self.assertEqual(refreshed.status_code, 200)
        self.assertContains(refreshed, "Option delta")

    def test_worker_cold_anonymous_stepped_miss_skips_homework_404_query_and_batches_reads(
        self,
    ) -> None:
        from django.core.cache import caches

        step_url = self.homework_step_page(self.key(self.choice))
        self.client.get(self.homework_page())  # warm shared bundle + chrome
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        default_calls: list[list[str]] = []
        original_get_many = default_backend.get_many

        def spy_get_many(keys: Iterable[str], *args: Any, **kwargs: Any) -> Any:
            default_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch("core.page_cache.lookup_candidates", return_value=None),
            mock.patch.object(default_backend, "get_many", spy_get_many),
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
        ):
            response = self.client.get(step_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        queries = _app_queries(captured)
        self.assertEqual(queries, [])
        self.assertEqual(_reads_of(queries, "courses_homework"), 0)
        self.assertEqual(len(default_calls), 1, default_calls)
        batched = default_calls[0]
        self.assertTrue(any("module_homework_bundle" in key for key in batched), batched)
        self.assertTrue(any("site-announcement" in key for key in batched), batched)
        self.assertTrue(any("site-primary-navigation" in key for key in batched), batched)

    def test_worker_cold_signed_in_step_through_runs_zero_course_queries_and_one_default_batch(
        self,
    ) -> None:
        from django.core.cache import caches

        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)
        self.client.get(self.homework_page())  # warm bundle + LearnerState + chrome

        default_backend = caches["default"]
        anon_backend = caches["anonymous_pages"]
        original_get_many = default_backend.get_many
        step_urls = (
            self.homework_page(),
            self.homework_step_page(self.key(self.choice)),
            self.homework_step_page(self.key(self.free_form)),
            self.homework_step_page("review"),
        )
        for url in step_urls:
            _drop_process_caches()
            _drop_local_ttl_caches()
            default_calls: list[list[str]] = []

            def spy_get_many(
                keys: Iterable[str],
                *args: Any,
                _sink: list[list[str]] = default_calls,
                **kwargs: Any,
            ) -> Any:
                _sink.append(list(keys))
                return original_get_many(keys, *args, **kwargs)

            with (
                mock.patch.object(default_backend, "get_many", spy_get_many),
                mock.patch.object(anon_backend, "get_many") as anon_get_many,
                mock.patch.object(anon_backend, "get") as anon_get,
                mock.patch.object(anon_backend, "set") as anon_set,
                mock.patch.object(anon_backend, "set_many") as anon_set_many,
                primary_routing() as primary,
                CaptureQueriesContext(connection) as captured,
            ):
                response = self.client.get(url)

            self.assertEqual(response.status_code, 200, url)
            self.assertEqual(primary, [], url)
            self.assertEqual(self._non_auth_queries(captured), [], url)
            self.assertEqual(len(default_calls), 1, (url, default_calls))
            batched = default_calls[0]
            self.assertTrue(any("module_homework_bundle" in key for key in batched), batched)
            self.assertTrue(any("learner-state:" in key for key in batched), batched)
            anon_get_many.assert_not_called()
            anon_get.assert_not_called()
            anon_set.assert_not_called()
            anon_set_many.assert_not_called()

    def test_worker_cold_signed_in_submitted_and_practice_modes_run_zero_course_queries(
        self,
    ) -> None:
        from django.core.cache import caches

        default_backend = caches["default"]
        anon_backend = caches["anonymous_pages"]

        # 1. Practice mode (unenrolled signed-in reader with an upcoming live cohort).
        Cohort.objects.create(
            course=self.course,
            slug="llm-zoomcamp-2029",
            title="LLM Zoomcamp 2029",
            identifier="2029",
            year=2029,
            curriculum_format="shared",
            delivery_mode=DeliveryMode.LIVE,
            start_date=timezone.localdate() + timedelta(days=30),
        )
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        self.client.force_login(self.learner)
        self.client.get(self.homework_page())
        _drop_process_caches()
        _drop_local_ttl_caches()

        practice_calls: list[list[str]] = []
        original_get_many = default_backend.get_many

        def spy_practice(keys: Iterable[str], *args: Any, **kwargs: Any) -> Any:
            practice_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_practice),
            mock.patch.object(anon_backend, "get_many") as anon_get_many,
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
        ):
            practice_resp = self.client.get(self.homework_page())

        self.assertEqual(practice_resp.status_code, 200)
        self.assertEqual(practice_resp.context["embedded_mode"], "practice")
        self.assertEqual(primary, [])
        self.assertEqual(self._non_auth_queries(captured), [])
        self.assertEqual(len(practice_calls), 1, practice_calls)
        anon_get_many.assert_not_called()

        # 2. Submitted scored mode (enrolled learner with recorded submission + answers).
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=enrollment,
        )
        Answer.objects.create(
            submission=submission,
            question=self.choice,
            answer_text="2",
            is_correct=True,
        )
        self.client.get(self.homework_page())
        _drop_process_caches()
        _drop_local_ttl_caches()

        submitted_calls: list[list[str]] = []

        def spy_submitted(keys: Iterable[str], *args: Any, **kwargs: Any) -> Any:
            submitted_calls.append(list(keys))
            return original_get_many(keys, *args, **kwargs)

        with (
            mock.patch.object(default_backend, "get_many", spy_submitted),
            mock.patch.object(anon_backend, "get_many") as anon_get_many,
            primary_routing() as primary,
            CaptureQueriesContext(connection) as captured,
        ):
            submitted_resp = self.client.get(self.homework_page())

        self.assertEqual(submitted_resp.status_code, 200)
        self.assertEqual(submitted_resp.context["embedded_mode"], "submitted")
        self.assertEqual(primary, [])
        self.assertEqual(self._non_auth_queries(captured), [])
        self.assertEqual(len(submitted_calls), 1, submitted_calls)
        anon_get_many.assert_not_called()

    def test_module_homework_renders_localized_deadline_and_countdown_hooks(self) -> None:
        from datetime import UTC, datetime

        instant = datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC)
        self.homework.due_date = instant
        self.homework.state = "OP"
        self.homework.save(update_fields=["due_date", "state"])
        _drop_process_caches()
        _drop_local_ttl_caches()

        anon_body = self.client.get(self.homework_page()).content.decode()
        self.assertIn('data-local-deadline="schedule"', anon_body)
        self.assertIn(f'data-deadline="{instant.isoformat()}"', anon_body)
        self.assertIn("Mon 14 Dec 2026, 23:59", anon_body)
        self.assertIn("in your timezone", anon_body)
        self.assertIn("time_left.js", anon_body)

        self.learner.preferred_timezone = "Asia/Kolkata"
        self.learner.save(update_fields=["preferred_timezone"])
        self.client.force_login(self.learner)
        signed_in_body = self.client.get(self.homework_page()).content.decode()
        self.assertIn("Tue 15 Dec 2026, 05:29", signed_in_body)
        self.assertIn("GMT+05:30 Asia/Kolkata", signed_in_body)
        self.assertIn("account timezone", signed_in_body)

    def test_post_submit_primary_sql_and_cache_budget(self) -> None:
        from django.core.cache import caches

        Enrollment.objects.create(student=self.learner, course=self.homework.course)
        self.client.force_login(self.learner)
        page = self.client.get(self.homework_page())
        draft = page.context["embedded_draft"]
        # Seed the draft via autosave so the submit path reflects a normal
        # learner submission (draft row already present).
        self.client.post(
            self.save_url(self.key(self.choice)),
            {"answer": "2", "revision": "0", "draft_token": str(draft.token)},
        )
        submit = {
            "draft_token": str(draft.token),
            "intent": "submit",
            f"present-{self.key(self.choice)}": "1",
            f"answer-{self.key(self.choice)}": "2",
            f"present-{self.key(self.free_form)}": "1",
            f"answer-{self.key(self.free_form)}": FREE_FORM_KEY,
        }
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        cache_calls: list[str] = []
        originals = {
            name: getattr(default_backend, name)
            for name in ("get", "set", "delete", "get_many", "set_many", "delete_many")
        }

        def make_spy(name: str, fn: Any) -> Any:
            def spy(*args: Any, **kwargs: Any) -> Any:
                cache_calls.append(name)
                return fn(*args, **kwargs)

            return spy

        patches = [
            mock.patch.object(default_backend, name, make_spy(name, fn))
            for name, fn in originals.items()
        ]
        with CaptureQueriesContext(connection) as captured:
            for p in patches:
                p.start()
            try:
                response = self.client.post(self.homework_page(), submit)
            finally:
                for p in patches:
                    p.stop()

        self.assertEqual(response.status_code, 302)
        queries = [
            q["sql"]
            for q in captured.captured_queries
            if not q["sql"].startswith(
                ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT", "BEGIN")
            )
        ]
        first_write = next(
            (
                idx
                for idx, sql in enumerate(queries)
                if sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
            ),
            len(queries),
        )
        primary_sql = queries[first_write:]
        if transaction.get_connection().vendor == "postgresql":
            self.assertLessEqual(len(primary_sql), 4, primary_sql)
        else:
            self.assertLessEqual(len(primary_sql), 8, primary_sql)
            self.assertLessEqual(len(cache_calls), 8, cache_calls)
            self.assertEqual(cache_calls.count("set_many"), 1, cache_calls)

    def test_unseeded_post_submit_primary_sql_and_cache_budget(self) -> None:
        from django.core.cache import caches

        Enrollment.objects.create(student=self.learner, course=self.homework.course)
        self.client.force_login(self.learner)
        page = self.client.get(self.homework_page())
        draft = page.context["embedded_draft"]
        submit = {
            "draft_token": str(draft.token),
            "intent": "submit",
            f"present-{self.key(self.choice)}": "1",
            f"answer-{self.key(self.choice)}": "2",
            f"present-{self.key(self.free_form)}": "1",
            f"answer-{self.key(self.free_form)}": FREE_FORM_KEY,
        }
        _drop_process_caches()
        _drop_local_ttl_caches()

        default_backend = caches["default"]
        cache_calls: list[str] = []
        originals = {
            name: getattr(default_backend, name)
            for name in ("get", "set", "delete", "get_many", "set_many", "delete_many")
        }

        def make_spy(name: str, fn: Any) -> Any:
            def spy(*args: Any, **kwargs: Any) -> Any:
                cache_calls.append(name)
                return fn(*args, **kwargs)

            return spy

        patches = [
            mock.patch.object(default_backend, name, make_spy(name, fn))
            for name, fn in originals.items()
        ]
        with CaptureQueriesContext(connection) as captured:
            for p in patches:
                p.start()
            try:
                response = self.client.post(self.homework_page(), submit)
            finally:
                for p in patches:
                    p.stop()

        self.assertEqual(response.status_code, 302)
        queries = [
            q["sql"]
            for q in captured.captured_queries
            if not q["sql"].startswith(
                ("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT", "BEGIN")
            )
        ]
        first_write = next(
            (
                idx
                for idx, sql in enumerate(queries)
                if sql.startswith(("INSERT ", "UPDATE ", "DELETE "))
            ),
            len(queries),
        )
        primary_sql = queries[first_write:]
        if transaction.get_connection().vendor == "postgresql":
            self.assertLessEqual(len(primary_sql), 4, primary_sql)
        else:
            self.assertLessEqual(len(primary_sql), 8, primary_sql)
            self.assertLessEqual(len(cache_calls), 7, cache_calls)
            self.assertEqual(cache_calls.count("set_many"), 1, cache_calls)


class ModuleHomeworkPostAutocommitBudgetTests(TransactionTestCase):
    """Verify POST submit primary SQL and cache calls under production autocommit + router."""

    def setUp(self) -> None:
        from courses.models import Course, QuestionTypes, SharedCurriculum, SharedModule

        self.learner = get_user_model().objects.create_user(
            username="autocommit-learner",
            email="autocommit-learner@example.com",
            password="pw",
        )
        self.course = Course.objects.create(
            slug="auto-zoomcamp",
            title="Auto Zoomcamp",
            embedded_homework=True,
        )
        self.cohort = Cohort.objects.create(
            course=self.course,
            slug="auto-zoomcamp-2026",
            title="Auto Zoomcamp 2026",
            description="x",
            year=2026,
            start_date=timezone.localdate() - timedelta(days=5),
            end_date=timezone.localdate() + timedelta(days=30),
        )
        self.curriculum = SharedCurriculum.objects.create(course=self.course)
        self.module = SharedModule.objects.create(
            curriculum=self.curriculum,
            slug="week-1",
            title="Week 1",
            position=1,
            published=True,
        )
        self.homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=7),
            homework_url_field=False,
            learning_in_public_cap=0,
        )
        CohortSharedModule.objects.create(
            cohort=self.cohort,
            shared_module=self.module,
            terminal_homework=self.homework,
            position=1,
        )
        self.choice = Question.objects.create(
            homework=self.homework,
            text="Pick one",
            question_type=QuestionTypes.MULTIPLE_CHOICE.value,
            possible_answers="A\nB",
            correct_answer="2",
        )
        self.free_form = Question.objects.create(
            homework=self.homework,
            text="Explain",
            question_type=QuestionTypes.FREE_FORM.value,
            correct_answer=FREE_FORM_KEY,
        )
        Enrollment.objects.create(student=self.learner, course=self.cohort)

    def _page_url(self) -> str:
        from courses.services.module_homework import module_homework_path

        return module_homework_path(self.course, self.module)

    def _save_url(self, qkey: str) -> str:
        return reverse(
            "embedded_homework_answer",
            kwargs={"homework_id": self.homework.pk, "question_key": qkey},
        )

    def _run_submit_and_measure(
        self, *, seeded: bool, intent: str = "submit", public_links: str = ""
    ) -> tuple[list[str], list[str]]:
        from contextlib import nullcontext

        from django.conf import settings

        from accounts.tests.test_signin_phases import routed_statements
        from test_support.cache_calls import count_cache_calls

        client = self.client_class()
        client.force_login(self.learner)
        page = client.get(self._page_url())
        draft = page.context["embedded_draft"]
        k1 = f"q-{self.choice.pk}"
        k2 = f"q-{self.free_form.pk}"
        if seeded:
            from courses.views.homework_steps import assignment_key

            HomeworkDraft.objects.create(
                user=self.learner,
                assignment_key=assignment_key(self.homework),
                token=draft.token,
                revision=1,
                answers={k1: "2"},
                final_fields={},
                saved_at=timezone.now() - timedelta(seconds=10),
            )
        submit = {
            "draft_token": str(draft.token),
            "intent": intent,
            "learning-in-public": public_links,
            f"present-{k1}": "1",
            f"answer-{k1}": "2",
            f"present-{k2}": "1",
            f"answer-{k2}": FREE_FORM_KEY,
        }
        _drop_process_caches()
        _drop_local_ttl_caches()
        # In production, OperationalSetting / cb_config_setting are warm in-process.
        from course_management.observability.events import event_schema_version
        from courses.views.url_utils import absolute_public_base_url

        absolute_public_base_url("/")
        # The spy uses one physical database. In production telemetry's
        # configuration is explicitly read on the standby, even after writes.
        event_schema_version()
        relay = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}

        def primary_wal_lsn():
            # The routing spy has one physical server. Count the same WAL
            # statement ReadReplicaMiddleware uses on a real primary.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_wal_lsn()::text")
                return cursor.fetchone()[0]

        wal = (
            mock.patch("core.db_router.primary_wal_lsn", primary_wal_lsn)
            if transaction.get_connection().vendor == "postgresql"
            else nullcontext()
        )
        with (
            override_settings(COMMUNITY_BASE=relay),
            mock.patch("courses.services.module_homework._best_effort_submit"),
            wal,
            routed_statements() as statements,
            count_cache_calls() as cache_calls,
        ):
            response = client.post(self._page_url(), submit)
        self.assertEqual(response.status_code, 302)
        primary = [
            sql
            for sql in statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
            and (
                transaction.get_connection().vendor == "postgresql"
                or (
                    not sql.startswith(
                        'UPDATE "courses_homework" SET "id" = "courses_homework"."id"'
                    )
                    and "core_operationalsetting" not in sql
                    and "cb_config_setting" not in sql
                )
            )
        ]
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        return primary, default_ops

    def test_seeded_and_unseeded_autocommit_submit_within_primary_and_cache_budgets(self) -> None:
        from community_base.jobs.dispatch import hash_key, hash_payload
        from community_base.jobs.models import JobIntent

        from courses.views.homework_confirmation import (
            HOMEWORK_CONFIRMATION_HANDLER,
            homework_confirmation_idempotency_key,
        )

        sql_limit, cache_limit = (
            (2, 3) if transaction.get_connection().vendor == "postgresql" else (7, 7)
        )
        primary_unseeded, cache_unseeded = self._run_submit_and_measure(seeded=False)
        self.assertEqual(
            Submission.objects.filter(homework=self.homework, student=self.learner).count(),
            1,
        )
        self.assertLessEqual(len(primary_unseeded), sql_limit, primary_unseeded)
        self.assertLessEqual(len(cache_unseeded), cache_limit, cache_unseeded)
        self.assertEqual(
            JobIntent.objects.filter(handler=HOMEWORK_CONFIRMATION_HANDLER).count(),
            1,
        )

        submission = Submission.objects.get(student=self.learner)
        intent = JobIntent.objects.get(handler=HOMEWORK_CONFIRMATION_HANDLER)
        self.assertEqual(
            intent.key_hash, hash_key(homework_confirmation_idempotency_key(submission))
        )
        self.assertEqual(intent.payload_hash, hash_payload(intent.payload))

        Submission.objects.filter(pk=submission.pk).update(questions_score=4, total_score=4)
        Answer.objects.filter(submission=submission, question=self.choice).update(is_correct=True)
        primary_seeded, cache_seeded = self._run_submit_and_measure(seeded=True)
        self.assertLessEqual(len(primary_seeded), sql_limit, primary_seeded)
        self.assertLessEqual(len(cache_seeded), cache_limit, cache_seeded)
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())
        submission.refresh_from_db()
        self.assertEqual(submission.questions_score, 4)
        self.assertEqual(submission.total_score, 4)
        self.assertTrue(Answer.objects.get(submission=submission, question=self.choice).is_correct)
        self.assertEqual(Submission.objects.filter(student=self.learner).count(), 1)
        self.assertEqual(
            dict(
                Answer.objects.filter(submission=submission).values_list(
                    "question_id", "answer_text"
                )
            ),
            {self.choice.pk: "2", self.free_form.pk: FREE_FORM_KEY},
        )
        self.assertEqual(JobIntent.objects.filter(handler=HOMEWORK_CONFIRMATION_HANDLER).count(), 2)

    def test_first_post_enrolls_and_persists_both_confirmations(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL write transaction")
        from community_base.jobs.dispatch import hash_key, hash_payload
        from community_base.jobs.models import JobIntent

        from courses.services.module_homework import ENROLLMENT_CONFIRMATION_HANDLER
        from courses.views.homework_confirmation import HOMEWORK_CONFIRMATION_HANDLER

        Enrollment.objects.filter(student=self.learner).delete()
        primary, cache_ops = self._run_submit_and_measure(seeded=False)
        self.assertLessEqual(len(primary), 2, primary)
        self.assertLessEqual(len(cache_ops), 3, cache_ops)
        enrollment = Enrollment.objects.get(student=self.learner, course=self.cohort)
        self.assertTrue(bool(enrollment.display_name))
        submission = Submission.objects.get(student=self.learner, homework=self.homework)
        self.assertEqual(submission.enrollment_id, enrollment.pk)
        enr_intent = JobIntent.objects.get(handler=ENROLLMENT_CONFIRMATION_HANDLER)
        self.assertEqual(enr_intent.payload, {"enrollment_id": enrollment.pk})
        self.assertEqual(enr_intent.key_hash, hash_key(f"homework-enrollment:{enrollment.pk}"))
        self.assertEqual(enr_intent.payload_hash, hash_payload(enr_intent.payload))
        self.assertEqual(
            JobIntent.objects.get(handler=HOMEWORK_CONFIRMATION_HANDLER).payload["submission_id"],
            submission.pk,
        )

    def test_concurrent_autosave_rolls_back_the_submission_and_mail(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL draft compare and delete")
        from community_base.jobs.models import JobIntent

        from courses.services.module_homework import persist_module_submission

        def autosave_before_write(*args, **kwargs):
            other = connection.copy()
            try:
                with other.cursor() as cursor:
                    cursor.execute(
                        "UPDATE cb_homework_steps_homeworkdraft SET revision = revision + 1 "
                        "WHERE user_id = %s",
                        [self.learner.pk],
                    )
            finally:
                other.close()
            return persist_module_submission(*args, **kwargs)

        with mock.patch(
            "courses.views.module_homework.persist_module_submission",
            side_effect=autosave_before_write,
        ):
            self._run_submit_and_measure(seeded=True)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())
        self.assertFalse(JobIntent.objects.exists())
        self.assertEqual(HomeworkDraft.objects.get(user=self.learner).revision, 2)

    def test_draft_save_stays_within_the_post_budget(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL request budget")
        primary, cache_ops = self._run_submit_and_measure(seeded=False, intent="save")
        self.assertLessEqual(len(primary), 2, primary)
        self.assertLessEqual(len(cache_ops), 2, cache_ops)
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())
        self.assertEqual(HomeworkDraft.objects.get(user=self.learner).revision, 2)

    def test_stepped_module_post_dispatches_directly_within_sql_and_cache_budget(self) -> None:
        """POST /courses/<slug>/<module>/homework/<step> skips cohort homework_detail_objects."""
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL request budget")
        from accounts.tests.test_signin_phases import routed_statements
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
        from course_management.observability.events import event_schema_version
        from courses.services.module_homework import module_homework_step_path
        from courses.views.url_utils import absolute_public_base_url
        from test_support.cache_calls import count_cache_calls

        client = self.client_class()
        client.force_login(self.learner)
        page = client.get(self._page_url())
        draft = page.context["embedded_draft"]
        k1 = f"q-{self.choice.pk}"
        step_url = module_homework_step_path(self.course, self.module, k1)
        _drop_process_caches()
        _drop_local_ttl_caches()
        absolute_public_base_url("/")
        event_schema_version()

        def fail_if_wal_queried() -> str:
            raise AssertionError("Expected note_primary_autocommit_lsn to avoid primary_wal_lsn()")

        with (
            mock.patch("core.db_router.primary_wal_lsn", fail_if_wal_queried),
            routed_statements() as statements,
            count_cache_calls() as cache_calls,
        ):
            response = client.post(
                step_url,
                {
                    "draft_token": str(draft.token),
                    "intent": "save",
                    "next_step": "review",
                    f"present-{k1}": "1",
                    f"answer-{k1}": "2",
                },
            )

        self.assertEqual(response.status_code, 302)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        all_sql = [
            sql
            for _, sql in statements.statements
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        primary_sql = [
            sql
            for sql in statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        anon_ops = [op for op in cache_calls.calls if op.startswith("anonymous_pages.")]
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        self.assertEqual(anon_ops, [])
        self.assertFalse(any("homework_page_objects" in k for k in cache_calls.keys), cache_calls)
        self.assertLessEqual(len(all_sql), 5, all_sql)
        self.assertEqual(len(primary_sql), 1, primary_sql)
        self.assertLessEqual(len(default_ops), 2, default_ops)
        self.assertEqual(HomeworkDraft.objects.get(user=self.learner).answers[k1], "2")

    def test_autosave_conflict_uses_the_guarded_write_only(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL guarded autosave")
        import uuid

        from django.core.cache import caches

        from accounts.tests.test_signin_phases import routed_statements
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
        from core.ttl_cache import clear_all_ttl_caches

        self.client.force_login(self.learner)
        key = f"q-{self.choice.pk}"
        url = self._save_url(key)
        token = str(uuid.uuid4())
        for revision in (0, 1):
            response = self.client.post(
                url, {"draft_token": token, "revision": revision, "answer": "2"}
            )
            self.assertEqual(response.json(), {"saved": True, "revision": revision + 1})
        for cold in (False, True):
            for revision, posted_token in ((0, token), (1, token), (2, str(uuid.uuid4()))):
                with self.subTest(cold=cold, revision=revision):
                    if cold:
                        _drop_process_caches()
                        _drop_local_ttl_caches()
                        clear_all_ttl_caches()
                        caches["default"].clear()
                    self.client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
                    with routed_statements() as queries:
                        response = self.client.post(
                            url, {"draft_token": posted_token, "revision": revision, "answer": "1"}
                        )
                    self.assertEqual(response.status_code, 409)
                    self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
                    self.assertEqual(len(queries.primary), 1, queries.primary)
                    self.assertLessEqual(len(queries.statements), 3, queries.statements)
            invalid = self.client.post(
                url, {"draft_token": token, "revision": 1, "answer": "unknown-option"}
            )
            self.assertEqual(invalid.status_code, 400)
        draft = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual((draft.revision, draft.answers), (2, {key: "2"}))

    def test_fully_cold_module_homework_submit_and_step_save_meet_budgets(self) -> None:
        """Fully cold (L1+L2 cleared, non-colliding PKs) module POSTs run <=5 SQL / 1 dbp / <=2c."""
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL request budget")
        import uuid

        from django.core.cache import caches

        from accounts.tests.test_signin_phases import routed_statements
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE
        from core.ttl_cache import clear_all_ttl_caches
        from course_management.observability.events import event_schema_version
        from courses.services.module_homework import module_homework_step_path
        from courses.views.url_utils import absolute_public_base_url
        from test_support.cache_calls import count_cache_calls

        # Ensure Question PKs do not coincide with SharedModule PK (regression for nested OuterRef).
        other_hw = Homework.objects.create(
            course=self.cohort,
            slug="padding-hw",
            title="Padding Homework",
            due_date=timezone.now() + timedelta(days=7),
        )
        for idx in range(5):
            Question.objects.create(
                homework=other_hw,
                text=f"Pad {idx}",
                question_type="FF",
                answer_type="ANY",
            )
        high_pk_q = Question.objects.create(
            homework=self.homework,
            text="High PK question",
            question_type="FF",
            answer_type="EXS",
            correct_answer="high-pk-ok",
        )
        self.assertNotEqual(high_pk_q.pk, self.module.pk)

        def flush_both_tiers() -> None:
            _drop_process_caches()
            _drop_local_ttl_caches()
            clear_all_ttl_caches()
            caches["default"].clear()
            caches["anonymous_pages"].clear()
            absolute_public_base_url("/")
            event_schema_version()

        def fail_if_wal_queried() -> str:
            raise AssertionError("Expected note_primary_autocommit_lsn to avoid primary_wal_lsn()")

        def primary_wal_lsn() -> str:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_current_wal_lsn()::text")
                return cursor.fetchone()[0]

        client = self.client_class()
        client.force_login(self.learner)
        tok = str(uuid.uuid4())
        k1 = f"q-{self.choice.pk}"
        k2 = f"q-{self.free_form.pk}"
        k3 = f"q-{high_pk_q.pk}"
        step_url = module_homework_step_path(self.course, self.module, k1)
        draft_url = reverse(
            "embedded_homework_answer",
            kwargs={"homework_id": self.homework.pk, "question_key": k1},
        )

        # 0. Autocommit cold draft autosave (L1+L2 cleared): 3 SQL / 1 dbp / <=2c, 0 WAL SQL.
        flush_both_tiers()
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        with (
            mock.patch("core.db_router.primary_wal_lsn", fail_if_wal_queried),
            routed_statements() as draft_statements,
            count_cache_calls() as draft_cache,
        ):
            draft_resp = client.post(
                draft_url,
                {"draft_token": tok, "revision": "0", "answer": "2"},
            )
        self.assertEqual(draft_resp.status_code, 200, draft_resp.content)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, draft_resp.cookies)
        draft_all_sql = [
            sql
            for _, sql in draft_statements.statements
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        draft_primary = [
            sql
            for sql in draft_statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        draft_default_ops = [op for op in draft_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(draft_all_sql), 3, draft_all_sql)
        self.assertEqual(len(draft_primary), 1, draft_primary)
        self.assertLessEqual(len(draft_default_ops), 2, draft_default_ops)

        # 1. Fully cold stepped save POST /courses/<slug>/<module>/homework/<step>
        flush_both_tiers()
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        with (
            mock.patch("core.db_router.primary_wal_lsn", fail_if_wal_queried),
            routed_statements() as step_statements,
            count_cache_calls() as step_cache,
        ):
            step_resp = client.post(
                step_url,
                {
                    "draft_token": tok,
                    "intent": "save",
                    "next_step": "review",
                    f"present-{k2}": "1",
                    f"answer-{k2}": FREE_FORM_KEY,
                },
            )
        self.assertEqual(step_resp.status_code, 302)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, step_resp.cookies)
        step_all_sql = [
            sql
            for _, sql in step_statements.statements
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        step_primary = [
            sql
            for sql in step_statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        step_default_ops = [op for op in step_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(step_all_sql), 5, step_all_sql)
        self.assertEqual(len(step_primary), 1, step_primary)
        self.assertLessEqual(len(step_default_ops), 2, step_default_ops)

        # 2. Fully cold module submit POST /courses/<slug>/<module>/homework
        flush_both_tiers()
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        relay = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        with (
            override_settings(COMMUNITY_BASE=relay),
            mock.patch("courses.services.module_homework._best_effort_submit"),
            mock.patch("core.db_router.primary_wal_lsn", primary_wal_lsn),
            routed_statements() as sub_statements,
            count_cache_calls() as sub_cache,
        ):
            sub_resp = client.post(
                self._page_url(),
                {
                    "draft_token": tok,
                    "intent": "submit",
                    f"present-{k1}": "1",
                    f"answer-{k1}": "2",
                    f"present-{k2}": "1",
                    f"answer-{k2}": FREE_FORM_KEY,
                    f"present-{k3}": "1",
                    f"answer-{k3}": "high-pk-ok",
                },
            )
        self.assertEqual(sub_resp.status_code, 302)
        sub_all_sql = [
            sql
            for _, sql in sub_statements.statements
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        sub_primary = [
            sql
            for sql in sub_statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        sub_default_ops = [op for op in sub_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(sub_all_sql), 6, sub_all_sql)
        self.assertLessEqual(len(sub_primary), 2, sub_primary)
        self.assertLessEqual(len(sub_default_ops), 2, sub_default_ops)
        submission = Submission.objects.get(homework=self.homework, student=self.learner)
        self.assertEqual(
            dict(
                Answer.objects.filter(submission=submission).values_list(
                    "question_id", "answer_text"
                )
            ),
            {
                self.choice.pk: "2",
                self.free_form.pk: FREE_FORM_KEY,
                high_pk_q.pk: "high-pk-ok",
            },
        )

        # 3. Autocommit fully cold classic cohort submit POST /courses/<slug>/<cohort>/homework/<hw>
        self.course.embedded_homework = False
        self.course.save(update_fields=["embedded_homework"])
        Submission.objects.filter(homework=self.homework, student=self.learner).delete()
        cohort_url = reverse(
            "cohort_homework",
            args=[self.course.slug, self.cohort.identifier, self.homework.slug],
        )
        flush_both_tiers()
        client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        with (
            override_settings(COMMUNITY_BASE=relay),
            mock.patch("courses.services.module_homework._best_effort_submit"),
            mock.patch("core.db_router.primary_wal_lsn", fail_if_wal_queried),
            routed_statements() as cohort_statements,
            count_cache_calls() as cohort_cache,
        ):
            cohort_resp = client.post(
                cohort_url,
                {
                    f"answer_{self.choice.pk}": "2",
                    f"answer_{self.free_form.pk}": FREE_FORM_KEY,
                    f"answer_{high_pk_q.pk}": "high-pk-ok",
                },
            )
        self.assertEqual(cohort_resp.status_code, 302)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, cohort_resp.cookies)
        cohort_all_sql = [
            sql
            for _, sql in cohort_statements.statements
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        cohort_primary = [
            sql
            for sql in cohort_statements.primary
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        cohort_default_ops = [op for op in cohort_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(cohort_all_sql), 5, cohort_all_sql)
        self.assertEqual(len(cohort_primary), 1, cohort_primary)
        self.assertLessEqual(len(cohort_default_ops), 2, cohort_default_ops)

    def test_duplicate_public_link_keeps_the_draft_without_a_submission(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL validation inputs")
        used_url = "https://example.com/learning-note"
        self.homework.learning_in_public_cap = 2
        self.homework.save(update_fields=["learning_in_public_cap"])
        earlier = Homework.objects.create(
            course=self.cohort,
            slug="earlier-homework",
            title="Earlier homework",
            due_date=timezone.now(),
        )
        Submission.objects.create(
            homework=earlier,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner, course=self.cohort),
            learning_in_public_links=[used_url],
        )
        self._run_submit_and_measure(seeded=False, public_links=used_url)
        self.assertFalse(
            Submission.objects.filter(homework=self.homework, student=self.learner).exists()
        )
        self.assertEqual(
            HomeworkDraft.objects.get(user=self.learner).answers["learning-in-public"], used_url
        )
