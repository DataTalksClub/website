from datetime import timedelta

from django.urls import reverse
from django.utils import timezone

from courses.admin.homework import QuestionForm
from courses.models import (
    AnswerTypes,
    Enrollment,
    HomeworkState,
    Question,
    QuestionTypes,
    User,
)
from studio_courses.tests.homework_view_base import HomeworkStudioCoursesViewTestBase


class HomeworkStudioCoursesSubmissionViewTests(HomeworkStudioCoursesViewTestBase):
    def test_homework_submissions_redirect_from_courses(self):
        """Homework submissions redirect to the Studio course workspace."""
        self.client.login(username="admin@test.com", password="admin123")
        url = reverse(
            "cohort_homework_submissions",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/studio/courses/", response.url)

    def test_studio_courses_homework_submissions_staff_allowed(self):
        """Test that staff users can view homework submissions in Studio Courses"""
        self.client.login(username="admin@test.com", password="admin123")
        url = reverse(
            "studio_courses_homework_submissions",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.homework.title)

    def test_studio_courses_homework_submissions_hides_answer_previews(self):
        """Submission lists stay compact and link to the edit page."""
        answer_text = "This long answer should only be visible after opening the submission."
        submission = self.create_submission_with_answer_preview(answer_text)

        self.login_admin()

        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(submissions_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "This long answer should only")
        self.assertContains(response, "Open")
        edit_url = self.homework_submission_edit_url(submission)
        self.assertContains(
            response,
            edit_url,
        )

    def test_studio_courses_homework_submissions_shows_course_actions(self):
        """Homework submissions page exposes the same homework actions as course admin."""
        self.login_admin()

        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(submissions_url)

        self.assertEqual(response.status_code, 200)
        self.assert_homework_submission_actions(response)

    def test_correct_answers_panel_labels_the_question_type(self):
        """Multiple choice and checkbox questions both render as checkboxes in the
        correct answers panel, so each question must name its own type."""
        self.create_multiple_choice_question()
        self.create_multiple_choice_question(
            text="Which steps did you complete?",
            question_type=QuestionTypes.CHECKBOXES.value,
            possible_answers="Loading\nAnalysis\nTraining",
            correct_answer="1,2",
        )
        self.create_free_form_question()

        self.login_admin()

        response = self.client.get(self.studio_courses_homework_submissions_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Multiple Choice")
        self.assertContains(response, "Checkboxes")
        self.assertContains(response, "Free Form")


class HomeworkStudioCoursesActionRedirectTests(HomeworkStudioCoursesViewTestBase):
    def test_homework_actions_can_redirect_back_to_homework_submissions(
        self,
    ):
        self.login_admin()
        submissions_url = self.studio_courses_homework_submissions_url()

        response = self.post_homework_action_to_submissions(
            "studio_courses_homework_set_correct_answers"
        )
        self.assertRedirects(response, submissions_url)

        response = self.post_homework_action_to_submissions(
            "studio_courses_homework_clear_correct_answers"
        )
        self.assertRedirects(response, submissions_url)

    def test_homework_actions_ignore_unsafe_next_redirects(self):
        self.client.login(username="admin@test.com", password="admin123")
        action_url = reverse(
            "studio_courses_homework_set_correct_answers",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )

        response = self.client.post(action_url, {"next": "https://example.com/"})

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)


class HomeworkStudioCoursesExtendDeadlineTests(HomeworkStudioCoursesViewTestBase):
    def extend_deadline_url(self):
        return self.homework_action_url("studio_courses_homework_extend_deadline")

    def test_extend_deadline_moves_due_date(self):
        self.login_admin()
        original_due_date = self.homework.due_date

        response = self.client.post(self.extend_deadline_url(), {"days": 3}, follow=True)

        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(
            self.homework.due_date,
            original_due_date + timedelta(days=3),
        )

    def test_extend_deadline_can_redirect_back_to_submissions(self):
        self.login_admin()
        submissions_url = self.studio_courses_homework_submissions_url()

        response = self.client.post(
            self.extend_deadline_url(),
            {"days": 7, "next": submissions_url},
        )

        self.assertRedirects(response, submissions_url)

    def test_extend_deadline_rejects_invalid_days(self):
        self.login_admin()
        original_due_date = self.homework.due_date

        response = self.client.post(self.extend_deadline_url(), {"days": 5})

        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.due_date, original_due_date)

    def test_extend_deadline_not_allowed_when_scored(self):
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save(update_fields=["state"])
        self.login_admin()
        original_due_date = self.homework.due_date

        response = self.client.post(self.extend_deadline_url(), {"days": 3})

        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.due_date, original_due_date)


