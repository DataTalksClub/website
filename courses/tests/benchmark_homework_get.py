"""Opt-in SQLite GET profile, with timing and profiling in separate passes.

DJANGO_SETTINGS_MODULE=website.settings.test uv run python manage.py test \
    courses.tests.benchmark_homework_get
"""

import cProfile
import pstats
from statistics import median, quantiles
from time import perf_counter, thread_time
from unittest.mock import patch

from community_base.homework_steps.models import HomeworkDraft
from django.db import connection
from django.template.backends.django import Template
from django.test.utils import CaptureQueriesContext

from core.ttl_cache import clear_all_ttl_caches
from courses.models import Enrollment, Question, Submission
from courses.models.homework import Answer
from courses.tests.test_homework_project_page_reads import _app_queries
from courses.tests.test_module_homework import EmbeddedHomeworkTestCase
from courses.views.homework_steps import assignment_key


class HomeworkGetBenchmark(EmbeddedHomeworkTestCase):
    def test_signed_in_get(self):
        print(f"Database: {connection.display_name}")
        enrollment = Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        submission = Submission.objects.create(
            homework=self.homework, student=self.learner, enrollment=enrollment
        )
        questions = [self.choice, self.free_form]
        for number in range(3, 13):
            source = self.choice if number % 2 else self.free_form
            questions.append(
                Question.objects.create(
                    homework=self.homework,
                    text=f"Exercise {number}. Explain the result of the query.",
                    question_type=source.question_type,
                    possible_answers=source.possible_answers,
                    answer_type=source.answer_type,
                    correct_answer=source.correct_answer,
                )
            )
        self.homework.instructions_markdown = "## Aggregations\n\n" + "".join(
            f"### Question {i}: Exercise {i}\n\n"
            "Inspect the **daily counts** and explain which group has the largest total.\n\n"
            "```sql\nSELECT day, COUNT(*) FROM trips GROUP BY day ORDER BY 2 DESC;\n```\n\n"
            for i in range(1, 13)
        )
        self.homework.save()
        answers = {}
        for question in questions:
            answer = "2" if question.has_choice_answers() else "A grouped count"
            Answer.objects.create(submission=submission, question=question, answer_text=answer)
            answers[self.key(question)] = answer
        answers[self.key(questions[-1])] = "Revised count"
        HomeworkDraft.objects.create(
            user=self.learner,
            assignment_key=assignment_key(self.homework),
            answers=answers,
            revision=12,
        )
        self.client.force_login(self.learner)
        self.measure("module", self.homework_page(), "12 questions")
        self.measure("step", self.homework_step_page(self.key(questions[-1])), "Revised count")
        self.measure(
            "classic", self.cohort_homework_page() + "?homework_view=classic", "Exercise 12"
        )

    def measure(self, name, url, expected):
        clear_all_ttl_caches()
        with CaptureQueriesContext(connection) as cold:
            start, clock = perf_counter(), thread_time()
            response = self.client.get(url)
            print(
                f"{name} first GET wall={(perf_counter() - start) * 1000:.2f} ms "
                f"CPU={(thread_time() - clock) * 1000:.2f} ms SQL={len(_app_queries(cold))}"
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(expected in response.content.decode(), name)
        wall, cpu = [], []
        renders: list[float] = []
        render = Template.render

        def timed_render(*args, **kwargs):
            start = perf_counter()
            result = render(*args, **kwargs)
            renders[-1] += (perf_counter() - start) * 1000
            return result

        with patch.object(Template, "render", timed_render):
            for _ in range(60):
                renders.append(0.0)
                start, clock = perf_counter(), thread_time()
                response = self.client.get(url)
                cpu.append((thread_time() - clock) * 1000)
                wall.append((perf_counter() - start) * 1000)
                self.assertEqual(response.status_code, 200)
        with CaptureQueriesContext(connection) as queries:
            self.client.get(url)
        print(
            f"{name} warm GET n={len(wall)} SQL={len(_app_queries(queries))} total={len(queries)}"
        )
        for label, values in (("wall", wall), ("CPU", cpu), ("render", renders)):
            p95 = quantiles(values, n=20, method="inclusive")[-1]
            print(f"{label} ms median={median(values):.2f} p95={p95:.2f}")
        profile = cProfile.Profile(timer=thread_time)
        profile.runcall(self.client.get, url)
        stats = pstats.Stats(profile).strip_dirs()
        stats.sort_stats("time").print_stats(12)
        stats.sort_stats("cumulative").print_stats("homework", 15)
