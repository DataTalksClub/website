"""Anonymous GET latency budgets for wiki and book detail pages (speed/wiki-books-anon-speed).

Prod 35m VictoriaLogs (``2f9fd68``/``b82be9f``) served
``GET /wiki/<path:slug>`` to anonymous readers at ``p50=170ms`` / ``p95=842ms``
(``db=40.8ms`` / ``1.42q``, ``cache=57.3ms`` / ``6.96n``, ``rnd=85.7ms``) and
``GET /books/<path:slug>.html`` at ``p50=150ms`` / ``p95=737ms``
(``db=26.9ms`` / ``1.26q``, ``cache=42.7ms`` / ``3.31n``, ``rnd=56.1ms``).

Anonymous renders stay within tight database, cache-round-trip and template
render budgets so a page-cache miss still answers fast:

* ``prefetch_public_stamps`` batches the content/wiki/event stamps and the site
  chrome into one ``get_many``, and ``_render`` warms the process-local chrome
  caches from those prefetched entries before ``site_context`` runs so no
  second chrome ``get_many`` fires inside ``render_ms``;
* ``wiki_detail_fragments_by_slug`` and ``book_page_composition_at`` check
  their shared ``TieredTTLCache`` entries on the prefetched stamps before
  touching the database, pre-rendering the deterministic prose/source/card/
  episode/thread HTML once per synced state so both warm and worker-cold
  (unpickled Redis) hits run with **0 SQL queries** and no per-episode or
  per-reply template ``{% include %}`` loops;
* on a completely cold cache, ``wiki_reader.wiki_page`` fetches only the one
  addressed ``KnowledgeBasePage`` row via ``cb_kb_page_root_slug_unique``
  (never scanning all 283 JSONB wiki records), ``wiki_card_meta_by_slug``
  projects only ``(slug, title, summary, public_path)``, and
  ``wiki_person_links`` reads distinct credited ``EventHost`` keys directly
  instead of loading event sponsors and registration counts.
"""

from __future__ import annotations

import pickle
from typing import Any
from unittest import mock

from django.core.cache import caches
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse as _real_reverse

from content import catalogue, wiki_content, wiki_reader
from content.book_content import (
    _BOOK_PAGE_CACHE,
    _build_book_page_composition,
    book_page_composition,
    book_threads,
)
from content.tests.test_public_page_query_budgets import _drop_process_caches
from content.wiki_content import _WIKI_DETAIL_CACHE, wiki_detail_fragments
from core.templatetags.public import public_text, slack_emphasis
from test_support.cache_clearing import clear_all_read_caches

#: Anonymous wiki/book detail renders issue no per-row ``reverse()``: the only
#: reverses are the site shell's static ones (timezone, dark mode, home,
#: account, newsletter, sponsors).
REVERSE_CALL_BUDGET = 12

#: Warm process renders issue at most 1 ``get_many`` (the 4-stamp check);
#: worker-cold misses (process caches dropped, shared entries warm in Redis)
#: issue at most 2 ``get_many`` calls (stamps+chrome, then the page's shared
#: composition entry) -- never a duplicate chrome ``get_many`` in ``site_context``.
WARM_GET_MANY_BUDGET = 1
MISS_GET_MANY_BUDGET = 2
GET_MANY_KEYS_BUDGET = 16

#: Both warm renders and worker-cold misses touch zero database queries.
WARM_SQL_BUDGET = 0
MISS_SQL_BUDGET = 0

#: Single-row cold ``wiki_page(slug)`` lookup: at most 2 queries (sync stamp +
#: 1 unique-indexed row read).
COLD_SINGLE_WIKI_PAGE_SQL_BUDGET = 2


def _rich_wiki_path() -> str | None:
    """A wiki page with relations, exercising the full composition."""

    for page in wiki_reader.wiki_pages():
        if page.get("relations"):
            return str(page["public_path"])
    pages = wiki_reader.wiki_pages()
    return str(pages[0]["public_path"]) if pages else None


def _threaded_book_path() -> str | None:
    """A book with a Q&A archive and a Markdown summary."""

    for book in catalogue.books():
        if book.get("archive"):
            return str(book["public_path"])
    books = catalogue.books()
    return str(books[0]["public_path"]) if books else None


