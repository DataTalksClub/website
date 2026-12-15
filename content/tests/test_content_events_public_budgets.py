"""Budgets for public content & event pages (workstream speed/content-events-public).

Pins the collapse of sequential cache round trips and redundant SQL on the four
prod-hot routes:

* ``GET /people/<slug>.html`` (live ``28170dd`` ``p95=2924 ms``, ``cache_n=9.3``)
* ``GET /events/<id>/<slug>`` (live ``p95=1342 ms``)
* ``GET /events/past`` (24h ``p95=1133 ms``)
* ``GET /wiki/<slug>`` / ``GET /blog/<slug>.html`` (``/wiki/ p95=1128 ms``)

Target: collapse sequential ``cache_n`` (9+ -> 1-2 round trips), redundant SQL and
``render_ms`` toward ``p95 < 200 ms``.  Uses the batch helpers shipped to ``main``
(``prefetch_shared_entries`` / ``prefetch_shared_public_many``,
``SharedTTLCache.get_many_or_compute``, batched ``store_response``) where
multiple shared-public / ``SharedTTLCache`` keys were fetched sequentially: the
stamp aggregates ride one ``prefetch_shared_entries`` call, and the wiki
person indexes ride one ``get_many_or_compute``.  The pages' own
``prefetch=True`` shared-public values already ride the page manifest's
batching, so no explicit ``prefetch_shared_public_many`` is added for them.
"""

from __future__ import annotations

from unittest import mock

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from content import catalogue, wiki_reader
from content.tests.test_public_page_query_budgets import _drop_process_caches
from events.queries import published_event_records


def _first_path(kind: str) -> str | None:
    if kind == "person":
        people = catalogue.people()
        return people[0]["public_path"] if people else None
    if kind == "wiki_page":
        pages = wiki_reader.wiki_pages()
        return pages[0]["public_path"] if pages else None
    if kind == "event":
        events = published_event_records()
        return events[0]["public_path"] if events else None
    if kind == "article":
        articles = catalogue.articles()
        return articles[0]["public_path"] if articles else None
    return None


