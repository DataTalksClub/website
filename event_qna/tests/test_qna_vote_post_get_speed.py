"""Query/cache budgets for the Q&A vote/submit/GET hot paths.

Prod VictoriaLogs during a live event (12:16 / 13:00 Berlin):
* POST .../vote/: p95 12.5-17.9s, 20.8 primary statements per request.
* POST .../questions/: 26.6 primary statements per request.
* GET .../questions/: 5.4-6.1 SQL per poll even when the session revision /
  ETag is unchanged (site-wide #1 by n*p95).

These tests pin the fix:
* pre-write auth/event/session checks ride the standby via
  DB_REPLICA_UNTIL_WRITE_URL_NAMES;
* vote_question reuses the view's session and collapses to one
  data-modifying CTE on PostgreSQL (no savepoint/refresh/exists);
* submit_question reuses the session and collapses to one CTE;
* admit_rate is one UPSERT statement;
* GET with a matching If-None-Match answers 304 from the revision-only
  ETag with no question query (<=1-2 SQL, 0 primary).
"""

from __future__ import annotations

import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from event_qna import security, services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE


def _app_sql(queries: list[dict]) -> list[str]:
    return [
        q["sql"]
        for q in queries
        if "django_cache" not in q["sql"]
        and "django_anonymous_page_cache" not in q["sql"]
        and not q["sql"].lstrip().upper().startswith(("SAVEPOINT", "RELEASE", "ROLLBACK"))
    ]