class WikiBookAnonSpeedTests(TestCase):
    def _cold(self) -> None:
        _drop_process_caches()
        clear_all_read_caches()

    def _render_simulating_redis(self, path: str):
        backend = caches["default"]
        original_get_many = backend.get_many
        original_get = backend.get
        calls: list[list[str]] = []

        def wrapped_get_many(keys, *args, **kwargs):
            key_list = [str(key) for key in keys]
            calls.append(key_list)
            found = original_get_many(keys, *args, **kwargs)
            return {k: pickle.loads(pickle.dumps(v)) for k, v in found.items()}

        def wrapped_get(key, *args, **kwargs):
            val = original_get(key, *args, **kwargs)
            return None if val is None else pickle.loads(pickle.dumps(val))

        with (
            CaptureQueriesContext(connection) as ctx,
            mock.patch.object(backend, "get_many", wrapped_get_many),
            mock.patch.object(backend, "get", wrapped_get),
        ):
            response = self.client.get(path)
        return response, len(ctx), len(calls), sum(len(call) for call in calls)

    def _paths(self) -> tuple[str | None, str | None]:
        return _rich_wiki_path(), _threaded_book_path()

    def test_warm_renders_stay_within_zero_sql_and_single_get_many(self) -> None:
        wiki_path, book_path = self._paths()
        if wiki_path is None and book_path is None:
            self.skipTest("no wiki or book rows in the reference fixture")
        for path in [p for p in (wiki_path, book_path) if p]:
            with self.subTest(page=path):
                self._cold()
                first, _, _, _ = self._render_simulating_redis(path)
                self.assertEqual(first.status_code, 200, path)
                response, sql, get_many, keys = self._render_simulating_redis(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertLessEqual(sql, WARM_SQL_BUDGET, f"warm {path} sql={sql}")
                self.assertLessEqual(
                    get_many, WARM_GET_MANY_BUDGET, f"warm {path} get_many={get_many}"
                )
                self.assertLessEqual(keys, GET_MANY_KEYS_BUDGET, f"warm {path} keys={keys}")

    def test_worker_cold_miss_runs_zero_sql_and_two_get_many_even_after_unpickle(self) -> None:
        """Process caches dropped + Redis unpickle: 0 SQL and <= 2 batched cache reads."""

        wiki_path, book_path = self._paths()
        if wiki_path is None and book_path is None:
            self.skipTest("no wiki or book rows in the reference fixture")
        for path in [p for p in (wiki_path, book_path) if p]:
            with self.subTest(page=path):
                self._cold()
                self.assertEqual(self.client.get(path).status_code, 200, path)
                _drop_process_caches()
                # Also drop process-local chrome caches to verify _render consumes
                # the prefetched chrome entries without a duplicate site_context get_many.
                from core.navigation import _NAVIGATION_CACHE
                from core.site_settings import _ANNOUNCEMENT_CACHE

                _NAVIGATION_CACHE.clear()
                _ANNOUNCEMENT_CACHE.clear()
                response, sql, get_many, keys = self._render_simulating_redis(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertLessEqual(sql, MISS_SQL_BUDGET, f"miss {path} sql={sql}")
                self.assertLessEqual(
                    get_many, MISS_GET_MANY_BUDGET, f"miss {path} get_many={get_many}"
                )
                self.assertLessEqual(keys, GET_MANY_KEYS_BUDGET, f"miss {path} keys={keys}")

    def test_cold_wiki_page_lookup_reads_single_row_without_full_corpus_scan(self) -> None:
        """``wiki_reader.wiki_page(slug)`` never triggers ``_wiki_state`` on a cold worker."""

        wiki_path, _ = self._paths()
        if wiki_path is None:
            self.skipTest("no wiki rows in the reference fixture")
        slug = wiki_path.rsplit("/", 1)[-1]
        self._cold()
        with (
            mock.patch.object(
                wiki_reader, "_wiki_state", wraps=wiki_reader._wiki_state
            ) as spy_full_scan,
            CaptureQueriesContext(connection) as ctx,
        ):
            page = wiki_reader.wiki_page(slug)
            missing = wiki_reader.wiki_page("definitely-not-a-published-wiki-slug")
        self.assertIsNotNone(page)
        assert page is not None
        self.assertEqual(page["public_path"], wiki_path)
        self.assertIsNone(missing)
        self.assertEqual(spy_full_scan.call_count, 0)
        # 1 stamp query + 1 row query for slug + 1 index probe for missing (stamp cached).
        self.assertLessEqual(len(ctx), COLD_SINGLE_WIKI_PAGE_SQL_BUDGET + 1)

    def test_cold_wiki_render_skips_full_event_records_and_full_wiki_corpus(self) -> None:
        """Cold wiki detail neither scans all JSONB wiki records nor loads event counts."""

        import events.queries as event_queries

        wiki_path, _ = self._paths()
        if wiki_path is None:
            self.skipTest("no wiki rows in the reference fixture")
        slug = wiki_path.rsplit("/", 1)[-1]
        page = wiki_reader.wiki_page(slug)
        assert page is not None
        has_event_relations = any(
            rel.get("type") == "event" or str(rel.get("href") or "").startswith("/events/")
            for rel in (page.get("relations") or ())
            if isinstance(rel, dict)
        )
        self._cold()
        with (
            mock.patch.object(
                wiki_reader, "_wiki_state", wraps=wiki_reader._wiki_state
            ) as spy_wiki_state,
            mock.patch.object(
                event_queries,
                "published_event_records",
                wraps=event_queries.published_event_records,
            ) as spy_events,
        ):
            response = self.client.get(wiki_path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(spy_wiki_state.call_count, 0)
        if not has_event_relations:
            self.assertEqual(spy_events.call_count, 0)

    def test_not_found_probes_do_not_populate_composition_caches(self) -> None:
        """404 probes on wiki or book routes never write sentinel entries to shared caches."""

        self._cold()
        with (
            mock.patch.object(
                _WIKI_DETAIL_CACHE._shared._backend(),
                "set",
                wraps=_WIKI_DETAIL_CACHE._shared._backend().set,
            ) as spy_set,
        ):
            wiki_404 = self.client.get("/wiki/nonexistent-speed-probe-slug")
            book_404 = self.client.get("/books/nonexistent-speed-probe-book.html")
        self.assertEqual(wiki_404.status_code, 404)
        self.assertEqual(book_404.status_code, 404)
        written_keys = [str(call.args[0]) for call in spy_set.call_args_list if call.args]
        self.assertFalse(
            any("wiki-detail-fragments" in key for key in written_keys),
            written_keys,
        )
        self.assertFalse(
            any("book-page-composition" in key for key in written_keys),
            written_keys,
        )

    def test_warm_render_reuses_the_shared_composition(self) -> None:
        """The second render recomputes nothing: one build per synced state."""

        wiki_path, book_path = self._paths()
        if wiki_path is None or book_path is None:
            self.skipTest("need a wiki page and a book in the reference fixture")
        self._cold()
        with (
            mock.patch.object(
                wiki_content,
                "_build_wiki_detail_fragments",
                wraps=wiki_content._build_wiki_detail_fragments,
            ) as spy_wiki,
            mock.patch(
                "content.book_content._build_book_page_composition",
                wraps=_build_book_page_composition,
            ) as spy_book,
        ):
            self.assertEqual(self.client.get(wiki_path).status_code, 200)
            self.assertEqual(self.client.get(wiki_path).status_code, 200)
            self.assertEqual(self.client.get(book_path).status_code, 200)
            self.assertEqual(self.client.get(book_path).status_code, 200)
        self.assertEqual(spy_wiki.call_count, 1)
        self.assertEqual(spy_book.call_count, 1)

    def test_compositions_survive_a_pickle_round_trip(self) -> None:
        """The shared entries pickle: every fragment type is plain data."""

        wiki_path, book_path = self._paths()
        if wiki_path is None or book_path is None:
            self.skipTest("need a wiki page and a book in the reference fixture")
        self._cold()
        self.assertEqual(self.client.get(wiki_path).status_code, 200)
        self.assertEqual(self.client.get(book_path).status_code, 200)
        page = wiki_reader.wiki_page(wiki_path.rsplit("/", 1)[-1])
        assert page is not None
        fragments = wiki_detail_fragments(page, topic_chips=8)
        book = catalogue.book_at(book_path)
        assert book is not None
        composition = book_page_composition(book)
        for value in (fragments, composition):
            self.assertEqual(pickle.loads(pickle.dumps(value)), value)

    def test_book_paragraph_rendering_matches_the_filter_chain(self) -> None:
        """Pre-rendered thread paragraphs are byte-identical to the old filter chain."""

        _, book_path = self._paths()
        if book_path is None:
            self.skipTest("no book rows in the reference fixture")
        self._cold()
        response = self.client.get(book_path)
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        book = catalogue.book_at(book_path)
        assert book is not None
        threads = book_threads(book["archive"], book["author_profiles"])
        composition = book_page_composition(book)
        self.assertEqual(len(composition.threads), len(threads))
        for rendered, thread in zip(composition.threads, threads, strict=True):
            expected_question = tuple(
                str(slack_emphasis(public_text(paragraph))) for paragraph in thread.question
            )
            self.assertEqual(tuple(rendered.question_html), expected_question)
            for paragraph_html in rendered.question_html:
                self.assertIn(paragraph_html, body)
            for rendered_reply, reply in zip(rendered.replies, thread.replies, strict=True):
                expected_reply = tuple(
                    str(slack_emphasis(public_text(paragraph))) for paragraph in reply.paragraphs
                )
                self.assertEqual(tuple(rendered_reply.paragraphs_html), expected_reply)

    def test_renders_are_deterministic(self) -> None:
        """Two anonymous renders of the same page are byte-identical."""

        wiki_path, book_path = self._paths()
        if wiki_path is None and book_path is None:
            self.skipTest("no wiki or book rows in the reference fixture")
        for path in [p for p in (wiki_path, book_path) if p]:
            with self.subTest(page=path):
                self._cold()
                first = self.client.get(path)
                second = self.client.get(path)
                self.assertEqual(first.status_code, 200, path)
                self.assertEqual(second.content, first.content, path)

    def test_anon_renders_issue_no_per_row_reverses(self) -> None:
        """``reverse()`` calls stay at the shell's static handful."""

        wiki_path, book_path = self._paths()
        if wiki_path is None and book_path is None:
            self.skipTest("no wiki or book rows in the reference fixture")
        for path in [p for p in (wiki_path, book_path) if p]:
            with self.subTest(page=path):
                self._cold()
                self.assertEqual(self.client.get(path).status_code, 200, path)
                calls: list[tuple] = []

                def wrapped(*args, __calls=calls, **kwargs):
                    __calls.append((args, kwargs))
                    return _real_reverse(*args, **kwargs)

                with (
                    mock.patch("django.urls.reverse", wrapped),
                    mock.patch("django.urls.base.reverse", wrapped),
                ):
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertLessEqual(
                    len(calls), REVERSE_CALL_BUDGET, f"{path} reverses={len(calls)}"
                )

    def test_content_and_wiki_writes_rebuild_the_compositions(self) -> None:
        """A book or wiki edit between requests is visible on the very next render."""

        from community_base.content_sync.models import ContentSource
        from community_base.knowledge_base.models import SECTION_WIKI, KnowledgeBasePage

        from content.models import SyncedDocument

        wiki_path, book_path = self._paths()
        if book_path is not None:
            self._cold()
            before = self.client.get(book_path)
            self.assertEqual(before.status_code, 200)
            self.assertNotIn(b"Speed Probe Edit", before.content)
            source = ContentSource.objects.filter(is_enabled=True).first()
            assert source is not None
            row = SyncedDocument.objects.filter(
                source=source, content_kind="book", public_path=book_path
            ).first()
            if row is not None:
                record = dict(row.record)
                original_title = str(record.get("title", "Book"))
                record["title"] = f"{original_title} Speed Probe Edit"
                row.record = record
                row.save()
                try:
                    after = self.client.get(book_path)
                    self.assertEqual(after.status_code, 200)
                    self.assertIn(b"Speed Probe Edit", after.content)
                finally:
                    record["title"] = original_title
                    row.record = record
                    row.save()
                    _BOOK_PAGE_CACHE.clear()
                    clear_all_read_caches()

        if wiki_path is not None:
            slug = wiki_path.rsplit("/", 1)[-1]
            self._cold()
            before_wiki = self.client.get(wiki_path)
            self.assertEqual(before_wiki.status_code, 200)
            self.assertNotIn(b"Wiki Speed Probe Heading", before_wiki.content)
            kb_row = KnowledgeBasePage.objects.filter(section=SECTION_WIKI, slug=slug).first()
            if kb_row is not None:
                original_title = kb_row.title
                kb_row.title = f"{original_title} Wiki Speed Probe Heading"
                kb_row.save()
                try:
                    after_wiki = self.client.get(wiki_path)
                    self.assertEqual(after_wiki.status_code, 200)
                    self.assertIn(b"Wiki Speed Probe Heading", after_wiki.content)
                finally:
                    kb_row.title = original_title
                    kb_row.save()
                    _WIKI_DETAIL_CACHE.clear()
                    clear_all_read_caches()


#: Write-heavy rows no wiki page reads: as whole apps (``events``,
#: ``event_registrants``, ``content``, ``cb_content_sync``) they replaced every
#: wiki page's pre-rendered fragments on each signup, reminder run, webhook or
#: social card, so the next readers paid a full cold rebuild (~260-300 ms,
#: 13-14 statements on the prod copy) for an unchanged page.
_NOISY_WRITE_MODELS = (
    "events.eventregistration",
    "events.seriesregistration",
    "events.eventreminder",
    "events.eventfeedback",
    "events.eventintegrationattempt",
    "event_registrants.eventregistration",
    "event_registrants.eventregistrationmeta",
    "event_registrants.eventregistrantidentity",
    "event_registrants.eventregistrantinterestsignal",
    "cb_content_sync.synclog",
    "cb_content_sync.webhooklog",
    "content.socialimage",
)

#: Rows a wiki fragment or the credited-people index is drawn from.
_WIKI_SOURCE_MODELS = (
    "content.synceddocument",
    "cb_content_sync.contentsource",
    "cb_knowledge_base.knowledgebasepage",
    "events.event",
    "events.eventhost",
    "events.host",
    "event_registrants.eventsponsor",
)


class WikiCacheMissChurnTests(TestCase):
    """Unrelated writes keep the wiki's shared entries (speed/wiki-cache-miss-deep)."""

    def _model(self, label: str):
        from django.apps import apps

        return apps.get_model(label)

    def test_noisy_writes_leave_the_wiki_and_catalogue_caches_alone(self) -> None:
        from content.wiki_person_links import _WIKI_PEOPLE_CACHE

        caches_under_test: dict[str, Any] = {
            "wiki-detail-fragments": _WIKI_DETAIL_CACHE,
            "wiki-person-links": _WIKI_PEOPLE_CACHE,
            "wiki-sync-stamp": wiki_reader._WIKI_STAMP_CACHE,
            "catalogue-synced-stamps": catalogue._SYNCED_STAMPS_CACHE,
            "catalogue-event-credit-stamp": catalogue._EVENT_CREDIT_STAMP_CACHE,
        }
        for label in _NOISY_WRITE_MODELS:
            model = self._model(label)
            for name, cache in caches_under_test.items():
                with self.subTest(model=label, cache=name):
                    self.assertFalse(cache.matches_model(model))
            with self.subTest(model=label, cache="media-index"):
                self.assertFalse(catalogue._MEDIA_INDEX_HOLDER.matches_model(model))

    def test_source_writes_still_replace_the_wiki_entries(self) -> None:
        from content.wiki_person_links import _WIKI_PEOPLE_CACHE

        for label in _WIKI_SOURCE_MODELS:
            model = self._model(label)
            with self.subTest(model=label):
                self.assertTrue(_WIKI_DETAIL_CACHE.matches_model(model))
                self.assertTrue(_WIKI_PEOPLE_CACHE.matches_model(model))
        for label in ("content.synceddocument", "cb_content_sync.contentsource"):
            with self.subTest(model=label, cache="catalogue-synced-stamps"):
                self.assertTrue(catalogue._SYNCED_STAMPS_CACHE.matches_model(self._model(label)))
                self.assertTrue(catalogue._MEDIA_INDEX_HOLDER.matches_model(self._model(label)))
        self.assertTrue(
            wiki_reader._WIKI_STAMP_CACHE.matches_model(
                self._model("cb_knowledge_base.knowledgebasepage")
            )
        )
        self.assertTrue(
            catalogue._EVENT_CREDIT_STAMP_CACHE.matches_model(self._model("events.event"))
        )

    def test_wiki_event_stamp_drops_only_the_registration_tables(self) -> None:
        import events.queries as event_queries

        stamp = tuple((index, f"t{index}") for index in range(7))
        registration_positions = event_queries._REGISTRATION_STAMP_POSITIONS
        moved = tuple(
            (part[0] + 100, "moved") if index in registration_positions else part
            for index, part in enumerate(stamp)
        )
        with mock.patch.object(event_queries, "_published_records_stamp", return_value=stamp):
            before = wiki_reader.wiki_event_stamp()
        with mock.patch.object(event_queries, "_published_records_stamp", return_value=moved):
            after = wiki_reader.wiki_event_stamp()
        self.assertEqual(before, after)
        self.assertEqual(len(before), len(stamp) - len(event_queries._REGISTRATION_STAMP_POSITIONS))
        for index in event_queries._REGISTRATION_STAMP_POSITIONS:
            self.assertNotIn(stamp[index], before)

        # Any other events table moving still moves the wiki's stamp.
        bumped = (((stamp[0][0] + 1), "new-event"), *stamp[1:])
        with mock.patch.object(event_queries, "_published_records_stamp", return_value=bumped):
            self.assertNotEqual(wiki_reader.wiki_event_stamp(), before)

    def test_a_registration_does_not_rebuild_a_warm_wiki_page(self) -> None:
        import events.queries as event_queries
        from core.ttl_cache import invalidate_ttl_caches_for_model

        wiki_path = _rich_wiki_path()
        if wiki_path is None:
            self.skipTest("no wiki rows in the reference fixture")
        _drop_process_caches()
        clear_all_read_caches()
        real_stamp = event_queries._published_records_stamp
        bump = {"registrations": 0}

        def stamp_with_registrations():
            parts = list(real_stamp())
            for index in event_queries._REGISTRATION_STAMP_POSITIONS:
                total, latest = parts[index]
                parts[index] = (total + bump["registrations"], latest)
            return tuple(parts)

        with (
            mock.patch.object(event_queries, "_published_records_stamp", stamp_with_registrations),
            mock.patch.object(
                wiki_content,
                "_build_wiki_detail_fragments",
                wraps=wiki_content._build_wiki_detail_fragments,
            ) as build,
        ):
            self.assertEqual(self.client.get(wiki_path).status_code, 200)
            self.assertEqual(build.call_count, 1)

            # A signup lands: both registration tables signal and their stamps move.
            bump["registrations"] += 1
            invalidate_ttl_caches_for_model(self._model("events.eventregistration"))
            invalidate_ttl_caches_for_model(self._model("event_registrants.eventregistration"))
            invalidate_ttl_caches_for_model(self._model("cb_content_sync.webhooklog"))
            self.assertEqual(self.client.get(wiki_path).status_code, 200)
            self.assertEqual(build.call_count, 1, "a registration rebuilt the wiki fragments")

            # An event write still rebuilds the page.
            invalidate_ttl_caches_for_model(self._model("events.event"))
            self.assertEqual(self.client.get(wiki_path).status_code, 200)
            self.assertEqual(build.call_count, 2)

    def test_wiki_stamp_cache_uses_long_shared_ttl_and_zero_warm_sql(self) -> None:
        self.assertGreaterEqual(wiki_reader._WIKI_STAMP_CACHE.shared_ttl_seconds, 600.0)
        _drop_process_caches()
        clear_all_read_caches()
        first = wiki_reader.wiki_sync_stamp()
        _drop_process_caches()
        with CaptureQueriesContext(connection) as ctx:
            second = wiki_reader.wiki_sync_stamp()
        self.assertEqual(first, second)
        self.assertEqual(len(ctx), 0)

    def test_public_prefetch_tailors_entries_for_wiki_people_and_books(self) -> None:
        from content import public_prefetch
        from events import queries as event_queries

        book_entries = public_prefetch._stamp_entries(
            "/books/some-book.html", editorial_only=False, event_detail=False
        )
        self.assertEqual(book_entries, [(catalogue._SYNCED_STAMPS_CACHE._shared, "all")])

        people_entries = public_prefetch._stamp_entries(
            "/people/some-person.html", editorial_only=False, event_detail=False
        )
        people_caches = [cache for cache, _ in people_entries]
        self.assertIn(catalogue._SYNCED_STAMPS_CACHE._shared, people_caches)
        self.assertIn(catalogue._EVENT_CREDIT_STAMP_CACHE._shared, people_caches)
        self.assertIn(event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared, people_caches)
        self.assertNotIn(wiki_reader._WIKI_STAMP_CACHE._shared, people_caches)

        wiki_entries = public_prefetch._stamp_entries(
            "/wiki/some-topic", editorial_only=False, event_detail=False
        )
        wiki_caches = [cache for cache, _ in wiki_entries]
        self.assertIn(catalogue._SYNCED_STAMPS_CACHE._shared, wiki_caches)
        self.assertIn(event_queries._PUBLISHED_RECORDS_STAMP_CACHE._shared, wiki_caches)
        self.assertIn(wiki_reader._WIKI_STAMP_CACHE._shared, wiki_caches)
        self.assertNotIn(catalogue._EVENT_CREDIT_STAMP_CACHE._shared, wiki_caches)

    def test_cold_slug_wiki_and_person_batch_shared_reads_and_skip_graph_rescan(self) -> None:
        from content import person_content
        from core.ttl_cache import prefetch_shared_entries

        pages = wiki_reader.wiki_pages()
        people = catalogue.people()
        books = catalogue.books()
        if len(pages) < 2 or len(people) < 2 or not books:
            self.skipTest("need at least 2 wiki pages, 2 people, and 1 book in fixture")

        # 1. Warm shared episode-graph-derived + person-paths + registration-counts via first slug.
        _drop_process_caches()
        clear_all_read_caches()
        self.assertEqual(self.client.get(pages[0]["public_path"]).status_code, 200)
        self.assertEqual(self.client.get(people[0]["public_path"]).status_code, 200)

        # 2. Cold second wiki slug on a cold worker: must not re-read/validate wiki_graph,
        #    and must batch miss dependencies in one prefetch_shared_entries call.
        _drop_process_caches()
        with (
            mock.patch.object(
                wiki_content,
                "_published_episode_concepts",
                side_effect=AssertionError(
                    "warm _EPISODE_GRAPH_DERIVED_CACHE must skip _published_episode_concepts"
                ),
            ),
            mock.patch(
                "core.ttl_cache.prefetch_shared_entries",
                wraps=prefetch_shared_entries,
            ) as spy_prefetch,
        ):
            cold_wiki = self.client.get(pages[1]["public_path"])
        self.assertEqual(cold_wiki.status_code, 200)
        self.assertTrue(
            any(
                any(c is wiki_content._EPISODE_GRAPH_DERIVED_CACHE._shared for c, _ in call.args[0])
                for call in spy_prefetch.call_args_list
            )
        )
        warm_wiki = self.client.get(pages[1]["public_path"])
        self.assertEqual(cold_wiki.content, warm_wiki.content)

        # 3. Cold second person slug on a cold worker: must skip wiki_graph and batch dependencies.
        _drop_process_caches()
        with (
            mock.patch.object(
                wiki_content,
                "_published_episode_concepts",
                side_effect=AssertionError(
                    "warm _EPISODE_GRAPH_DERIVED_CACHE must skip _published_episode_concepts"
                ),
            ),
            mock.patch(
                "core.ttl_cache.prefetch_shared_entries",
                wraps=prefetch_shared_entries,
            ) as spy_prefetch_person,
        ):
            cold_person = self.client.get(people[1]["public_path"])
        self.assertEqual(cold_person.status_code, 200)
        self.assertTrue(
            any(
                any(c is catalogue._PERSON_PATHS_CACHE for c, _ in call.args[0])
                for call in spy_prefetch_person.call_args_list
            )
        )
        warm_person = self.client.get(people[1]["public_path"])
        self.assertEqual(cold_person.content, warm_person.content)
        self.assertIsNotNone(person_content.shared_person_view(people[1]["slug"]))

        # 4. Book HTML identical cold vs warm.
        _drop_process_caches()
        clear_all_read_caches()
        cold_book = self.client.get(books[0]["public_path"])
        warm_book = self.client.get(books[0]["public_path"])
        self.assertEqual(cold_book.status_code, 200)
        self.assertEqual(cold_book.content, warm_book.content)

    def test_episode_graph_derived_cache_invalidates_only_on_source_writes(self) -> None:
        cache = wiki_content._EPISODE_GRAPH_DERIVED_CACHE
        for label in (
            "cb_knowledge_base.knowledgebasepage",
            "content.synceddocument",
            "cb_content_sync.contentsource",
            "events.event",
        ):
            self.assertTrue(cache.matches_model(self._model(label)), label)
        for noisy in (
            "events.eventregistration",
            "event_registrants.eventregistration",
            "cb_content_sync.webhooklog",
        ):
            self.assertFalse(cache.matches_model(self._model(noisy)), noisy)
