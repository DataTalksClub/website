"""Standby routing, query budget, and freshness guarantees for Q&A questions polling."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any
from unittest import mock

from community_base.events.models import EventSeries
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connections, router
from django.db.backends.sqlite3.base import DatabaseWrapper as SQLiteDatabaseWrapper
from django.test import Client, RequestFactory, TestCase
from django.utils import timezone

from accounts.studio_sessions import (
    SESSION_REFERENCE_KEY,
    create_staff_session,
)
from accounts.studio_test_support import make_studio_user
from core import db_router
from core.db_router import READ_YOUR_OWN_WRITES_COOKIE, PrimaryReplicaRouter
from event_qna import security, services
from event_qna.models import (
    EventQnaCohostInvite,
    EventQnaQuestion,
    EventQnaRateLimit,
    EventQnaSession,
    EventQnaVote,
)
from events.identity import create_event_identity
from events.series_admin_services import attach_event_to_series_admin
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE


@contextmanager
def standby_routing() -> Iterator[tuple[list[str], list[str]]]:
    """Route safe reads through a read-only ``replica`` alias backed by the test transaction."""

    primary_queries: list[str] = []
    replica_queries: list[str] = []
    default_conn = connections["default"]
    default_conn.ensure_connection()
    outer_atomic_depth = len(default_conn.atomic_blocks)

    replica_conn = SQLiteDatabaseWrapper(dict(default_conn.settings_dict), alias="replica")
    replica_conn.connection = default_conn.connection

    class TestStandbyRouter(PrimaryReplicaRouter):
        def db_for_read(self, model: type[Any], **hints: Any) -> str:
            if (
                "replica" in db_router.settings.DATABASES
                and db_router._use_replica.get()
                and not db_router._wrote_in_request.get()
                and len(default_conn.atomic_blocks) <= outer_atomic_depth
            ):
                return "replica"
            return "default"

    def record_primary(execute: Any, sql: Any, params: Any, many: bool, context: Any) -> Any:
        primary_queries.append(str(sql))
        return execute(sql, params, many, context)

    def record_replica(execute: Any, sql: Any, params: Any, many: bool, context: Any) -> Any:
        statement = str(sql)
        if db_router._is_write_sql(statement):
            raise AssertionError(f"Write SQL executed on read-only replica: {statement}")
        replica_queries.append(statement)
        return execute(sql, params, many, context)

    databases = {**db_router.settings.DATABASES, "replica": dict(default_conn.settings_dict)}
    handler: Any = connections
    conn_storage = handler._connections
    had_prev = hasattr(conn_storage, "replica")
    prev_replica = conn_storage.replica if had_prev else None
    conn_storage.replica = replica_conn
    try:
        with (
            mock.patch.dict(router.__dict__, {"routers": [TestStandbyRouter()]}),
            mock.patch.object(db_router.settings, "DATABASES", databases),
            default_conn.execute_wrapper(record_primary),
            replica_conn.execute_wrapper(record_replica),
        ):
            yield primary_queries, replica_queries
    finally:
        replica_conn.connection = None
        if had_prev:
            conn_storage.replica = prev_replica
        elif hasattr(conn_storage, "replica"):
            delattr(conn_storage, "replica")


def _app_sql(statements: list[str]) -> list[str]:
    # Test settings store CACHES in a SQLite cache table; production uses Redis.
    return [
        sql
        for sql in statements
        if "django_cache" not in sql
        and "django_anonymous_page_cache" not in sql
        and not sql.lstrip().upper().startswith(("SAVEPOINT", "RELEASE", "ROLLBACK"))
    ]


class QnaQuestionsStandbyTests(TestCase):
    def setUp(self) -> None:
        # Test rollbacks reuse public ids while LocMem persists: start
        # uncached so no earlier poll can answer for this event.
        cache.clear()
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Standby Q&A questions test event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"standby-qna-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        self.author, self.author_token = security.new_participant()
        self.voter, self.voter_token = security.new_participant()
        self.first_q = services.submit_question(
            self.event.content_id,
            text="How does standby polling work?",
            author_name="Ada",
            participant=self.author,
        )
        self.second_q = services.submit_question(
            self.event.content_id,
            text="Are votes batched into one query?",
            participant=self.voter,
        )
        services.vote_question(
            self.event.content_id,
            self.first_q.question_id,
            participant=self.voter,
            add=True,
        )
        self.api_url = f"{services.event_qna_path(self.event)}/api/questions/"
        self.page_url = f"{services.event_qna_path(self.event)}/"

    def _make_staff_client(self) -> Client:
        user = make_studio_user(username=f"qna-mod-{uuid.uuid4().hex[:6]}", roles=("site_admin",))
        client = Client()
        client.force_login(user)
        store = client.session
        request = RequestFactory().get("/")
        request.session = store
        create_staff_session(user=user, request=request)
        store.save()
        return client

    def test_anonymous_cold_and_returning_polls_read_standby_with_batched_queries(self) -> None:
        cold_client = Client()
        with standby_routing() as (primary_raw, replica_raw):
            cold = cold_client.get(self.api_url)

        self.assertEqual(cold.status_code, 200)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, cold.cookies)
        self.assertEqual(_app_sql(primary_raw), [])
        cold_replica = _app_sql(replica_raw)
        self.assertEqual(len(cold_replica), 2, cold_replica)
        self.assertFalse(any(EventQnaRateLimit._meta.db_table in sql for sql in cold_replica))
        # Freshly minted participant cookie cannot have existing votes, so no vote subquery runs.
        self.assertFalse(any(EventQnaVote._meta.db_table in sql for sql in cold_replica))
        for field in ("description", "description_html", "transcript_text"):
            self.assertNotIn(f'"{field}"', cold_replica[0])

        returning = Client()
        returning.cookies[security.PARTICIPANT_COOKIE] = self.voter_token
        with standby_routing() as (primary_raw, replica_raw):
            polled = returning.get(self.api_url)

        self.assertEqual(polled.status_code, 200)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, polled.cookies)
        self.assertEqual(_app_sql(primary_raw), [])
        polled_replica = _app_sql(replica_raw)
        # Event+session join + single batched question+EXISTS(vote) query
        # = 2 standby reads (event-qna-vote-post-get-speed).
        self.assertEqual(len(polled_replica), 2, polled_replica)
        self.assertEqual(
            sum(f'FROM "{EventQnaQuestion._meta.db_table}"' in sql for sql in polled_replica),
            1,
        )
        items_by_id = {item["question_id"]: item for item in polled.json()["items"]}
        self.assertTrue(items_by_id[self.first_q.question_id]["voted"])
        self.assertFalse(items_by_id[self.first_q.question_id]["own"])
        self.assertTrue(items_by_id[self.second_q.question_id]["voted"])
        self.assertTrue(items_by_id[self.second_q.question_id]["own"])
        self.assertTrue(items_by_id[self.second_q.question_id]["editable"])

        etag = polled["ETag"]
        with standby_routing() as (primary_304, replica_304):
            not_modified = returning.get(self.api_url, HTTP_IF_NONE_MATCH=etag)

        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified.content, b"")
        self.assertEqual(_app_sql(primary_304), [])
        # ETag-without-DB: the cached room snapshot answers a matching
        # If-None-Match with zero SQL (was: event+session join, 1 read).
        self.assertEqual(_app_sql(replica_304), [])

    def test_signed_in_participants_and_unelevated_staff_read_standby_without_extra_user_queries(
        self,
    ) -> None:
        user_model = get_user_model()
        member = user_model.objects.create_user(
            username="qna-signed-in-member",
            email="qna-member@example.invalid",
            password="unused-Pass-1234",
        )
        member_client = Client()
        member_client.force_login(member)
        member_client.cookies[security.PARTICIPANT_COOKIE] = self.author_token

        with standby_routing() as (primary_raw, replica_raw):
            response = member_client.get(self.api_url)

        self.assertEqual(response.status_code, 200)
        self.assertNotIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertEqual(_app_sql(primary_raw), [])
        replica_sql = _app_sql(replica_raw)
        # AuthenticationMiddleware loads the user once; _staff_principal must not re-query it.
        self.assertEqual(
            sum(f'FROM "{user_model._meta.db_table}"' in sql for sql in replica_sql),
            1,
            replica_sql,
        )
        items_by_id = {item["question_id"]: item for item in response.json()["items"]}
        self.assertTrue(items_by_id[self.first_q.question_id]["own"])
        self.assertTrue(items_by_id[self.first_q.question_id]["voted"])

        # A staff account without a Studio StaffSession reference is an ordinary participant too.
        unelevated_staff = make_studio_user(username="qna-unelevated", roles=("site_admin",))
        staff_client = Client()
        staff_client.force_login(unelevated_staff)
        store = staff_client.session
        store.pop(SESSION_REFERENCE_KEY, None)
        store.save()

        with standby_routing() as (staff_primary, staff_replica):
            staff_resp = staff_client.get(self.api_url)

        self.assertEqual(staff_resp.status_code, 200)
        self.assertEqual(_app_sql(staff_primary), [])
        self.assertEqual(
            sum(f'FROM "{user_model._meta.db_table}"' in sql for sql in _app_sql(staff_replica)),
            1,
        )

    def test_ryow_pin_reads_primary_until_standby_replays_position(self) -> None:
        client = Client()
        client.cookies[security.PARTICIPANT_COOKIE] = self.author_token
        client.cookies[READ_YOUR_OWN_WRITES_COOKIE] = "16-B374D848"

        with (
            standby_routing() as (lagging_primary, lagging_replica),
            mock.patch.object(db_router, "replica_has_replayed", return_value=False),
        ):
            pinned = client.get(self.api_url)

        self.assertEqual(pinned.status_code, 200)
        self.assertEqual(len(_app_sql(lagging_primary)), 2)
        self.assertEqual(_app_sql(lagging_replica), [])

        with (
            standby_routing() as (caught_up_primary, caught_up_replica),
            mock.patch.object(db_router, "replica_has_replayed", return_value=True),
        ):
            replayed = client.get(self.api_url)

        self.assertEqual(replayed.status_code, 200)
        self.assertEqual(_app_sql(caught_up_primary), [])
        self.assertEqual(len(_app_sql(caught_up_replica)), 2)

    def test_post_question_then_poll_preserves_ryow_pin_and_ownership(self) -> None:
        client = Client(enforce_csrf_checks=True)
        with standby_routing():
            page = client.get(self.page_url)
            csrf = page.cookies["csrftoken"].value
            created = client.post(
                self.api_url,
                data=json.dumps({"text": "Immediate read-your-own-writes question"}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
            )

        self.assertEqual(created.status_code, 201)
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, created.cookies)
        new_id = created.json()["question_id"]

        with standby_routing() as (primary_after_write, replica_after_write):
            poll = client.get(self.api_url)

        self.assertEqual(poll.status_code, 200)
        # Plain pin ("1" on SQLite) keeps the immediate follow-up poll on primary.
        self.assertEqual(len(_app_sql(primary_after_write)), 2)
        self.assertEqual(_app_sql(replica_after_write), [])
        items_by_id = {item["question_id"]: item for item in poll.json()["items"]}
        self.assertIn(new_id, items_by_id)
        self.assertTrue(items_by_id[new_id]["own"])
        self.assertTrue(items_by_id[new_id]["voted"])
        self.assertTrue(items_by_id[new_id]["editable"])

    def test_moderators_and_cohosts_stay_on_primary_while_forged_cohost_cookie_uses_standby(
        self,
    ) -> None:
        services.transition_session(self.event.content_id, EventQnaSession.State.ARCHIVED)

        staff_client = self._make_staff_client()
        with standby_routing() as (staff_primary, staff_replica):
            staff_poll = staff_client.get(self.api_url)

        self.assertEqual(staff_poll.status_code, 200)
        self.assertEqual(staff_poll.json()["state"], EventQnaSession.State.ARCHIVED)
        self.assertTrue(
            any(
                f'FROM "{EventQnaQuestion._meta.db_table}"' in sql
                for sql in _app_sql(staff_primary)
            )
        )
        self.assertFalse(
            any(
                f'FROM "{EventQnaQuestion._meta.db_table}"' in sql
                for sql in _app_sql(staff_replica)
            )
        )

        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        services.create_cohost(
            self.event.content_id,
            name="standby-check-host",
            passcode="open-sesame-42",
            actor_ref="user:1",
        )
        invite, error = services.redeem_cohost(
            self.event.content_id, "standby-check-host", "open-sesame-42"
        )
        self.assertIsNotNone(invite, error)
        assert invite is not None

        cohost_client = Client()
        cohost_client.cookies[security.COHOST_COOKIE] = security.new_cohost_token(
            str(invite.session_id), invite.invite_id
        )
        with standby_routing() as (cohost_primary, cohost_replica):
            cohost_poll = cohost_client.get(self.api_url)

        self.assertEqual(cohost_poll.status_code, 200)
        self.assertEqual(_app_sql(cohost_replica), [])
        cohost_primary_sql = _app_sql(cohost_primary)
        self.assertTrue(
            any(
                f'FROM "{EventQnaCohostInvite._meta.db_table}"' in sql for sql in cohost_primary_sql
            )
        )
        self.assertTrue(
            any(f'FROM "{EventQnaQuestion._meta.db_table}"' in sql for sql in cohost_primary_sql)
        )

        # Forged co-host cookies fail signature check in memory and stay on standby.
        forged_client = Client()
        forged_client.cookies[security.COHOST_COOKIE] = "forged-token:bad-signature"
        with standby_routing() as (forged_primary, forged_replica):
            forged_poll = forged_client.get(self.api_url)

        self.assertEqual(forged_poll.status_code, 200)
        self.assertEqual(_app_sql(forged_primary), [])
        self.assertEqual(len(_app_sql(forged_replica)), 2)

    def test_expired_session_discovered_on_standby_closes_on_primary_without_writing_replica(
        self,
    ) -> None:
        session = EventQnaSession.objects.get(event=self.event)
        session.expires_at = timezone.now() - timedelta(seconds=5)
        session.save(update_fields=("expires_at",))

        client = Client()
        with standby_routing() as (primary_raw, replica_raw):
            response = client.get(self.api_url)

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["state"], EventQnaSession.State.CLOSED)
        self.assertEqual(payload["capabilities"], {"can_ask": False, "can_vote": False})
        self.assertIn(READ_YOUR_OWN_WRITES_COOKIE, response.cookies)
        self.assertTrue(
            any(
                sql.lstrip().upper().startswith("UPDATE") and EventQnaSession._meta.db_table in sql
                for sql in _app_sql(primary_raw)
            )
        )
        self.assertTrue(
            all(sql.lstrip().upper().startswith("SELECT") for sql in _app_sql(replica_raw))
        )
        session.refresh_from_db()
        self.assertEqual(session.state, EventQnaSession.State.CLOSED)

    def test_series_event_poll_reads_standby_without_lazy_loading_deferred_descriptions(
        self,
    ) -> None:
        series = EventSeries.objects.create(
            name="Standby Q&A Series",
            description="Long series description that should stay deferred on API polls.",
            description_html="<p>Long series description.</p>",
            cadence="none",
        )
        attach_event_to_series_admin({"event": str(self.event.content_id)}, series_ref=series.pk)
        self.event.refresh_from_db()

        client = Client()
        with standby_routing() as (primary_raw, replica_raw):
            response = client.get(self.api_url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(_app_sql(primary_raw), [])
        # Own-override room resolves in memory (no room-join repeat read):
        # event+session join + single batched question query = 2 standby
        # reads. The occurrence keeps its own room here because its session
        # carries is_event_override, which the full join prefers too.
        self.assertEqual(len(_app_sql(replica_raw)), 2)