class QnaVotePostGetSpeedTests(TestCase):
    def test_closed_primary_rejects_stale_unvote_without_mutating(self) -> None:
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL revalidates the reused session in the vote CTE")
        session = self._session()
        services.vote_question(
            self.event.content_id,
            self.question.question_id,
            participant=self.voter,
            add=True,
            session=session,
        )
        EventQnaSession.objects.filter(pk=session.pk).update(state=EventQnaSession.State.CLOSED)
        revision = self._session().revision
        with self.assertRaises(services.QnaError) as error:
            services.vote_question(
                self.event.content_id,
                self.question.question_id,
                participant=self.voter,
                add=False,
                session=session,
            )
        self.assertEqual(error.exception.code, "voting_closed")
        self.question.refresh_from_db()
        self.assertEqual(self.question.score, 2)
        self.assertEqual(self._session().revision, revision)
        self.assertEqual(self.question.votes.count(), 2)

    def setUp(self) -> None:
        cache.clear()
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Vote post get speed test event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"qna-speed-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.author, _ = security.new_participant()
        self.voter, _ = security.new_participant()
        self.question = services.submit_question(
            self.event.content_id,
            text="How fast is the vote path?",
            author_name="Ada",
            participant=self.author,
        )
        cache.clear()

    def _session(self) -> EventQnaSession:
        return EventQnaSession.objects.get(event=self.event)

    def test_write_routes_read_standby_until_write(self) -> None:
        names = set(getattr(settings, "DB_REPLICA_UNTIL_WRITE_URL_NAMES", ()))
        self.assertIn("public-event-qna-questions", names)
        self.assertIn("public-event-qna-vote", names)

    def test_admit_rate_is_single_upsert(self) -> None:
        scope = f"speed-test:{uuid.uuid4().hex}"
        with CaptureQueriesContext(connection) as ctx:
            denied = services.admit_rate(scope, window_seconds=60, limit=2)
        self.assertIsNone(denied)
        self.assertEqual(len(_app_sql(ctx.captured_queries)), 1)
        with CaptureQueriesContext(connection) as ctx2:
            denied2 = services.admit_rate(scope, window_seconds=60, limit=2)
        self.assertIsNone(denied2)
        self.assertEqual(len(_app_sql(ctx2.captured_queries)), 1)
        # Third admission exhausts the limit of 2.
        retry = services.admit_rate(scope, window_seconds=60, limit=2)
        self.assertIsNotNone(retry)

    def test_vote_reuses_session_and_budgets_queries(self) -> None:
        session = self._session()
        revision_before = session.revision
        with CaptureQueriesContext(connection) as ctx:
            score, voted = services.vote_question(
                self.event.content_id,
                self.question.question_id,
                participant=self.voter,
                add=True,
                expected_session=str(session.pk),
                session=session,
            )
        self.assertTrue(voted)
        self.assertEqual(score, 2)
        # SQLite fallback: question fetch + vote insert + question bump +
        # session bump = <=4 statements; PostgreSQL is a single CTE (1).
        self.assertLessEqual(len(_app_sql(ctx.captured_queries)), 4)
        session.refresh_from_db()
        self.assertEqual(session.revision, revision_before + 1)

        # Repeated identical vote is a true no-op: no revision burn.
        with CaptureQueriesContext(connection) as ctx_noop:
            score2, voted2 = services.vote_question(
                self.event.content_id,
                self.question.question_id,
                participant=self.voter,
                add=True,
                expected_session=str(session.pk),
                session=session,
            )
        self.assertTrue(voted2)
        self.assertEqual(score2, score)
        session.refresh_from_db()
        self.assertEqual(session.revision, revision_before + 1)
        self.assertLessEqual(len(_app_sql(ctx_noop.captured_queries)), 3)

        # Unvote removes and bumps once; repeating is a no-op.
        with CaptureQueriesContext(connection) as ctx_del:
            score3, voted3 = services.vote_question(
                self.event.content_id,
                self.question.question_id,
                participant=self.voter,
                add=False,
                expected_session=str(session.pk),
                session=session,
            )
        self.assertFalse(voted3)
        self.assertEqual(score3, 1)
        # SQLite delete collects then deletes (SELECT + DELETE) plus the two
        # bumps; PostgreSQL is still a single CTE.
        self.assertLessEqual(len(_app_sql(ctx_del.captured_queries)), 5)
        if connection.vendor == "postgresql":
            for capture in (ctx, ctx_noop, ctx_del):
                self.assertEqual(len(_app_sql(capture.captured_queries)), 1)

    def test_submit_reuses_session_and_budgets_queries(self) -> None:
        session = self._session()
        revision_before = session.revision
        total_before = session.q_total
        newcomer, _ = security.new_participant()
        with CaptureQueriesContext(connection) as ctx:
            question = services.submit_question(
                self.event.content_id,
                text="A second speed question?",
                author_name="",
                participant=newcomer,
                expected_session=str(session.pk),
                session=session,
            )
        self.assertEqual(question.score, 1)
        # SQLite fallback: question insert + vote insert + session bump
        # (+ rare cohort check) = <=4; PostgreSQL is a single CTE (1).
        self.assertLessEqual(len(_app_sql(ctx.captured_queries)), 4)
        session.refresh_from_db()
        self.assertEqual(session.revision, revision_before + 1)
        self.assertEqual(session.q_total, total_before + 1)

    def test_get_304_fast_path_skips_question_query(self) -> None:
        session = self._session()
        items, counts, etag, current = services.list_questions(
            self.event.content_id,
            participant=self.voter,
            session=session,
        )
        self.assertGreater(len(items), 0)
        with CaptureQueriesContext(connection) as ctx:
            items2, counts2, etag2, _ = services.list_questions(
                self.event.content_id,
                participant=self.voter,
                session=self._session(),
                if_none_match=etag,
            )
        self.assertEqual(items2, [])
        self.assertEqual(etag2, etag)
        self.assertEqual(counts2, counts)
        # Fast path: no question-table read at all (0 SQL here; the view's
        # event+session join is the only read, for <=1-2 SQL total, 0 dbp).
        question_sql = [
            sql for sql in _app_sql(ctx.captured_queries) if "event_qna_eventqnaquestion" in sql
        ]
        self.assertEqual(question_sql, [])
        self.assertLessEqual(len(_app_sql(ctx.captured_queries)), 1)

    def test_etag_isolated_by_participant(self) -> None:
        services.vote_question(
            self.event.content_id,
            self.question.question_id,
            participant=self.voter,
            add=True,
            expected_session=str(self._session().pk),
            session=self._session(),
        )
        items, _, etag_voter, _ = services.list_questions(
            self.event.content_id,
            participant=self.voter,
            session=self._session(),
        )
        by_id = {item["question_id"]: item for item in items}
        self.assertTrue(by_id[self.question.question_id]["voted"])
        # Same participant, same validator -> 304 with no question read.
        with CaptureQueriesContext(connection) as ctx_same:
            items_same, _, etag_same, _ = services.list_questions(
                self.event.content_id,
                participant=self.voter,
                session=self._session(),
                if_none_match=etag_voter,
            )
        self.assertEqual(items_same, [])
        self.assertEqual(etag_same, etag_voter)
        self.assertEqual(
            [
                sql
                for sql in _app_sql(ctx_same.captured_queries)
                if "event_qna_eventqnaquestion" in sql
            ],
            [],
        )
        # A different participant reusing that validator must get a 200 with
        # its own vote flags, never a 304 for someone else's view.
        other, _ = security.new_participant()
        items_other, _, etag_other, _ = services.list_questions(
            self.event.content_id,
            participant=other,
            session=self._session(),
            if_none_match=etag_voter,
        )
        self.assertNotEqual(etag_other, etag_voter)
        self.assertTrue(items_other)
        other_by_id = {item["question_id"]: item for item in items_other}
        self.assertFalse(other_by_id[self.question.question_id]["voted"])
        self.assertFalse(other_by_id[self.question.question_id]["own"])
        # The new validator is then stable for that participant.
        items_other2, _, etag_other2, _ = services.list_questions(
            self.event.content_id,
            participant=other,
            session=self._session(),
            if_none_match=etag_other,
        )
        self.assertEqual(items_other2, [])
        self.assertEqual(etag_other2, etag_other)
