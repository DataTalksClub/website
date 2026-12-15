"""Zero-SQL poll cache: ETag-without-DB 304, short-TTL 200, overlay correctness."""

from __future__ import annotations

import uuid
from unittest import mock

from community_base.kernel.access import LEVEL_REGISTERED
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase

from event_qna import security, services
from event_qna import views as qna_views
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

    def test_query_etag_fallback_304_from_cache_runs_zero_sql(self) -> None:
        # The public edge strips If-None-Match while forwarding cookies, so
        # the room script sends its held ETag as ?known_etag= as well. The
        # fallback answers the same warm zero-SQL 304 with no header at all.
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        with standby_routing() as (primary_raw, replica_raw):
            cached = client.get(self.api_url, {"known_etag": etag})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached.content, b"")
        self.assertEqual(cached["ETag"], etag)
        self.assertEqual(_app_sql(primary_raw), [])
        self.assertEqual(_app_sql(replica_raw), [])

    def test_query_etag_fallback_304_without_warm_cache(self) -> None:
        # Without a warm state entry the fallback still matches on the
        # database path (with SQL), so edge traffic gets 304s before any
        # cache entry exists too.
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        cache.clear()
        with standby_routing() as (primary_raw, replica_raw):
            missed = client.get(self.api_url, {"known_etag": first["ETag"]})
        self.assertEqual(missed.status_code, 304)
        self.assertEqual(missed["ETag"], first["ETag"])
        self.assertTrue(_app_sql(primary_raw) or _app_sql(replica_raw))

    def test_query_etag_mismatch_returns_current_200(self) -> None:
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        mistaken = client.get(self.api_url, {"known_etag": 'W/"00000000000000000000"'})
        self.assertEqual(mistaken.status_code, 200)
        self.assertEqual(mistaken["ETag"], first["ETag"])

    def test_header_validator_wins_over_query_fallback(self) -> None:
        client = self._returning(self.voter_token)
        first = client.get(self.api_url)
        etag = first["ETag"]
        with standby_routing() as (primary_raw, replica_raw):
            cached = client.get(
                self.api_url,
                {"known_etag": 'W/"00000000000000000000"'},
                HTTP_IF_NONE_MATCH=etag,
            )
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(cached["ETag"], etag)
        self.assertEqual(_app_sql(primary_raw), [])
        self.assertEqual(_app_sql(replica_raw), [])

    def test_unknown_query_param_still_rejected(self) -> None:
        client = self._returning(self.voter_token)
        self.assertEqual(client.get(f"{self.api_url}?bogus=1").status_code, 400)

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

    def test_restricted_room_never_serves_from_cache(self) -> None:
        self.event.required_level = LEVEL_REGISTERED
        self.event.save(update_fields=("required_level",))
        cache.clear()
        anonymous = Client()
        self.assertEqual(anonymous.get(self.api_url).status_code, 404)
        member = get_user_model().objects.create_user(
            username=f"qna-cache-member-{uuid.uuid4().hex[:6]}",
            email="qna-cache-member@example.invalid",
            password="unused-Pass-1234",
        )
        allowed_client = Client()
        allowed_client.force_login(member)
        allowed_client.cookies[security.PARTICIPANT_COOKIE] = self.voter_token
        allowed = allowed_client.get(self.api_url)
        self.assertEqual(allowed.status_code, 200)
        # An authorized poll for a restricted occurrence must not poison the
        # cache: anonymous warm reads still 404 via the database path.
        self.assertEqual(anonymous.get(self.api_url).status_code, 404)
        self.assertEqual(Client().get(self.api_url).status_code, 404)

    def test_legacy_cache_entry_without_access_descriptor_misses(self) -> None:
        first = Client().get(self.api_url)
        self.assertEqual(first.status_code, 200)
        state = services.get_cached_poll_state(str(self.event.public_id))
        self.assertIsNotNone(state)
        assert state is not None
        legacy = {
            key: state[key]
            for key in state
            if key
            not in {
                "required_level",
                "series_required_level",
                "is_published",
            }
        }
        services.store_cached_poll_state(str(self.event.public_id), legacy)
        with standby_routing() as (primary_raw, replica_raw):
            missed = Client().get(self.api_url, HTTP_IF_NONE_MATCH=first["ETag"])
        # The database path computes the same validator, so the status is
        # still 304 — but it must cost SQL, proving the descriptor-less
        # snapshot did not answer from cache.
        self.assertEqual(missed.status_code, 304)
        self.assertTrue(_app_sql(primary_raw) or _app_sql(replica_raw))

    def test_cached_hit_still_applies_the_public_rate_limit(self) -> None:
        first = Client().get(self.api_url)
        self.assertEqual(first.status_code, 200)
        with mock.patch.object(qna_views, "_PUBLIC_RATE_LIMIT", 1):
            limited = Client().get(self.api_url, HTTP_IF_NONE_MATCH=first["ETag"])
        self.assertEqual(limited.status_code, 429)

    def test_poll_ttls_stay_within_intake_window(self) -> None:
        self.assertGreaterEqual(services.QNA_POLL_STATE_TTL_SECONDS, 3)
        self.assertLessEqual(services.QNA_POLL_STATE_TTL_SECONDS, 5)
        self.assertGreaterEqual(services.QNA_POLL_FULL_TTL_SECONDS, 3)
        self.assertLessEqual(services.QNA_POLL_FULL_TTL_SECONDS, 5)

    def test_archived_event_invalidates_warm_public_snapshot(self) -> None:
        first = Client().get(self.api_url)
        self.assertEqual(first.status_code, 200)
        stale_etag = first["ETag"]
        self.assertIsNotNone(services.get_cached_poll_state(str(self.event.public_id)))
        self.event.status = "archived"
        self.event.save(update_fields=("status",))
        # The Event save hook drops the warm snapshot, so no stale public
        # 200/304 can be served from cache after the takedown.
        self.assertIsNone(services.get_cached_poll_state(str(self.event.public_id)))
        missed = Client().get(self.api_url, HTTP_IF_NONE_MATCH=stale_etag)
        self.assertEqual(missed.status_code, 404)
        self.assertEqual(Client().get(self.api_url).status_code, 404)

    def test_poll_route_shape_matches_the_auth_snapshot_predicate(self) -> None:
        """The signed-poll path shape stays pinned to the actual route.

        ``core.home_auth_cache`` hydrates the verified auth snapshot on this
        path shape by regex; if the route ever moves or grows siblings (the
        per-question and vote routes share the prefix), this test fails
        before the snapshot silently stops serving (or covers a different
        endpoint).
        """

        from django.urls import resolve

        from core.home_auth_cache import _is_qna_poll_read, _seeds_auth_snapshot

        match = resolve(self.api_url)
        self.assertEqual(match.func, qna_views.qna_questions)
        self.assertTrue(_is_qna_poll_read(self.api_url))
        self.assertTrue(_seeds_auth_snapshot(self.api_url, 200))
        self.assertTrue(_seeds_auth_snapshot(self.api_url, 304))
        # Sibling routes around the same prefix are not poll reads.
        for sibling in (
            f"{services.event_qna_path(self.event)}/",
            f"{services.event_qna_path(self.event)}/host/",
            f"{services.event_qna_path(self.event)}/api/questions/{self.question.question_id}/",
            f"{services.event_qna_path(self.event)}/api/questions/{self.question.question_id}/vote/",
            f"{services.event_qna_path(self.event)}/api/questions/extra/",
            f"{services.event_qna_path(self.event)}/api/questions",
        ):
            self.assertFalse(_is_qna_poll_read(sibling), sibling)
        # A home/settings 304 never seeds: only a poll's 304 does.
        self.assertFalse(_seeds_auth_snapshot("/unified/", 304))
