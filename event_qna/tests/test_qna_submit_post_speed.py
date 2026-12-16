"""Query budgets for the Q&A POST question-submit hot path.

Prod VictoriaLogs during a live event measured POST .../questions/ at 26.6
primary statements per request before the submit CTE collapse
(event-qna-vote-post-get-speed). The remaining POST budget is the admission
chain plus the write itself, and two regressions hid there:

* the no-JS HTML form fallback (UX-08) still re-read the event row,
  re-resolved the room and re-fetched the session on the primary — three
  round trips the JSON branch stopped paying when it started reusing the
  view-resolved session;
* the three submit budgets (question 10s/1, question-hour 20/h, question-ip
  300/h) each paid their own primary round trip; ``admit_rates`` admits the
  chain in one statement on PostgreSQL, denying at the first exhausted
  budget and never charging a later one.

These tests pin both: the view-level pins are vendor-independent (the
duplicate reads disappear on every backend); the one-statement chain needs
PostgreSQL and skips elsewhere, where the sequential fallback keeps the
same admission semantics.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from event_qna import security, services
from event_qna.models import EventQnaQuestion, EventQnaSession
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


def _read_selects(statements: list[str], table: str) -> list[str]:
    return [
        sql
        for sql in statements
        if f'FROM "{table}"' in sql and sql.lstrip().upper().startswith("SELECT")
    ]


class QnaSubmitPostSpeedTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Submit post speed test event",
            source_repository="DataTalksClub/events",
            source_revision=uuid.uuid4().hex,
            source_key=f"qna-submit-speed-{uuid.uuid4().hex[:8]}",
        )
        services.transition_session(self.event.content_id, EventQnaSession.State.OPEN)
        # One question already exists so the measured submit is not the room's
        # first (its occurrence-override write has its own one-off reads).
        self.first_author, _ = security.new_participant()
        services.submit_question(
            self.event.content_id,
            text="Warm the room for the measured submit?",
            author_name="Ada",
            participant=self.first_author,
        )
        self.api_url = f"{services.event_qna_path(self.event)}/api/questions/"
        self.page_url = f"{services.event_qna_path(self.event)}/"

    def _client_with_csrf(self) -> tuple[Client, str]:
        client = Client(enforce_csrf_checks=True)
        page = client.get(self.page_url)
        return client, page.cookies["csrftoken"].value

    def _freeze_now(self) -> None:
        """Pin ``timezone.now`` at the real current instant for the test.

        Rate windows derive their epoch from ``timezone.now()``; an unfrozen
        clock can cross a window boundary between two admissions and flip a
        denial into an admit (or stretch the retry window) at random.
        """

        real_now = timezone.now()
        patcher = patch("django.utils.timezone.now", return_value=real_now)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_html_form_submit_reuses_view_session(self) -> None:
        """The UX-08 no-JS fallback must not re-read what the view holds."""

        client, csrf = self._client_with_csrf()
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                self.page_url,
                data={"text": "HTML fallback question", "author_name": "Grace"},
                HTTP_X_CSRFTOKEN=csrf,
            )
        self.assertEqual(response.status_code, 303)
        self.assertEqual(response["Location"], self.page_url)
        statements = _app_sql(ctx.captured_queries)
        # The view's own event read is the only one; the fallback used to
        # re-fetch the event, re-resolve the room and re-read the session.
        self.assertEqual(len(_read_selects(statements, "events_event")), 1, statements)
        self.assertEqual(_read_selects(statements, "event_qna_eventqnasession"), [], statements)
        question = EventQnaQuestion.objects.get(
            session__event=self.event, text="HTML fallback question"
        )
        self.assertEqual(question.author_name, "Grace")
        self.assertEqual(question.score, 1)

    def test_json_submit_reuses_view_session(self) -> None:
        """The JSON POST keeps its single event read and no session re-read."""

        session = EventQnaSession.objects.get(event=self.event)
        revision_before = session.revision
        total_before = session.q_total
        client, csrf = self._client_with_csrf()
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                self.api_url,
                data=json.dumps({"text": "JSON submit question", "author_name": "Lin"}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
            )
        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertTrue(payload["own"])
        self.assertTrue(payload["voted"])
        self.assertTrue(payload["editable"])
        self.assertEqual(payload["score"], 1)
        statements = _app_sql(ctx.captured_queries)
        event_sql = _read_selects(statements, "events_event")
        self.assertEqual(len(_read_selects(statements, "events_event")), 1, statements)
        self.assertNotIn('"events_event"."title"', event_sql[0])
        self.assertNotIn('"events_event"."description"', event_sql[0])
        self.assertEqual(_read_selects(statements, "event_qna_eventqnasession"), [], statements)
        session.refresh_from_db()
        self.assertEqual(session.revision, revision_before + 1)
        self.assertEqual(session.q_total, total_before + 1)

    def test_admit_rates_denies_at_the_first_exhausted_budget(self) -> None:
        self._freeze_now()
        scopes = [f"submit-speed-{uuid.uuid4().hex}" for _ in range(3)]
        # First chain call: every fresh bucket admits (hits=1 inserts).
        self.assertIsNone(services.admit_rates([(scope, 60, 1) for scope in scopes]))
        # Second call: the first budget denies and returns its own retry window.
        retry = services.admit_rates([(scope, 60, 1) for scope in scopes])
        assert retry is not None
        self.assertTrue(1 <= retry <= 60)
        # The later budgets were never charged: probing with a higher limit
        # admits exactly when the bucket still holds its first hit.
        self.assertIsNone(services.admit_rate(scopes[1], window_seconds=60, limit=2))
        self.assertIsNone(services.admit_rate(scopes[2], window_seconds=60, limit=2))
        # The denied budget itself was left at its limit, not pushed past it.
        self.assertIsNotNone(services.admit_rate(scopes[0], window_seconds=60, limit=1))

    def test_admit_rates_charges_budgets_before_the_denied_one(self) -> None:
        self._freeze_now()
        scopes = [f"submit-speed-order-{uuid.uuid4().hex}" for _ in range(3)]
        chain = [(scopes[0], 60, 5), (scopes[1], 60, 1), (scopes[2], 60, 1)]
        self.assertIsNone(services.admit_rates(chain))
        # Second chain call: budget one increments under its limit, budget two
        # denies, budget three stays untouched.
        retry = services.admit_rates(chain)
        assert retry is not None
        self.assertTrue(1 <= retry <= 60)
        # Budget one was charged (2 hits now refuse a limit of 2)...
        self.assertIsNotNone(services.admit_rate(scopes[0], window_seconds=60, limit=2))
        # ...and budget three was not charged by the denied chain call.
        self.assertIsNone(services.admit_rate(scopes[2], window_seconds=60, limit=2))

    def test_view_submit_chain_keeps_later_budgets_unspent_on_denial(self) -> None:
        """A 10s-budget denial charges neither the hour nor the IP budget."""

        self._freeze_now()
        first_raw, first_signed = security.new_participant()
        _, second_signed = security.new_participant()
        first_client, first_csrf = self._client_with_csrf()
        first_client.cookies[security.PARTICIPANT_COOKIE] = first_signed
        second_client, second_csrf = self._client_with_csrf()
        second_client.cookies[security.PARTICIPANT_COOKIE] = second_signed
        ok = first_client.post(
            self.api_url,
            data=json.dumps({"text": "First measured JSON question"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=first_csrf,
        )
        self.assertEqual(ok.status_code, 201)
        # A different participant has its own per-participant budgets, so the
        # room accepts it; the shared IP budget still has headroom.
        other = second_client.post(
            self.api_url,
            data=json.dumps({"text": "Second measured JSON question"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=second_csrf,
        )
        self.assertEqual(other.status_code, 201)
        # Same participant inside the 10s window: denied by the first budget.
        repeat = first_client.post(
            self.api_url,
            data=json.dumps({"text": "Too fast for the 10s budget"}),
            content_type="application/json",
            HTTP_X_CSRFTOKEN=first_csrf,
        )
        self.assertEqual(repeat.status_code, 429)
        self.assertEqual(repeat.json()["error"]["code"], "rate_limited")
        self.assertTrue(1 <= int(repeat["Retry-After"]) <= 10)
        # The hour budget still holds exactly the one hit the successful
        # submit spent: a limit-2 probe admits exactly when the denied request
        # added nothing.
        session = EventQnaSession.objects.get(event=self.event)
        hour_scope = f"question-hour:{session.id}:{first_raw}"
        self.assertIsNone(services.admit_rate(hour_scope, window_seconds=3600, limit=2))
        # The 10s budget was left at its limit rather than pushed past it.
        fast_scope = f"question:{session.id}:{first_raw}"
        self.assertIsNone(services.admit_rate(fast_scope, window_seconds=10, limit=2))

    def test_rejected_inputs_charge_the_same_attempt_budget(self) -> None:
        self._freeze_now()
        for bad_body in ("{", '{"text":"  "}'):
            with self.subTest(body=bad_body):
                client, csrf = self._client_with_csrf()
                _, signed = security.new_participant()
                client.cookies[security.PARTICIPANT_COOKIE] = signed
                for body, expected in ((bad_body, 400), ('{"text":"Retry"}', 429), (bad_body, 429)):
                    response = client.post(
                        self.api_url,
                        data=body,
                        content_type="application/json",
                        HTTP_X_CSRFTOKEN=csrf,
                    )
                    self.assertEqual(response.status_code, expected)
        self.assertEqual(EventQnaQuestion.objects.count(), 1)

    def _post_attempt(self, *, body: str = '{"text":"Attempt"}', url: str | None = None):
        return self.client.post(
            url or self.api_url,
            data=body,
            content_type="application/json",
            REMOTE_ADDR="203.0.113.12",
        )

    def _budget_hits(self) -> list[tuple[int, int]]:
        return sorted(services.EventQnaRateLimit.objects.values_list("window_seconds", "hits"))

    def test_public_charge_once_even_on_missing_room_or_invalid_submit(self) -> None:
        self._freeze_now()
        missing = self.api_url.replace(self.event.slug, "missing-room")
        self.assertEqual(self._post_attempt(url=missing).status_code, 404)
        self.assertEqual(self._budget_hits(), [(300, 1)])
        for index, body in enumerate(("{", '{"text":""}', '{"text":"Good"}'), start=1):
            self.client.cookies[security.PARTICIPANT_COOKIE] = security.new_participant()[1]
            response = self._post_attempt(body=body)
            self.assertEqual(response.status_code, 201 if index == 3 else 400)
            self.assertEqual(
                self._budget_hits(),
                sorted([(300, index + 1), (3600, index)] + [(10, 1), (3600, 1)] * index),
            )

    def test_public_denial_precedes_room_errors_validation_and_expiry(self) -> None:
        self._freeze_now()
        services.admit_rate("public:203.0.113.12", window_seconds=300, limit=2000)
        services.EventQnaRateLimit.objects.filter(window_seconds=300).update(hits=2000)
        missing = self.api_url.replace(self.event.slug, "missing-room")
        for url, body in (
            (missing, "{"),
            (self.api_url, "{"),
            (self.api_url, "{}"),
            (self.api_url, '{"text":"Good"}'),
        ):
            response = self._post_attempt(url=url, body=body)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(
                int(response["Retry-After"]), 300 - int(timezone.now().timestamp()) % 300
            )
        session = EventQnaSession.objects.get(event=self.event)
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=("expires_at",))
        self.assertEqual(self._post_attempt().status_code, 429)
        session.refresh_from_db()
        self.assertEqual(session.state, EventQnaSession.State.OPEN)
        self.assertEqual(self._budget_hits(), [(300, 2000)])
        self.assertEqual(EventQnaQuestion.objects.count(), 1)

    def test_expired_room_charges_all_budgets_once_before_closing(self) -> None:
        self._freeze_now()
        session = EventQnaSession.objects.get(event=self.event)
        session.expires_at = timezone.now() - timedelta(seconds=1)
        session.save(update_fields=("expires_at",))
        self.assertEqual(self._post_attempt().status_code, 409)
        session.refresh_from_db()
        self.assertEqual(session.state, EventQnaSession.State.CLOSED)
        self.assertEqual(self._budget_hits(), [(10, 1), (300, 1), (3600, 1), (3600, 1)])

    def test_denial_at_last_budget_never_writes_or_notifies(self) -> None:
        self._freeze_now()
        client, csrf = self._client_with_csrf()
        session = EventQnaSession.objects.get(event=self.event)
        revision = session.revision
        source_ip = "203.0.113.8"
        services.admit_rate(f"question-ip:{source_ip}", window_seconds=3600, limit=300)
        self.assertEqual(
            services.EventQnaRateLimit.objects.filter(window_seconds=3600).update(hits=300), 1
        )
        with patch.object(services, "notify_after_commit") as notify:
            denied = client.post(
                self.api_url,
                data='{"text":"No quota"}',
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
                REMOTE_ADDR=source_ip,
            )
        self.assertEqual(denied.status_code, 429)
        self.assertTrue(1 <= int(denied["Retry-After"]) <= 3600)
        notify.assert_not_called()
        session.refresh_from_db()
        self.assertEqual(session.revision, revision)
        self.assertEqual(EventQnaQuestion.objects.count(), 1)
        self.assertEqual(services.EventQnaVote.objects.count(), 1)
        self.assertEqual(
            services.EventQnaRateLimit.objects.filter(window_seconds=10, hits=1).count(), 1
        )
        self.assertEqual(
            services.EventQnaRateLimit.objects.filter(window_seconds=3600, hits=1).count(), 1
        )

    def test_stale_open_room_cannot_write_after_primary_close(self) -> None:
        if connection.vendor != "postgresql":
            self.skipTest("The PostgreSQL submit statement rechecks room state on the primary")
        self._freeze_now()
        stale = EventQnaSession.objects.get(event=self.event)
        participant, _ = security.new_participant()
        services.transition_session(self.event.content_id, EventQnaSession.State.CLOSED)
        for expected in (409, 429):
            with self.assertRaises(services.QnaError) as caught:
                services.submit_question(
                    self.event.pk,
                    session=stale,
                    participant=participant,
                    source_ip="203.0.113.9",
                    text="After close",
                )
            self.assertEqual(caught.exception.status, expected)
        self.assertEqual(EventQnaQuestion.objects.count(), 1)

    def test_closed_room_still_charges_before_rejecting(self) -> None:
        self._freeze_now()
        client, csrf = self._client_with_csrf()
        _, signed = security.new_participant()
        client.cookies[security.PARTICIPANT_COOKIE] = signed
        services.transition_session(self.event.content_id, EventQnaSession.State.CLOSED)
        for expected in (409, 429):
            response = client.post(
                self.api_url,
                data='{"text":"Closed"}',
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
            )
            self.assertEqual(response.status_code, expected)
        self.assertEqual(EventQnaQuestion.objects.count(), 1)

    def test_admit_rates_is_one_statement_on_postgres(self) -> None:
        self._freeze_now()
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL runs the chain as one data-modifying CTE statement")
        scopes = [f"submit-speed-pg-{uuid.uuid4().hex}" for _ in range(3)]
        with CaptureQueriesContext(connection) as ctx:
            denied = services.admit_rates([(scope, 60, 5) for scope in scopes])
        self.assertIsNone(denied)
        self.assertEqual(len(_app_sql(ctx.captured_queries)), 1)
        with CaptureQueriesContext(connection) as ctx_denied:
            retry = services.admit_rates(
                [(scopes[0], 60, 1), (scopes[1], 60, 5), (scopes[2], 60, 5)]
            )
        assert retry is not None
        self.assertTrue(1 <= retry <= 60)
        self.assertEqual(len(_app_sql(ctx_denied.captured_queries)), 1)
        # The gated later budgets were not charged by the denied chain call.
        self.assertIsNone(services.admit_rate(scopes[1], window_seconds=60, limit=2))

    def _measured_postgres_client(self) -> tuple[Client, str]:
        participant, _ = security.new_participant()
        client = Client(enforce_csrf_checks=True)
        client.cookies[security.PARTICIPANT_COOKIE] = participant
        page = client.get(self.page_url)
        return client, page.cookies["csrftoken"].value

    def test_post_json_submit_is_two_statements_on_postgres(self) -> None:
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL collapses the submit write to one CTE")
        client, csrf = self._measured_postgres_client()
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                self.api_url,
                data=json.dumps({"text": "Measured PostgreSQL JSON submit"}),
                content_type="application/json",
                HTTP_X_CSRFTOKEN=csrf,
            )
        self.assertEqual(response.status_code, 201)
        # Event read + one CTE for public IP, all question budgets and the write.
        self.assertEqual(len(_app_sql(ctx.captured_queries)), 2, ctx.captured_queries)

    def test_post_html_submit_is_three_statements_on_postgres(self) -> None:
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL collapses the submit write to one CTE")
        client, csrf = self._measured_postgres_client()
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                self.page_url,
                data={"text": "Measured PostgreSQL HTML submit", "author_name": "Ada"},
                HTTP_X_CSRFTOKEN=csrf,
            )
        self.assertEqual(response.status_code, 303)
        # public-rate UPSERT + event read + combined admission and submit CTE; the
        # HTML fallback used to pay three extra session re-resolution reads.
        self.assertEqual(len(_app_sql(ctx.captured_queries)), 3, ctx.captured_queries)