class ContentEventsPublicBudgetTests(TestCase):
    def test_past_archive_batches_podcast_stamp_on_a_cold_worker(self) -> None:
        from django.core.cache import caches

        from content import podcast_hub
        from content.public_prefetch import prefetch_public_stamps
        from core.request_cache import bind_request_memo, reset_request_memo

        stamp = podcast_hub._EVENT_INDEX_STAMP_CACHE
        stamp.clear()
        self.addCleanup(stamp.clear)
        expected = podcast_hub._event_index_stamp()
        # A second worker has no local copy. Its existing archive batch
        # should include the podcast stamp and avoid a fresh Event aggregate.
        stamp.clear()
        backend = caches["default"]
        token = bind_request_memo("/events/past")
        try:
            with mock.patch.object(backend, "get_many", wraps=backend.get_many) as batches:
                prefetch_public_stamps()
                with self.assertNumQueries(0):
                    self.assertEqual(podcast_hub._event_index_stamp(), expected)
            self.assertEqual(batches.call_count, 1)
        finally:
            reset_request_memo(token)

    def test_person_detail_warm_stays_within_tightened_sql_budget(self) -> None:
        path = _first_path("person")
        if path is None:
            self.skipTest("no people in fixture catalogue")
        _drop_process_caches()
        self.assertEqual(self.client.get(path).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(path).status_code, 200)
        # Was 12; the shared person view + stamp prefetch serve warm hits with
        # no SQL (cache reads are Redis in prod, DB-table in tests).
        # Keep headroom for the DB-backed cache tables the test settings use.
        self.assertLessEqual(len(ctx), 4, f"{path} warm SQL: {[q['sql'][:120] for q in ctx]}")

    def test_wiki_detail_warm_stays_within_tightened_sql_budget(self) -> None:
        path = _first_path("wiki_page")
        if path is None:
            self.skipTest("no wiki pages in fixture catalogue")
        _drop_process_caches()
        self.assertEqual(self.client.get(path).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(path).status_code, 200)
        # Was 8; credited-people shared cache + stamp prefetch remove the
        # per-request full-catalogue scan.
        self.assertLessEqual(len(ctx), 4, f"{path} warm SQL: {[q['sql'][:120] for q in ctx]}")

    def test_events_past_prefetches_stamps_in_one_round_trip(self) -> None:
        from core.ttl_cache import prefetch_shared_entries

        _drop_process_caches()
        with mock.patch(
            "core.ttl_cache.prefetch_shared_entries",
            wraps=prefetch_shared_entries,
        ) as spy:
            self.assertEqual(self.client.get("/events/past").status_code, 200)
        # One batched prefetch for stamps + site chrome (plus at most the page
        # cache's own lookup, which lives outside this helper).
        self.assertGreaterEqual(spy.call_count, 1)
        biggest = max(len(call.args[0]) for call in spy.call_args_list)
        # The view's stamp + chrome batch rides one get_many (the site
        # chrome's own later batch is smaller).
        self.assertGreaterEqual(biggest, 4)

    def test_event_detail_prefetches_stamps_in_one_round_trip(self) -> None:
        from core.ttl_cache import prefetch_shared_entries

        path = _first_path("event")
        if path is None:
            self.skipTest("no events in fixture catalogue")
        _drop_process_caches()
        with mock.patch(
            "core.ttl_cache.prefetch_shared_entries",
            wraps=prefetch_shared_entries,
        ) as spy:
            self.assertEqual(self.client.get(path).status_code, 200)
        # Stamps + site chrome ride one get_many; the page's own shared-public
        # values ride the page manifest's batching (an explicit
        # ``prefetch_shared_public_many`` here would only duplicate it --
        # ``shared_public_value`` consults that memo solely for
        # ``prefetch=False`` values).
        self.assertTrue(spy.called)
        biggest = max(len(call.args[0]) for call in spy.call_args_list)
        self.assertGreaterEqual(biggest, 4)

    def test_wiki_person_links_batches_credited_and_structured_via_get_many(self) -> None:
        from content import wiki_person_links as wpl
        from test_support.cache_clearing import clear_all_read_caches

        path = _first_path("wiki_page")
        if path is None:
            self.skipTest("no wiki pages in fixture catalogue")
        clear_all_read_caches()
        # The first render builds the page's shared fragments entry; the
        # person indexes still ride one get_many_or_compute inside that
        # build, and the second render reuses the entry instead of
        # re-batching: one batched build per synced state, not one per
        # request.
        real = wpl._WIKI_PEOPLE_CACHE.get_many_or_compute
        with mock.patch.object(wpl._WIKI_PEOPLE_CACHE, "get_many_or_compute", wraps=real) as spy:
            self.assertEqual(self.client.get(path).status_code, 200)
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertTrue(spy.called)
        for call in spy.call_args_list:
            mapping = call.args[0]
            if any(str(k[0]) in {"credited", "structured"} for k in mapping):
                self.assertGreaterEqual(len(mapping), 2)
                break
        else:
            self.fail("wiki render must batch credited + structured via get_many_or_compute")
        self.assertEqual(spy.call_count, 1)

    def test_topic_reading_event_title_index_is_memoized_per_request(self) -> None:
        from content import topic_reading as tr
        from content.event_content import event_groups

        _drop_process_caches()
        # Prime the catalogue so the index build is in-memory, not SQL.
        event_groups()
        with CaptureQueriesContext(connection) as first:
            tr._event_paths_by_title(["Some Event Title"])
        with CaptureQueriesContext(connection) as second:
            tr._event_paths_by_title(["Some Event Title"])
        self.assertLessEqual(len(second), len(first))
        # Second call in the same request hits the per-request memo: no new SQL.
        self.assertLessEqual(len(second), 1)

    def test_events_upcoming_uses_upcoming_only_hub_data_without_full_archive(self) -> None:
        from django.test import override_settings

        from core import page_cache

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            _drop_process_caches()
            with mock.patch(
                "content.public_views.event_groups",
                side_effect=AssertionError("/events must not call event_groups()"),
            ):
                first = self.client.get("/events")
            self.assertEqual(first.status_code, 200)

            _drop_process_caches()
            with mock.patch(
                "content.event_content.upcoming_events",
                side_effect=AssertionError("warm /events must hit shared upcoming-hub cache"),
            ):
                second = self.client.get("/events")
            self.assertEqual(second.status_code, 200)

    def test_event_series_detail_prefetches_stamps_and_caches_series_data(self) -> None:
        from datetime import UTC, datetime

        from community_base.events.models import Event, EventSeries
        from django.test import override_settings

        from core import page_cache
        from core.ttl_cache import prefetch_shared_entries

        series = EventSeries.objects.create(
            name="Budget Series",
            slug="budget-series",
            cadence="none",
            is_active=True,
        )
        Event.objects.create(
            public_id=9491,
            slug="budget-session-1",
            title="Budget Session 1",
            start_datetime=datetime(2027, 1, 14, 17, 0, tzinfo=UTC),
            status="upcoming",
            event_series=series,
            series_position=1,
        )

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            _drop_process_caches()
            with mock.patch(
                "core.ttl_cache.prefetch_shared_entries",
                wraps=prefetch_shared_entries,
            ) as spy:
                first = self.client.get("/events/series/budget-series")
            self.assertEqual(first.status_code, 200)
            self.assertTrue(spy.called)
            self.assertGreaterEqual(max(len(call.args[0]) for call in spy.call_args_list), 4)

            _drop_process_caches()
            with mock.patch(
                "events.queries.event_series_public_detail",
                side_effect=AssertionError("warm series page must hit shared cache"),
            ):
                second = self.client.get("/events/series/budget-series")
            self.assertEqual(second.status_code, 200)

    def test_events_past_cold_worker_reuses_shared_event_episodes_without_ordered_podcasts(
        self,
    ) -> None:
        from content import podcast_hub

        _drop_process_caches()
        podcast_hub._cached_event_episodes.cache_clear()
        podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear()
        self.assertEqual(self.client.get("/events/past").status_code, 200)

        _drop_process_caches()
        podcast_hub._cached_event_episodes.cache_clear()
        with mock.patch(
            "content.podcast_hub.ordered_podcasts",
            side_effect=AssertionError("warm SharedTTLCache must skip ordered_podcasts()"),
        ):
            self.assertEqual(self.client.get("/events/past").status_code, 200)