class HomeworkStudioCoursesSearchTests(HomeworkStudioCoursesViewTestBase):
    def test_enrollments_search_finds_records_beyond_first_page(self):
        """Enrollment search is server-side, not limited to the visible page."""
        for index in range(30):
            user = User.objects.create_user(
                username=f"student-{index:02d}",
                email=f"student-{index:02d}@example.com",
                password="test",
            )
            Enrollment.objects.create(
                student=user,
                course=self.course,
                display_name=f"Student {index:02d}",
            )

        self.client.login(username="admin@test.com", password="admin123")
        enrollments_url = reverse(
            "studio_courses_enrollments",
            kwargs={"course_slug": self.course.slug},
        )
        response = self.client.get(
            enrollments_url,
            {"q": "student-29"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "student-29@example.com")
        self.assertNotContains(response, "student-00@example.com")

    def test_homework_submission_search_finds_records_beyond_first_page(
        self,
    ):
        """Homework submission search is server-side across all submissions."""
        self.create_homework_search_submissions(30)

        self.client.login(username="admin@test.com", password="admin123")
        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(
            submissions_url,
            {"q": "hw-student-29"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hw-student-29@example.com")
        self.assertNotContains(response, "hw-student-00@example.com")


class HomeworkStudioCoursesScoringActionTests(HomeworkStudioCoursesViewTestBase):
    def test_homework_score_queues_background_job(self):
        """Scoring returns immediately and queues a durable worker job."""
        from community_base.jobs.models import JobIntent

        from courses.scoring_jobs import HOMEWORK_SCORE_HANDLER

        self.homework.due_date = timezone.now() - timedelta(hours=1)
        self.homework.save(update_fields=["due_date"])
        self.client.login(username="admin@test.com", password="admin123")
        url = reverse(
            "studio_courses_homework_score",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.post(url, follow=True)

        # Should redirect to course admin page
        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)

        # Check that a message was added
        messages = list(response.context["messages"])
        messages_count = len(messages)
        self.assertEqual(messages_count, 1)
        self.assertIn("queued", str(messages[0]).lower())
        # The heavy work is a durable intent, not inline scoring.
        self.assertTrue(JobIntent.objects.filter(handler=HOMEWORK_SCORE_HANDLER).exists())
        # State is unchanged until the worker runs.
        self.homework.refresh_from_db()
        self.assertNotEqual(self.homework.state, HomeworkState.SCORED.value)

    def test_homework_notify_scores_queues_background_job(self):
        """The notify action queues mail fan-out instead of sending inline."""
        from community_base.jobs.models import JobIntent

        from courses.scoring_jobs import HOMEWORK_NOTIFY_HANDLER

        self.homework.state = HomeworkState.SCORED.value
        self.homework.save(update_fields=["state"])
        self.login_admin()
        url = reverse(
            "studio_courses_homework_notify_scores",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )

        response = self.client.post(url, follow=True)

        self.assertRedirects(response, self.studio_courses_course_url())
        self.assertTrue(JobIntent.objects.filter(handler=HOMEWORK_NOTIFY_HANDLER).exists())
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)

    def test_homework_notify_scores_requires_scored_homework(self):
        """Notifying an unscored homework warns and queues nothing."""
        from community_base.jobs.models import JobIntent

        from courses.scoring_jobs import HOMEWORK_NOTIFY_HANDLER

        self.homework.state = HomeworkState.OPEN.value
        self.homework.save(update_fields=["state"])
        self.login_admin()
        url = reverse(
            "studio_courses_homework_notify_scores",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )

        response = self.client.post(url, follow=True)

        self.assertRedirects(response, self.studio_courses_course_url())
        self.assertFalse(JobIntent.objects.filter(handler=HOMEWORK_NOTIFY_HANDLER).exists())
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)

    def test_course_admin_shows_most_frequent_answer_action(self):
        self.create_homework_submission()

        response = self.studio_courses_course_response()

        self.assertEqual(response.status_code, 200)
        self.assert_homework_submission_actions(response)

    def test_homework_set_correct_answers_uses_most_frequent_answer(
        self,
    ):
        question = self.create_multiple_choice_question(
            text="Pick one",
            possible_answers="A\nB\nC",
            correct_answer="",
        )
        self.create_homework_answer_frequency(question, ["2", "2", "1"])

        self.login_admin()
        action_url = self.homework_action_url("studio_courses_homework_set_correct_answers")
        response = self.client.post(
            action_url,
            follow=True,
        )

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        question.refresh_from_db()
        self.assertEqual(question.correct_answer, "2")
        messages = list(response.context["messages"])
        messages_count = len(messages)
        self.assertEqual(messages_count, 1)

    def test_homework_clear_correct_answers_removes_all_correct_answers(
        self,
    ):
        first_question = self.create_multiple_choice_question(
            text="Pick one",
            possible_answers="A\nB\nC",
            correct_answer="2",
        )
        second_question = Question.objects.create(
            homework=self.homework,
            text="Explain",
            question_type=QuestionTypes.FREE_FORM.value,
            correct_answer="expected answer",
        )

        self.login_admin()
        action_url = self.homework_action_url("studio_courses_homework_clear_correct_answers")
        response = self.client.post(
            action_url,
            follow=True,
        )

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        first_question.refresh_from_db()
        second_question.refresh_from_db()
        self.assertEqual(first_question.correct_answer, "")
        self.assertEqual(second_question.correct_answer, "")
        messages = list(response.context["messages"])
        messages_count = len(messages)
        self.assertEqual(messages_count, 1)


class HomeworkStudioCoursesRescoreTests(HomeworkStudioCoursesViewTestBase):
    def setUp(self):
        super().setUp()
        self.homework.due_date = timezone.now() - timedelta(hours=1)
        self.homework.state = HomeworkState.SCORED.value
        self.homework.save()
        self.create_free_form_question()

    def test_submissions_page_shows_rescore_for_scored_homework(self):
        self.login_admin()
        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(submissions_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Rescore")
        self.assertNotContains(response, "Score submissions")

    def test_submissions_page_shows_score_for_unscored_homework(self):
        self.homework.state = HomeworkState.OPEN.value
        self.homework.save(update_fields=["state"])
        self.login_admin()
        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(submissions_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Score submissions")
        self.assertNotContains(response, "Rescore")

    def test_submissions_page_shows_correct_answers_section(self):
        self.create_free_form_question()
        self.login_admin()
        submissions_url = self.studio_courses_homework_submissions_url()
        response = self.client.get(submissions_url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Correct answers")
        self.assertContains(response, "Save answers")

    def test_rescore_reruns_scoring(self):
        self.login_admin()
        url = reverse(
            "studio_courses_homework_rescore",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.post(url, follow=True)

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("queued", messages[0].message.lower())

    def test_rescore_warns_for_unscored_homework(self):
        self.homework.state = HomeworkState.OPEN.value
        self.homework.save()
        self.login_admin()
        url = reverse(
            "studio_courses_homework_rescore",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.post(url, follow=True)

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("not scored", messages[0].message.lower())


class HomeworkStudioCoursesInlineAnswersTests(HomeworkStudioCoursesViewTestBase):
    def setUp(self):
        super().setUp()
        self.question1 = self.create_free_form_question()
        self.question2 = self.create_multiple_choice_question()

    def submissions_url(self):
        return reverse(
            "studio_courses_homework_submissions",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )

    def test_submissions_page_renders_answer_fields(self):
        self.login_admin()
        response = self.client.get(self.submissions_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.question1.text)
        self.assertContains(response, self.question2.text)
        self.assertContains(
            response,
            f'name="correct_answer_{self.question1.id}"',
        )
        self.assertContains(
            response,
            f'name="answer_type_{self.question1.id}"',
        )

    def test_save_answers_updates_questions(self):
        self.login_admin()
        save_url = reverse(
            "studio_courses_homework_save_answers",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.post(
            save_url,
            {
                f"correct_answer_{self.question1.id}": "99",
                f"answer_type_{self.question1.id}": AnswerTypes.CONTAINS_STRING.value,
                f"correct_answer_{self.question2.id}": "3",
                f"answer_type_{self.question2.id}": "",
            },
            follow=True,
        )

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        self.question1.refresh_from_db()
        self.question2.refresh_from_db()
        self.assertEqual(self.question1.correct_answer, "99")
        self.assertEqual(self.question1.answer_type, AnswerTypes.CONTAINS_STRING.value)
        self.assertEqual(self.question2.correct_answer, "3")
        self.assertIsNone(self.question2.answer_type)
        messages = list(response.context["messages"])
        self.assertEqual(len(messages), 1)
        self.assertIn("updated", messages[0].message.lower())

    def test_numeric_answer_types_are_absent_from_studio_and_admin_forms(self):
        self.login_admin()
        response = self.client.get(self.submissions_url())
        self.assertNotContains(response, '<option value="FLT"')
        self.assertNotContains(response, '<option value="INT"')
        self.assertContains(response, '<option value="ANY"')
        self.assertContains(response, '<option value="EXS"')
        self.assertContains(response, '<option value="CTS"')

        admin_select = str(QuestionForm()["answer_type"])
        self.assertNotIn('<option value="FLT"', admin_select)
        self.assertNotIn('<option value="INT"', admin_select)
        self.assertIn('<option value="ANY"', admin_select)
        self.assertIn('<option value="EXS"', admin_select)
        self.assertIn('<option value="CTS"', admin_select)

    def test_studio_rejects_retired_answer_type_without_updating_any_question(self):
        self.login_admin()
        later_question = self.create_free_form_question()
        save_url = self.homework_action_url("studio_courses_homework_save_answers")
        for obsolete_type in ("FLT", "INT"):
            with self.subTest(obsolete_type=obsolete_type):
                response = self.client.post(
                    save_url,
                    {
                        f"correct_answer_{self.question1.pk}": "99",
                        f"answer_type_{self.question1.pk}": AnswerTypes.CONTAINS_STRING.value,
                        f"correct_answer_{self.question2.pk}": "3",
                        f"correct_answer_{later_question.pk}": "42",
                        f"answer_type_{later_question.pk}": obsolete_type,
                    },
                    follow=True,
                )
                self.assertRedirects(response, self.submissions_url())
                self.assertContains(response, "Use multiple choice for numeric answers.")
                self.question1.refresh_from_db()
                self.question2.refresh_from_db()
                later_question.refresh_from_db()
                self.assertEqual(self.question1.correct_answer, "4")
                self.assertEqual(self.question1.answer_type, AnswerTypes.EXACT_STRING.value)
                self.assertEqual(self.question2.correct_answer, "2")
                self.assertEqual(later_question.correct_answer, "4")
                self.assertEqual(later_question.answer_type, AnswerTypes.EXACT_STRING.value)

    def test_admin_rejects_retired_answer_types_when_creating_or_editing_questions(self):
        for obsolete_type in ("FLT", "INT"):
            for instance in (None, self.question1):
                with self.subTest(obsolete_type=obsolete_type, editing=instance is not None):
                    form = QuestionForm(
                        data={
                            "homework": self.homework.pk,
                            "text": "Question",
                            "question_type": QuestionTypes.FREE_FORM.value,
                            "answer_type": obsolete_type,
                            "correct_answer": "42",
                            "scores_for_correct_answer": 1,
                        },
                        instance=instance,
                    )
                    self.assertFalse(form.is_valid())
                    self.assertEqual(form.errors.as_data()["answer_type"][0].code, "invalid_choice")

    def test_save_choice_answers_ignores_the_hidden_empty_input(self):
        # CMP c2df172: the browser posts the hidden empty field too; it used
        # to be stored as ",1,3" and every checkbox rendered cleared.
        cb_question = Question.objects.create(
            homework=self.homework,
            text="Select all that apply",
            question_type=QuestionTypes.CHECKBOXES.value,
            possible_answers="Alpha\nBeta\nGamma",
            correct_answer="",
            scores_for_correct_answer=1,
        )
        self.login_admin()
        save_url = reverse(
            "studio_courses_homework_save_answers",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        self.client.post(
            save_url,
            {
                f"correct_answer_{self.question1.id}": "4",
                f"answer_type_{self.question1.id}": AnswerTypes.CONTAINS_STRING.value,
                f"correct_answer_{self.question2.id}": ["", "2"],
                f"correct_answer_{cb_question.id}": ["", "3", "1"],
            },
        )

        cb_question.refresh_from_db()
        self.question2.refresh_from_db()
        self.assertEqual(cb_question.correct_answer, "1,3")
        self.assertEqual(self.question2.correct_answer, "2")
        response = self.client.get(self.submissions_url())
        self.assertContains(response, f'id="correct_answer_{cb_question.id}_1"')
        self.assertEqual(cb_question.get_correct_answer_indices(), {1, 3})

    def test_legacy_blank_segment_answer_still_parses(self):
        self.question2.correct_answer = ",2"
        self.question2.save()

        self.assertEqual(self.question2.get_correct_answer_indices(), {2})
        self.assertEqual(self.question2.zero_based_correct_answer_indices(), [1])
        self.login_admin()
        response = self.client.get(self.submissions_url())
        self.assertContains(response, "checked")

    def test_submissions_page_renders_checkboxes_for_choice_question(self):
        self.login_admin()
        response = self.client.get(self.submissions_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="checkbox"')
        self.assertContains(response, "London")
        self.assertContains(response, "Paris")
        self.assertContains(response, "Berlin")

    def test_submissions_page_pre_checks_correct_choice(self):
        self.question2.correct_answer = "2"
        self.question2.save()
        self.login_admin()
        response = self.client.get(self.submissions_url())
        self.assertContains(response, 'value="2"')
        self.assertContains(response, "2. Paris")
        self.assertContains(response, "checked")

    def test_save_choice_answers_with_multiple_selections(self):
        cb_question = Question.objects.create(
            homework=self.homework,
            text="Select all that apply",
            question_type=QuestionTypes.CHECKBOXES.value,
            possible_answers="Alpha\nBeta\nGamma",
            correct_answer="",
            scores_for_correct_answer=1,
        )
        self.login_admin()
        save_url = reverse(
            "studio_courses_homework_save_answers",
            kwargs={
                "course_slug": self.course.slug,
                "homework_slug": self.homework.slug,
            },
        )
        response = self.client.post(
            save_url,
            {
                f"correct_answer_{self.question1.id}": "4",
                f"answer_type_{self.question1.id}": AnswerTypes.CONTAINS_STRING.value,
                f"correct_answer_{self.question2.id}": "2",
                f"correct_answer_{cb_question.id}": ["1", "3"],
            },
            follow=True,
        )

        course_url = self.studio_courses_course_url()
        self.assertRedirects(response, course_url)
        cb_question.refresh_from_db()
        self.assertEqual(cb_question.correct_answer, "1,3")

    def test_studio_courses_homework_open_opens_closed_homework(self):
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save(update_fields=["state"])
        self.login_admin()

        course_response = self.studio_courses_course_response()
        open_url = self.homework_action_url("studio_courses_homework_open")
        self.assertContains(course_response, open_url)

        response = self.client.post(open_url, follow=True)
        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.OPEN.value)

    def test_studio_courses_homework_close_closes_open_homework_without_submissions(self):
        self.homework.state = HomeworkState.OPEN.value
        self.homework.save(update_fields=["state"])
        self.login_admin()

        close_url = self.homework_action_url("studio_courses_homework_close")
        response = self.client.post(close_url, follow=True)
        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.CLOSED.value)

    def test_studio_courses_homework_close_refuses_homework_with_submissions(self):
        self.homework.state = HomeworkState.OPEN.value
        self.homework.save(update_fields=["state"])
        self.create_homework_submission()
        self.login_admin()

        close_url = self.homework_action_url("studio_courses_homework_close")
        response = self.client.post(close_url, follow=True)
        self.assertRedirects(response, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.OPEN.value)

    def test_studio_courses_homework_open_and_close_require_post_and_staff(self):
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save(update_fields=["state"])
        self.login_admin()

        open_url = self.homework_action_url("studio_courses_homework_open")
        close_url = self.homework_action_url("studio_courses_homework_close")

        get_open = self.client.get(open_url)
        self.assertRedirects(get_open, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.CLOSED.value)

        self.homework.state = HomeworkState.OPEN.value
        self.homework.save(update_fields=["state"])
        get_close = self.client.get(close_url)
        self.assertRedirects(get_close, self.studio_courses_course_url())
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.OPEN.value)

        self.client.logout()
        non_staff = User.objects.create_user(
            username="learner-open-close",
            email="learner-open-close@test.com",
            password="password123",
        )
        self.client.force_login(non_staff)
        post_close = self.client.post(close_url)
        self.assertIn(post_close.status_code, (302, 403))
        self.homework.refresh_from_db()
        self.assertEqual(self.homework.state, HomeworkState.OPEN.value)
