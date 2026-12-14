"""Zero-SQL poll cache: ETag-without-DB 304, short-TTL 200, overlay correctness."""

from __future__ import annotations

import uuid

from django.core.cache import cache
from django.test import Client, TestCase

from event_qna import security, services
from event_qna.models import EventQnaSession
from event_qna.tests.test_qna_questions_standby import _app_sql, standby_routing
from events.identity import create_event_identity
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE


class QnaPollCacheTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Poll cache test event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"poll-cache-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.author, self.author_token = security.new_participant()
        self.voter, self.voter_token = security.new_participant()
        self.question = services.submit_question(
            self.event.content_id,
            text="Does the poll cache serve zero-SQL polls?",
            author_name="Ada",
            participant=self.author,
        )
        services.vote_question(
            self.event.content_id,
            self.question.question_id,
            participant=self.voter,
            add=True,
        )
        # Writes above predate the cache contract; start each test uncached.
        cache.clear()
        self.api_url = f"{services.event_qna_path(self.event)}/api/questions/"

    def _returning(self, token: str) -> Client:
        client = Client()
        client.cookies[security.PARTICIPANT_COOKIE] = token
        return client

    def test_304_from_cache_runs_zero_sql(self) -> None:
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        with standby_routing() as (primary_raw, replica_raw):
            cached = client.get(self.api_url, HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.content, b"")
        self.assertEqual(cached["ETag"], etag)
        self.assertEqual(_app_sql(primary_raw), [])
        self.assertEqual(_app_sql(replica_raw), [])

    def test_200_from_cache_runs_zero_sql_and_matches_db(self) -> None:
        cold = Client()
        first = cold.get(self.api_url)
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        payload = first.json()
        with standby_routing() as (primary_raw, replica_raw):
            cached = Client().get(self.api_url)
        self.assertEqual(cached.status_code, 200)
        self.assertEqual(cached["ETag"], etag)
        self.assertEqual(cached.json(), payload)
        self.assertEqual(_app_sql(primary_raw), [])
        self.assertEqual(_app_sql(replica_raw), [])

    def test_overlay_stays_per_participant_behind_the_cache(self) -> None:
        voter_client = self._returning(self.voter_token)
        voter_first = voter_client.get(self.api_url)
        author_client = self._returning(self.author_token)
        author_first = author_client.get(self.api_url)
        # Different voters hold different validators and different flags.
        self.assertNotEqual(voter_first["ETag"], author_first["ETag"])
        by_voter = {item["question_id"]: item for item in voter_first.json()["items"]}
        by_author = {item["question_id"]: item for item in author_first.json()["items"]}
        self.assertTrue(by_voter[self.question.question_id]["voted"])
        self.assertFalse(by_voter[self.question.question_id]["own"])
        # The author self-voted at submit time, so both flags hold here.
        self.assertTrue(by_author[self.question.question_id]["voted"])
        self.assertTrue(by_author[self.question.question_id]["own"])
        # Reusing the other participant's validator is a 200 with the
        # caller's own flags, never a 304 for someone else's view.
        mistaken = author_client.get(self.api_url, HTTP_IF_NONE_MATCH=voter_first["ETag"])
        self.assertEqual(mistaken.status_code, 200)
        mistaken_by_id = {item["question_id"]: item for item in mistaken.json()["items"]}
        self.assertTrue(mistaken_by_id[self.question.question_id]["voted"])
        self.assertTrue(mistaken_by_id[self.question.question_id]["own"])
        # Steady-state repolls are 304s with zero SQL for both participants.
        with standby_routing() as (primary_raw, replica_raw):
            voter_again = voter_client.get(self.api_url, HTTP_IF_NONE_MATCH=voter_first["ETag"])
            author_again = author_client.get(self.api_url, HTTP_IF_NONE_MATCH=author_first["ETag"])
        self.assertEqual(voter_again.status_code, 304)
        self.assertEqual(author_again.status_code, 304)
        self.assertEqual(_app_sql(primary_raw), [])
        self.assertEqual(_app_sql(replica_raw), [])

    def test_revision_bump_invalidates_and_ttl_expiry_repicks(self) -> None:
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        stale_etag = first["ETag"]
        newcomer, _ = security.new_participant()
        services.submit_question(
            self.event.content_id,
            text="A second cached question?",
            participant=newcomer,
        )
        # The bump drops the cached room snapshot, so the stale validator
        # answers from the database with the new revision immediately.
        with standby_routing() as (primary_raw, replica_raw):
            changed = client.get(self.api_url, HTTP_IF_NONE_MATCH=stale_etag)
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed["ETag"], stale_etag)
        self.assertTrue(_app_sql(primary_raw) or _app_sql(replica_raw))
        fresh_etag = changed["ETag"]
        self.assertEqual(len(changed.json()["items"]), 2)
        with standby_routing() as (primary_again, replica_again):
            settled = client.get(self.api_url, HTTP_IF_NONE_MATCH=fresh_etag)
        self.assertEqual(settled.status_code, 304)
        self.assertEqual(_app_sql(primary_again), [])
        self.assertEqual(_app_sql(replica_again), [])

    def test_lifecycle_close_is_visible_despite_the_cache(self) -> None:
        client = Client()
        stale = client.get(self.api_url)
        self.assertEqual(stale.status_code, 200)
        services.transition_session(self.event.content_id, EventQnaSession.State.CLOSED)
        closed = Client().get(self.api_url, HTTP_IF_NONE_MATCH=stale["ETag"])
        self.assertEqual(closed.status_code, 200)
        self.assertEqual(closed.json()["state"], "closed")