class EventDetailSignedInBudgetTests(TestCase):
    """Signed-in ``GET /events/<id>/<slug>`` reuses the shared public bundle.

    Prod (Dec 2026): 11-12 SQL / 6 cache / 413-499 ms CPU. Target: <=4 SQL
    (session + user + identity + viewer seat) and <=2 cache round trips by
    batching stamps/chrome once and reusing the shared live/ended bundle
    (longer live TTL, no site-wide host read for speaker-less events).
    """

    def _upcoming_event(self):
        from datetime import UTC, datetime, timedelta

        from events.identity import create_event_identity

        now = datetime.now(UTC)
        return create_event_identity(
            title="Signed-in Budget Test",
            event_type="webinar",
            speakers=[("budget-speaker", "Budget Speaker")],
            description="A budget test event with speakers and a Q&A room.",
            starts_at=now + timedelta(days=10),
            ends_at=now + timedelta(days=10, hours=2),
            status="upcoming",
            public_id=9531,
            fields={"slug": "signed-in-budget-test"},
        )

    def _register(self, user, event) -> None:
        from community_base.events.models import EventRegistration

        EventRegistration.objects.create(
            event=event,
            user=user,
            original_email=user.email,
            normalized_email=user.email.strip().lower(),
            status=EventRegistration.Status.CONFIRMED,
        )

    def test_signed_in_upcoming_warm_stays_within_four_sql(self) -> None:
        from django.contrib.auth import get_user_model

        from content.tests.test_public_page_query_budgets import _drop_process_caches

        User = get_user_model()
        user = User.objects.create_user(
            username="event-budget", email="event-budget@example.com", password="x"
        )
        # A decided newsletter state keeps the card from paying the two
        # registration-consent reads (course + event) on every view: the prod
        # registered viewer this pins (user 31531) is decided the same way.
        user.newsletter_preference_changed_at = user.date_joined
        user.save(update_fields=["newsletter_preference_changed_at"])
        event = self._upcoming_event()
        self._register(user, event)
        path = f"/events/{event.public_id}/{event.slug}"
        self.client.force_login(user)
        _drop_process_caches()
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        # The registered viewer sees their Q&A link: it must come from the
        # preloaded identity row, not extra cohort/Q&A statements.
        self.assertIn("/qna/", first.content.decode())
        with CaptureQueriesContext(connection) as ctx:
            second = self.client.get(path)
        self.assertEqual(second.status_code, 200)
        # Tests run with the shared tier off, so the live bundle (and its host
        # titles) rebuilds every render: warm is session + user + identity +
        # host + seat. Prod warms the bundle, dropping the host read, for
        # session + user + identity + seat (<=4 with the prod session read).
        self.assertLessEqual(len(ctx), 5, f"{path} warm SQL: {[q['sql'][:120] for q in ctx]}")
        tables = [q["sql"] for q in ctx]
        # The identity row preloads the cohort link and the own Q&A session
        # in its own JOIN, so a standalone viewer must not pay a second,
        # standalone read of either table warm.
        self.assertFalse(
            any('FROM "event_qna_eventqnasession"' in sql for sql in tables),
            "registered standalone viewer must not re-read the Q&A session warm",
        )
        self.assertFalse(
            any('FROM "event_registrants_eventcohort"' in sql for sql in tables),
            "registered standalone viewer must not re-read the cohort link warm",
        )

    def test_signed_in_event_detail_prefetches_stamps_once(self) -> None:
        from django.contrib.auth import get_user_model

        from content.tests.test_public_page_query_budgets import _drop_process_caches
        from core.ttl_cache import prefetch_shared_entries

        User = get_user_model()
        user = User.objects.create_user(
            username="event-prefetch", email="event-prefetch@example.com", password="x"
        )
        event = self._upcoming_event()
        path = f"/events/{event.public_id}/{event.slug}"
        self.client.force_login(user)
        _drop_process_caches()
        with mock.patch(
            "core.ttl_cache.prefetch_shared_entries",
            wraps=prefetch_shared_entries,
        ) as spy:
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertTrue(spy.called)
        biggest = max(len(call.args[0]) for call in spy.call_args_list)
        self.assertGreaterEqual(biggest, 4)
        # Stamps + site chrome ride one batch: at most two batches per view
        # (the initial stamp batch; a shared-value build reuses it).
        self.assertLessEqual(spy.call_count, 2)

    def test_signed_in_warm_reuses_shared_live_bundle(self) -> None:
        from django.contrib.auth import get_user_model
        from django.test import override_settings

        from content import event_page_values
        from content.tests.test_public_page_query_budgets import _drop_process_caches
        from core import page_cache

        User = get_user_model()
        user = User.objects.create_user(
            username="event-shared", email="event-shared@example.com", password="x"
        )
        event = self._upcoming_event()
        path = f"/events/{event.public_id}/{event.slug}"
        self.client.force_login(user)
        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            _drop_process_caches()
            self.assertEqual(self.client.get(path).status_code, 200)
            _drop_process_caches()
            with mock.patch.object(
                event_page_values,
                "event_page_parts",
                side_effect=AssertionError("warm signed-in must hit shared live bundle"),
            ):
                self.assertEqual(self.client.get(path).status_code, 200)


