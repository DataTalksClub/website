"""A homework GET never writes the learner's draft (intake 8885c3d4).

Production, 10 Dec 2026: 10 of 17 signed-in module homework GETs sent
statements to the primary (p95 19), because ``get_or_seed_draft`` inserted
the draft row on the learner's first view, and every later read of the
request followed that INSERT to the primary.  The page now draws an unsaved
draft (a fresh token at revision 0) and the first save that posts that token
creates the row.  These tests pin both halves: no write and no primary
statement on a GET, and saving, resuming, two tabs, the no-script form and a
concurrent first save behave as before.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

from community_base.homework_steps.models import HomeworkDraft
from django.conf import settings
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from courses.models import Enrollment, Submission
from courses.models.homework import Answer, Homework, HomeworkState
from courses.tests.test_homework_project_page_reads import _app_queries, primary_routing
from courses.tests.test_module_homework import EmbeddedHomeworkTestCase
from courses.views import module_homework


def _writes(captured: CaptureQueriesContext) -> list[str]:
    from core import db_router

    return [
        sql
        for sql in _app_queries(captured)
        if db_router._is_write_sql(sql) and "django_session" not in sql
    ]


class DraftGetWritesNothingTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def _get_without_primary(self, url: str) -> Any:
        self.client.get(url)  # warms process caches
        with primary_routing() as primary, CaptureQueriesContext(connection) as captured:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(primary, [])
        self.assertEqual(_writes(captured), [])
        self.assertFalse(HomeworkDraft.objects.exists())
        return response

    def test_module_homework_get_without_a_draft_sends_nothing_to_the_primary(self) -> None:
        response = self._get_without_primary(self.homework_page())

        self.assertEqual(response.context["embedded_mode"], "live")
        draft = response.context["embedded_draft"]
        self.assertIsNone(draft.pk)
        self.assertEqual(draft.revision, 0)
        self.assertContains(response, f'data-draft-token="{draft.token}"')

    def test_practice_get_without_a_draft_sends_nothing_to_the_primary(self) -> None:
        Enrollment.objects.all().delete()
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)

        response = self._get_without_primary(self.homework_page())

        self.assertEqual(response.context["embedded_mode"], "practice")

    def test_cohort_homework_get_sends_nothing_to_the_primary(self) -> None:
        # Without embedded homework a running cohort answers on its own page.
        self.course.embedded_homework = False
        self.course.save()
        self.cohort_2026.start_date = timezone.localdate() - timedelta(days=7)
        self.cohort_2026.save()

        response = self._get_without_primary(self.cohort_homework_page())

        self.assertContains(response, "Type the magic value.")

    def test_unsaved_draft_is_seeded_from_the_accepted_submission(self) -> None:
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner),
        )
        Answer.objects.create(submission=submission, question=self.free_form, answer_text="mine")

        response = self._get_without_primary(self.homework_step_page(self.key(self.free_form)))

        self.assertEqual(
            response.context["embedded_draft"].answers[self.key(self.free_form)], "mine"
        )
        self.assertContains(response, 'value="mine"')


class DraftWritePathTests(EmbeddedHomeworkTestCase):
    def setUp(self) -> None:
        super().setUp()
        Enrollment.objects.create(student=self.learner, course=self.cohort_2026)
        self.client.force_login(self.learner)

    def _page_draft(self) -> HomeworkDraft:
        return self.client.get(self.homework_page()).context["embedded_draft"]

    def _autosave(self, draft: HomeworkDraft, answer: str, revision: int | None = None) -> Any:
        return self.client.post(
            self.save_url(self.key(self.free_form)),
            {
                "draft_token": str(draft.token),
                "live_homework_id": self.homework.pk
                if draft.assignment_key.startswith("dtc:cohort:")
                else "",
                "revision": draft.revision if revision is None else revision,
                "answer": answer,
            },
        )

    def test_live_form_keeps_accepting_through_grace_then_refuses_saves_and_submit(self) -> None:
        now = timezone.now()
        self.homework.due_date = now - timedelta(hours=4)
        self.homework.save(update_fields=["due_date"])
        config = {
            **settings.COMMUNITY_BASE,
            "COURSEWORK_DEADLINE_START_AT": now - timedelta(days=1),
        }
        with self.settings(COMMUNITY_BASE=config):
            draft = self._page_draft()
            late_save = self._autosave(draft, "before hard close")
            self.assertEqual(late_save.status_code, 200)
            review = self.homework_step_page("review")
            post = {
                "draft_token": str(draft.token),
                "live_homework_id": self.homework.pk,
                "revision": late_save.json()["revision"],
            }
            deadline = self.homework.due_date + timedelta(hours=12)
            with mock.patch("django.utils.timezone.now", return_value=deadline):
                refused = self._autosave(draft, "after hard close", revision=post["revision"])
                self.assertEqual(refused.status_code, 403)
                self.assertEqual(refused.json()["code"], "live_draft_unavailable")
                for intent in ("save", "submit"):
                    response = self.client.post(review, {**post, "intent": intent}, follow=True)
                    self.assertContains(response, module_homework.LIVE_DRAFT_UNAVAILABLE)
                    self.assertNotContains(response, "Submit homework")

        row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(row.answers[self.key(self.free_form)], "before hard close")
        self.assertEqual(row.revision, post["revision"])
        self.assertFalse(Submission.objects.filter(student=self.learner).exists())

    def test_stale_first_save_cannot_become_a_practice_draft(self) -> None:
        draft = self._page_draft()
        self.homework.state = HomeworkState.CLOSED.value
        self.homework.save(update_fields=["state"])
        refused = self._autosave(draft, "from a stale tab")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "live_draft_unavailable")
        response = self.client.post(
            self.homework_step_page("review"),
            {
                "intent": "save",
                "draft_token": str(draft.token),
                "live_homework_id": self.homework.pk,
            },
            follow=True,
        )
        self.assertContains(response, module_homework.LIVE_DRAFT_UNAVAILABLE)
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())

    def test_primary_close_blocks_autosave_even_with_warm_postgresql_metadata(self) -> None:
        if transaction.get_connection().vendor != "postgresql":
            self.skipTest("PostgreSQL warm-write check")
        draft = self._page_draft()
        self.assertEqual(self._autosave(draft, "saved while open").status_code, 200)
        Homework.objects.filter(pk=self.homework.pk).update(state=HomeworkState.CLOSED.value)
        response = self._autosave(draft, "refused", revision=1)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "live_draft_unavailable")
        self.assertEqual(HomeworkDraft.objects.get(user=self.learner).revision, 1)

    def test_native_save_and_submit_refuse_to_overwrite_a_newer_draft(self) -> None:
        page = self.homework_step_page(self.key(self.free_form))
        draft = self._page_draft()
        self.assertEqual(self._autosave(draft, "first", revision=0).status_code, 200)
        self.assertEqual(self._autosave(draft, "newest", revision=1).status_code, 200)
        key = self.key(self.free_form)
        stale = {
            "draft_token": str(draft.token),
            "revision": 1,
            f"present-{key}": "1",
            f"answer-{key}": "from the stale tab",
        }
        for intent in ("save", "submit"):
            with self.subTest(intent=intent):
                refused = self.client.post(page, {**stale, "intent": intent}, follow=True)
                self.assertContains(refused, "Your draft changed before this request could save.")
                row = HomeworkDraft.objects.get(user=self.learner)
                self.assertEqual(row.answers[key], "newest")
                self.assertEqual(row.revision, 2)
                self.assertFalse(Submission.objects.filter(student=self.learner).exists())

    def test_a_consumed_draft_cannot_be_recreated_by_a_stale_native_save(self) -> None:
        draft = self._page_draft()
        self.assertEqual(self._autosave(draft, "first").status_code, 200)
        HomeworkDraft.objects.filter(user=self.learner).delete()
        key = self.key(self.free_form)
        response = self.client.post(
            self.homework_step_page(key),
            {
                "draft_token": str(draft.token),
                "revision": 1,
                "intent": "save",
                f"present-{key}": "1",
                f"answer-{key}": "stale",
            },
            follow=True,
        )
        self.assertContains(response, "Your draft changed before this request could save.")
        self.assertFalse(HomeworkDraft.objects.filter(user=self.learner).exists())

    def test_native_save_persists_supplied_final_fields_and_keeps_omitted_fields(self) -> None:
        self.homework.homework_url_field = True
        self.homework.time_spent_homework_field = True
        self.homework.time_spent_lectures_field = True
        self.homework.save(
            update_fields=[
                "homework_url_field",
                "time_spent_homework_field",
                "time_spent_lectures_field",
            ]
        )
        review = self.homework_step_page("review")
        draft = self.client.get(review).context["embedded_draft"]
        post = {"intent": "save", "draft_token": str(draft.token)}
        first = self.client.post(
            review,
            {
                **post,
                "revision": 0,
                "homework_url": "https://github.com/example/homework",
                "time_spent_homework": "2",
            },
            follow=True,
        )
        self.assertContains(first, "Draft saved.")
        stored = HomeworkDraft.objects.get(user=self.learner)
        second = self.client.post(
            review, {**post, "revision": stored.revision, "time_spent_lectures": "1"}, follow=True
        )
        self.assertContains(second, "Draft saved.")
        stored.refresh_from_db()
        self.assertEqual(stored.final_fields["homework_url"], "https://github.com/example/homework")
        self.assertEqual(stored.final_fields["time_spent_homework"], "2")
        self.assertEqual(stored.final_fields["time_spent_lectures"], "1")

    def test_first_autosave_creates_the_draft_and_a_reload_resumes_it(self) -> None:
        unsaved = self._page_draft()

        with CaptureQueriesContext(connection) as captured:
            saved = self._autosave(unsaved, "forty-two")
        writes = [sql for sql in _writes(captured) if '"cb_homework_steps_homeworkdraft"' in sql]
        self.assertEqual(len(writes), 1)
        self.assertIn('INSERT INTO "cb_homework_steps_homeworkdraft"', writes[0])

        self.assertEqual(saved.status_code, 200, saved.content)
        self.assertEqual(saved.json(), {"revision": 1, "saved": True})
        row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(row.token, unsaved.token)
        self.assertEqual(row.answers[self.key(self.free_form)], "forty-two")
        # The same tab keeps saving at the next revision.
        again = self._autosave(unsaved, "forty-three", revision=1)
        self.assertEqual(again.json(), {"revision": 2, "saved": True})

        reloaded = self.client.get(self.homework_step_page(self.key(self.free_form)))
        draft = reloaded.context["embedded_draft"]
        self.assertEqual((draft.pk, draft.token, draft.revision), (row.pk, row.token, 2))
        self.assertContains(reloaded, 'value="forty-three"')
        self.assertEqual(HomeworkDraft.objects.count(), 1)

    def test_stale_revision_does_not_repeat_the_failed_conditional_update(self) -> None:
        draft = self._page_draft()
        self.assertEqual(self._autosave(draft, "first").status_code, 200)
        self.assertEqual(self._autosave(draft, "latest", revision=1).status_code, 200)

        with CaptureQueriesContext(connection) as captured:
            refused = self._autosave(draft, "stale", revision=1)
        self.assertEqual(refused.status_code, 409)
        updates = [
            sql for sql in _writes(captured) if 'UPDATE "cb_homework_steps_homeworkdraft"' in sql
        ]
        self.assertLessEqual(len(updates), 1)
        row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(row.revision, 2)
        self.assertEqual(row.answers[self.key(self.free_form)], "latest")

    def test_two_tabs_without_a_draft_the_second_is_refused_and_loses_nothing(self) -> None:
        tab_a = self._page_draft()
        tab_b = self._page_draft()
        self.assertNotEqual(tab_a.token, tab_b.token)

        self.assertEqual(self._autosave(tab_a, "from A").status_code, 200)
        refused = self._autosave(tab_b, "from B")

        self.assertEqual(refused.status_code, 409)
        row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(row.answers[self.key(self.free_form)], "from A")
        # A reload of tab B shows A's answer and saves from there.
        reloaded = self._page_draft()
        self.assertEqual(reloaded.token, tab_a.token)
        self.assertEqual(self._autosave(reloaded, "from B").status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.answers[self.key(self.free_form)], "from B")

    def test_concurrent_first_saves_create_one_draft(self) -> None:
        """Both requests read "no draft" before either created it.

        ``get_or_create`` on the (user, assignment) unique constraint makes the
        second one load the first one's row: another tab's token is refused,
        and a second save of the same tab at revision 0 is a revision conflict.
        """

        tab_a = self._page_draft()
        tab_b = self._page_draft()
        self.assertEqual(self._autosave(tab_a, "first").status_code, 200)

        no_draft_seen = mock.patch.object(
            module_homework, "_existing_draft", autospec=True, return_value=None
        )
        with no_draft_seen as lookup:
            other_tab = self._autosave(tab_b, "other tab")
            same_tab = self._autosave(tab_a, "same tab, stale revision", revision=0)

        # PostgreSQL classifies both conflicts inside the guarded upsert.
        # The portable path still does one draft lookup per request.
        self.assertEqual(lookup.call_count, 0 if module_homework._is_postgresql() else 2)
        self.assertEqual(other_tab.status_code, 409)
        self.assertEqual(same_tab.status_code, 409)
        self.assertEqual(HomeworkDraft.objects.filter(user=self.learner).count(), 1)
        row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual((row.token, row.revision), (tab_a.token, 1))
        self.assertEqual(row.answers[self.key(self.free_form)], "first")

    def test_a_later_revision_without_a_draft_is_refused(self) -> None:
        unsaved = self._page_draft()

        response = self._autosave(unsaved, "late", revision=3)

        self.assertEqual(response.status_code, 409)
        self.assertFalse(HomeworkDraft.objects.exists())

    def test_no_script_form_submits_without_an_earlier_save(self) -> None:
        unsaved = self._page_draft()

        response = self.client.post(
            self.homework_page(),
            {
                "draft_token": str(unsaved.token),
                "intent": "submit",
                f"present-{self.key(self.choice)}": "1",
                f"answer-{self.key(self.choice)}": "2",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "forty-two",
            },
        )

        self.assertRedirects(response, self.homework_page(), fetch_redirect_response=False)
        submission = Submission.objects.get(student=self.learner)
        answers = {
            answer.question_id: answer.answer_text
            for answer in Answer.objects.filter(submission=submission)
        }
        self.assertEqual(answers, {self.choice.pk: "2", self.free_form.pk: "forty-two"})
        self.assertFalse(HomeworkDraft.objects.exists())

    def test_no_script_save_keeps_the_answers_for_the_next_visit(self) -> None:
        unsaved = self._page_draft()

        self.client.post(
            self.homework_page(),
            {
                "draft_token": str(unsaved.token),
                "intent": "save",
                f"present-{self.key(self.free_form)}": "1",
                f"answer-{self.key(self.free_form)}": "kept",
            },
        )

        reloaded = self.client.get(self.homework_step_page(self.key(self.free_form)))
        self.assertContains(reloaded, 'value="kept"')
        self.assertEqual(reloaded.context["embedded_draft"].token, unsaved.token)
        self.assertFalse(Submission.objects.exists())

    def test_homework_draft_autosave_stays_within_sql_and_cache_budgets(self) -> None:
        """POST /api/homework-drafts/<id>/questions/<key> runs <=3 SQL (PG) / <=4 SQL and <=1-2c."""
        from test_support.cache_calls import count_cache_calls

        unsaved = self._page_draft()
        # First autosave (revision 0 -> 1) warms _DRAFT_HOMEWORK_CACHE and creates the draft.
        with (
            CaptureQueriesContext(connection) as first_captured,
            count_cache_calls() as first_cache,
        ):
            first = self._autosave(unsaved, "forty-two")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), {"revision": 1, "saved": True})
        first_all = [
            sql
            for sql in _app_queries(first_captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        # Warm metadata on subsequent save (revision 1 -> 2): <=3 SQL on PG (<=4 SQLite), 1c.
        with (
            CaptureQueriesContext(connection) as second_captured,
            count_cache_calls() as second_cache,
        ):
            second = self._autosave(unsaved, "forty-three", revision=1)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json(), {"revision": 2, "saved": True})

        from django.db import transaction

        is_pg = transaction.get_connection().vendor == "postgresql"
        all_sql = [
            sql
            for sql in _app_queries(second_captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        write_sql = _writes(second_captured)
        default_ops = [op for op in second_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(all_sql), 3 if is_pg else 4, all_sql)
        self.assertEqual(len(write_sql), 1, write_sql)
        self.assertLessEqual(len(default_ops), 1 if is_pg else 2, default_ops)
        # Even the first save stays within <=3 SQL / 1 write / <=2c on PostgreSQL.
        self.assertLessEqual(len(first_all), 3 if is_pg else 6, first_all)
        self.assertEqual(len(_writes(first_captured)), 1, _writes(first_captured))
        first_default_ops = [op for op in first_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(first_default_ops), 2, first_default_ops)

    def test_fully_cold_homework_draft_autosave_meets_sql_primary_and_cache_budgets(self) -> None:
        """Fully cold (L1+L2 cleared, no prior GET) draft autosave runs <=3 SQL / 1 dbp / <=2c."""
        import uuid

        from django.core.cache import caches
        from django.db import transaction
        from django.urls import reverse

        from core.ttl_cache import clear_all_ttl_caches
        from course_management.observability.events import event_schema_version
        from courses.services.learner_state import _user_stamp_key
        from courses.tests.test_homework_project_page_reads import _drop_process_caches
        from courses.views.url_utils import absolute_public_base_url
        from test_support.cache_calls import count_cache_calls

        is_pg = transaction.get_connection().vendor == "postgresql"
        token = str(uuid.uuid4())
        q_key = self.key(self.free_form)
        choice_key = self.key(self.choice)

        def flush_both_tiers() -> None:
            _drop_process_caches()
            clear_all_ttl_caches()
            caches["default"].clear()
            caches["anonymous_pages"].clear()
            absolute_public_base_url("/")
            event_schema_version()

        # 1. Fully cold rev 0 -> 1 (both L1 and L2 cleared, no prior GET).
        flush_both_tiers()
        with (
            CaptureQueriesContext(connection) as cold_create_captured,
            count_cache_calls() as cold_create_cache,
        ):
            first = self.client.post(
                self.save_url(q_key),
                {"draft_token": token, "revision": "0", "answer": "cold-first"},
            )
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), {"revision": 1, "saved": True})
        cold_create_sql = [
            sql
            for sql in _app_queries(cold_create_captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        cold_create_default = [op for op in cold_create_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(cold_create_sql), 3 if is_pg else 6, cold_create_sql)
        self.assertEqual(len(_writes(cold_create_captured)), 1, _writes(cold_create_captured))
        self.assertLessEqual(len(cold_create_default), 2, repr(cold_create_cache))

        # 2. Fully cold rev 1 -> 2 on existing draft (L1+L2 cleared) + Redis EVAL spy.
        flush_both_tiers()
        backend = caches["default"]
        pickled_batches: list[dict[str, tuple[bytes, int]]] = []

        def spy_set_many_pickled(items: dict[str, tuple[bytes, int]]) -> None:
            pickled_batches.append(dict(items))

        with (
            CaptureQueriesContext(connection) as cold_update_captured,
            count_cache_calls() as cold_update_cache,
            mock.patch.object(backend, "set_many_pickled", spy_set_many_pickled, create=True),
        ):
            second = self.client.post(
                self.save_url(choice_key),
                {"draft_token": token, "revision": "1", "answer": "2"},
            )
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json(), {"revision": 2, "saved": True})
        cold_update_sql = [
            sql
            for sql in _app_queries(cold_update_captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        cold_update_default = [op for op in cold_update_cache.calls if op.startswith("default.")]
        self.assertLessEqual(len(cold_update_sql), 3 if is_pg else 6, cold_update_sql)
        self.assertEqual(len(_writes(cold_update_captured)), 1, _writes(cold_update_captured))
        # 1 get_many miss + 1 set_many_pickled EVAL batch = 2 Redis round trips total!
        self.assertEqual(cold_update_default, ["default.get_many"])
        self.assertEqual(len(pickled_batches), 1, pickled_batches)
        self.assertIn(_user_stamp_key(self.learner.pk), pickled_batches[0])
        self.assertTrue(
            any("homework_draft_meta" in k for k in pickled_batches[0]),
            list(pickled_batches[0]),
        )
        draft_row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(draft_row.answers, {q_key: "cold-first", choice_key: "2"})

        # 3. Cold invalid choice option -> 400 without mutating draft; cold unknown homework -> 404.
        flush_both_tiers()
        bad_choice = self.client.post(
            self.save_url(choice_key),
            {"draft_token": token, "revision": "2", "answer": "999"},
        )
        self.assertEqual(bad_choice.status_code, 400)
        draft_row.refresh_from_db()
        self.assertEqual(draft_row.revision, 2)

        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE

        flush_both_tiers()
        self.client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)
        missing_url = reverse(
            "embedded_homework_answer",
            kwargs={"homework_id": self.homework.pk + 99999, "question_key": q_key},
        )
        with CaptureQueriesContext(connection) as missing_captured:
            missing_resp = self.client.post(
                missing_url,
                {"draft_token": token, "revision": "0", "answer": "nope"},
            )
        self.assertEqual(missing_resp.status_code, 404)
        self.assertEqual(HomeworkDraft.objects.filter(user=self.learner).count(), 1)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, missing_resp.cookies)
        if is_pg:
            missing_sql = [
                sql
                for sql in _app_queries(missing_captured)
                if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
            ]
            self.assertLessEqual(len(missing_sql), 3, missing_sql)
        else:
            self.assertEqual(_writes(missing_captured), [])

        # 4. Cold rev 0 when an accepted live Submission already exists seeds existing answers.
        HomeworkDraft.objects.filter(user=self.learner).delete()
        submission = Submission.objects.create(
            homework=self.homework,
            student=self.learner,
            enrollment=Enrollment.objects.get(student=self.learner, course=self.cohort_2026),
        )
        Answer.objects.create(submission=submission, question=self.choice, answer_text="2")
        seeded_tok = str(uuid.uuid4())
        flush_both_tiers()
        seeded_resp = self.client.post(
            self.save_url(q_key),
            {"draft_token": seeded_tok, "revision": "0", "answer": "updated-free-form"},
        )
        self.assertEqual(seeded_resp.status_code, 200, seeded_resp.content)
        self.assertEqual(seeded_resp.json(), {"revision": 1, "saved": True})
        seeded_draft = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(
            seeded_draft.answers,
            {choice_key: "2", q_key: "updated-free-form"},
        )

    def test_practice_draft_autosave_updates_canonical_practice_key_within_budget(self) -> None:
        """Self-paced practice autosave writes dtc:practice:module:<id> and resumes on GET."""
        from django.db import transaction

        from test_support.cache_calls import count_cache_calls

        Enrollment.objects.all().delete()
        Enrollment.objects.create(student=self.learner, course=self.cohort_self_paced)

        page = self.client.get(self.homework_page())
        self.assertEqual(page.context["embedded_mode"], "practice")
        unsaved = page.context["embedded_draft"]
        expected_key = f"dtc:practice:module:{self.module.pk}"
        self.assertEqual(unsaved.assignment_key, expected_key)

        first = self._autosave(unsaved, "practice-one")
        self.assertEqual(first.status_code, 200, first.content)
        self.assertEqual(first.json(), {"revision": 1, "saved": True})
        draft_row = HomeworkDraft.objects.get(user=self.learner)
        self.assertEqual(draft_row.assignment_key, expected_key)

        with (
            CaptureQueriesContext(connection) as captured,
            count_cache_calls() as cache_calls,
        ):
            second = self._autosave(unsaved, "practice-two", revision=1)
        self.assertEqual(second.status_code, 200, second.content)
        self.assertEqual(second.json(), {"revision": 2, "saved": True})

        is_pg = transaction.get_connection().vendor == "postgresql"
        all_sql = [
            sql
            for sql in _app_queries(captured)
            if not sql.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
        ]
        default_ops = [op for op in cache_calls.calls if op.startswith("default.")]
        self.assertLessEqual(len(all_sql), 3 if is_pg else 4, all_sql)
        self.assertEqual(len(_writes(captured)), 1, _writes(captured))
        self.assertLessEqual(len(default_ops), 1 if is_pg else 2, default_ops)

        reloaded = self.client.get(self.homework_step_page(self.key(self.free_form)))
        self.assertContains(reloaded, 'value="practice-two"')

    def test_blocked_draft_autosave_returns_403_without_writing_or_pinning(self) -> None:
        """Wall-blocked learner gets 403 on draft autosave, writes 0 rows, sets no pin cookie."""
        from core.db_router import READ_YOUR_OWN_WRITES_COOKIE

        self.cohort_2026.requires_registration_approval = True
        self.cohort_2026.save(update_fields=["requires_registration_approval"])
        self.client.cookies.pop(READ_YOUR_OWN_WRITES_COOKIE, None)

        response = self.client.post(
            self.save_url(self.key(self.free_form)),
            {
                "draft_token": "11111111-1111-1111-1111-111111111111",
                "revision": "0",
                "answer": "blocked-attempt",
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(HomeworkDraft.objects.exists())
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
