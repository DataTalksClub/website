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

        _drop_process_caches()
        # Prime the catalogue so the index build is in-memory, not SQL.
        self.client.get("/events/past")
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