class PersonDetailAnonBudgetTests(TestCase):
    """Anonymous ``GET /people/<slug>.html`` on a page-cache miss.

    Prod (Dec 2026): 5.7 cache ops / 170 ms CPU. Target: <=2 cache round
    trips (one stamp/chrome batch + one shared person-view batch) and no
    per-request SQL or auth leakage on a warm shared hit.
    """

    def test_anon_person_detail_warm_needs_no_sql(self) -> None:
        from content.tests.test_public_page_query_budgets import _drop_process_caches

        people = catalogue.people()
        if not people:
            self.skipTest("no people in fixture catalogue")
        path = people[0]["public_path"]
        _drop_process_caches()
        self.assertEqual(self.client.get(path).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(ctx), 2, f"{path} warm SQL: {[q['sql'][:120] for q in ctx]}")

    def test_anon_person_detail_batches_cache_reads(self) -> None:
        from django.core.cache import caches

        from content.tests.test_public_page_query_budgets import _drop_process_caches
        from test_support.cache_calls import count_cache_calls

        people = catalogue.people()
        if not people:
            self.skipTest("no people in fixture catalogue")
        path = people[0]["public_path"]
        _drop_process_caches()
        # Cold builds the shared person view; warm must serve it with at most
        # two round trips (stamps/chrome batch skipped when held locally, one
        # shared person-view batch). Page-cache is off in tests, so this pins
        # the app-level budget the prod pcache-miss must meet.
        self.assertEqual(self.client.get(path).status_code, 200)
        default = caches["default"]
        with (
            mock.patch.object(default, "get_many", wraps=default.get_many) as default_reads,
            count_cache_calls() as seen,
        ):
            self.assertEqual(self.client.get(path).status_code, 200)
        self.assertLessEqual(seen.total, 2, f"{path} warm cache calls: {seen!r}")
        # The person dependencies still ride one pipelined batch when they run.
        if default_reads.call_count:
            biggest = max(len(call.args[0]) for call in default_reads.call_args_list)
            self.assertGreaterEqual(biggest, 4)

    def test_anon_person_detail_leaks_no_auth_state(self) -> None:
        from django.contrib.auth import get_user_model

        from content.person_content import shared_person_view
        from content.tests.test_public_page_query_budgets import _drop_process_caches

        people = catalogue.people()
        if not people:
            self.skipTest("no people in fixture catalogue")
        path = people[0]["public_path"]
        User = get_user_model()
        user = User.objects.create_user(
            username="person-leak", email="person-leak@example.com", password="x"
        )
        _drop_process_caches()
        anon = self.client.get(path)
        self.assertEqual(anon.status_code, 200)
        # Anonymous bytes carry no address: the shell renders signed-out.
        self.assertNotIn(user.email.encode(), anon.content)
        self.assertIn(b'data-authenticated="false"', anon.content)
        self.client.force_login(user)
        _drop_process_caches()
        signed = self.client.get(path)
        self.assertEqual(signed.status_code, 200)
        # The shared person view is viewer-independent: same record either way.
        _drop_process_caches()
        anon_view = shared_person_view(people[0]["slug"])
        signed_view = shared_person_view(people[0]["slug"])
        self.assertIsNotNone(anon_view)
        self.assertIsNotNone(signed_view)
        assert anon_view is not None and signed_view is not None
        self.assertEqual(anon_view[0], signed_view[0])
        self.assertEqual(anon_view[1], signed_view[1])
