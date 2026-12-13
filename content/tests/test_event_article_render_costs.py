"""Uncached event and article renders (intake fa3ac061).

On 10 Dec 2026 a past event's page miss ran 4 statements and 33 ms of CPU:
its Q&A link was keyed by the minute (rebuilt, two statements, on nearly every
miss) and the speaker biographies, social card and JSON-LD were composed per
request; the page itself lived an hour at the origin although the edge keeps
it a day.  An event that is over now reads one composed shared value and a
day-long Q&A link, and its page is stored for a day; upcoming and running
events keep the minute-bucketed link and the hour.  A blog article's rendered
body depended on every family; it now moves only with the article.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from core import page_cache, shared_public_cache
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.page_cache import (
    COURSES_FAMILY,
    EVENTS_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    PAGE_CACHE_TABLE,
    PAGE_CACHE_TTL_SECONDS,
    RELEASE_STABLE_PAGE_TTL_SECONDS,
    drop_stored_pages,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
)
from events.lifecycle import has_ended
from events.queries import published_event_records

EVENT_VIEW = "content.public_views.event_detail"
ARTICLE_VIEW = "content.public_views.article_detail"


def _app_statements(captured: CaptureQueriesContext) -> list[str]:
    # The shared cache is a database table in tests (Redis in production).
    return [
        query["sql"]
        for query in captured.captured_queries
        if PAGE_CACHE_TABLE not in query["sql"] and "SAVEPOINT" not in query["sql"]
    ]


class _Recorder:
    """The shared values a request builds and the TTL its page is stored with."""

    def __init__(self) -> None:
        self.built: list[str] = []
        self.keys: list[tuple[str, str]] = []
        self.page_ttls: list[int | None] = []

    def __enter__(self) -> _Recorder:
        real_build = shared_public_cache._audited_build
        real_template = shared_public_cache._key_template
        real_store = page_cache.store_response

        def build(name: str, builder: Any, families: Any) -> Any:
            self.built.append(name)
            return real_build(name, builder, families)

        def template(name: str, parts: Any, bucket: str, *args: Any, **kwargs: Any) -> str:
            self.keys.append((name, bucket))
            return real_template(name, parts, bucket, *args, **kwargs)

        def store(key: str, response: Any, **kwargs: Any) -> None:
            self.page_ttls.append(kwargs.get("ttl"))
            real_store(key, response, **kwargs)

        self._patches: list[Any] = [
            mock.patch.object(shared_public_cache, "_audited_build", build),
            mock.patch.object(shared_public_cache, "_key_template", template),
            mock.patch.object(page_cache, "store_response", store),
        ]
        for patch in self._patches:
            patch.start()
        return self

    def __exit__(self, *exc: object) -> None:
        for patch in self._patches:
            patch.stop()


class _EventPages(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _ended_event(self) -> dict[str, Any]:
        from datetime import datetime

        for record in published_event_records():
            start = datetime.fromisoformat(record["starts_at"])
            end = datetime.fromisoformat(record["ends_at"]) if record.get("ends_at") else None
            if has_ended(start, end) and any("host_id" in s for s in record["speakers"]):
                return record
        self.skipTest("the fixture catalogue has no ended event with a linked speaker")

    def _create_event(self, start, end=None):
        from community_base.events.models import Event

        public_id = 9700 + Event.objects.count()
        event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=public_id,
            slug=f"render-cost-event-{public_id}",
            title=f"Render Cost Event {public_id}",
            status="upcoming",
            start_datetime=start,
            end_datetime=end,
        )
        _drop_process_caches()
        return f"/events/{event.public_id}/{event.slug}"

    def _miss(self, path: str) -> tuple[Any, list[str], _Recorder]:
        drop_stored_pages(EVENT_VIEW, [path])
        with _Recorder() as recorder, CaptureQueriesContext(connection) as captured:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        return response, _app_statements(captured), recorder

    def _ended_events(self) -> list[dict[str, Any]]:
        from datetime import datetime

        return [
            record
            for record in published_event_records()
            if has_ended(
                datetime.fromisoformat(record["starts_at"]),
                datetime.fromisoformat(record["ends_at"]) if record.get("ends_at") else None,
            )
        ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, SHARED_PUBLIC_FAMILY_AUDIT=True)
class EventPageRenderCostTests(_EventPages):
    """AC2: a past event's uncached render runs at most 2 statements and is kept a day."""

    def test_an_ended_events_miss_runs_at_most_two_statements(self) -> None:
        path = self._ended_event()["public_path"]
        first, cold_statements, recorder = self._miss(path)
        self.assertIn("event-page-ended", recorder.built)
        self.assertIn("ended-event-qna-links", recorder.built)
        self.assertIn("event-host-titles", recorder.built)
        # A later miss (the page expired, or a family it does not read moved):
        # the composed record and the Q&A link come from the shared cache.
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
        response, statements, recorder = self._miss(path)
        self.assertEqual(recorder.built, [])
        self.assertLessEqual(len(statements), 2, statements)
        self.assertLess(len(statements), len(cold_statements))
        self.assertEqual(response.content, first.content)
        # Kept a day at the origin, as at the edge.
        self.assertEqual(recorder.page_ttls, [RELEASE_STABLE_PAGE_TTL_SECONDS])
        # The Q&A link is no longer keyed by the minute.
        self.assertNotIn(
            ("event-qna-link", timezone.now().strftime("%Y-%m-%dT%H:%M")), recorder.keys
        )

    def test_a_sweep_of_ended_events_pays_the_site_wide_reads_once(self) -> None:
        # After an events write every past page and its values are cold; a
        # crawler then walks them.  The host titles and Q&A links are read
        # once for all of them, so each later page builds its record from
        # the event row alone.
        ended = self._ended_events()[:4]
        if len(ended) < 3:
            self.skipTest("the fixture catalogue has fewer than three ended events")
        self._miss(ended[0]["public_path"])
        for record in ended[1:]:
            with self.subTest(path=record["public_path"]):
                _, statements, recorder = self._miss(record["public_path"])
                self.assertIn("event-page-ended", recorder.built)
                self.assertNotIn("event-host-titles", recorder.built)
                self.assertNotIn("ended-event-qna-links", recorder.built)
                self.assertLessEqual(len(statements), 2, statements)

    @override_settings(CATALOGUE_MEDIA_INDEX_BACKGROUND_REFRESH=True)
    def test_a_sweep_minutes_apart_reads_no_catalogue_stamps(self) -> None:
        # Production, 10 Dec after 36479e50: crawler misses on past events
        # came a minute or more apart, so the catalogue's stamp caches (a
        # minute long) had expired before each one and every page paid their
        # aggregates (db_n p50 6).  The ended page's record and profiles are
        # held for the generation instead.
        from core.navigation import public_primary_navigation
        from core.site_settings import public_announcement
        from core.ttl_cache import clear_all_ttl_caches

        ended = self._ended_events()[:4]
        if len(ended) < 3:
            self.skipTest("the fixture catalogue has fewer than three ended events")
        self._miss(ended[0]["public_path"])
        for record in ended[1:]:
            with self.subTest(path=record["public_path"]):
                clear_all_ttl_caches()
                # The site chrome every other route refreshes meanwhile.
                public_announcement()
                public_primary_navigation()
                _, statements, recorder = self._miss(record["public_path"])
                self.assertIn("event-page-ended", recorder.built)
                self.assertLessEqual(len(statements), 2, statements)
        # A later miss on a page whose value is built: the event row, and the
        # site-wide catalogue stamp the speaker chips read (shared with every
        # page that names a person) at most.
        clear_all_ttl_caches()
        public_announcement()
        public_primary_navigation()
        _, statements, recorder = self._miss(ended[1]["public_path"])
        self.assertEqual(recorder.built, [])
        self.assertLessEqual(len(statements), 2, statements)
        self.assertIn("events_event", statements[0])

    def test_an_event_edit_refreshes_the_page(self) -> None:
        from community_base.events.models import Event

        record = self._ended_event()
        path = record["public_path"]
        self._miss(path)
        event = Event.objects.get(content_id=record["identity_id"])
        with self.captureOnCommitCallbacks(execute=True):
            event.title = "A retitled past event"
            event.save()
        _drop_process_caches()
        response = self.client.get(path, follow=True)
        self.assertContains(response, "A retitled past event")

    def test_a_speaker_edit_refreshes_the_page(self) -> None:
        from community_base.events.models import Host

        record = self._ended_event()
        path = record["public_path"]
        self._miss(path)
        host_id = next(s["host_id"] for s in record["speakers"] if "host_id" in s)
        host = Host.objects.get(pk=host_id)
        with self.captureOnCommitCallbacks(execute=True):
            host.title = "Principal Render Cost Engineer"
            host.save()
        response = self.client.get(path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "miss")
        self.assertContains(response, "Principal Render Cost Engineer")

    def test_an_upcoming_event_keeps_the_minute_link_and_the_hour(self) -> None:
        path = self._create_event(timezone.now() + timedelta(days=5))
        _, _, recorder = self._miss(path)
        self.assertNotIn("event-page-ended", recorder.built)
        self.assertIn("event-qna-link", recorder.built)
        self.assertTrue(any(name == "event-qna-link" and bucket for name, bucket in recorder.keys))
        self.assertEqual(recorder.page_ttls, [PAGE_CACHE_TTL_SECONDS])

    def test_a_running_event_keeps_the_minute_link_and_the_hour(self) -> None:
        now = timezone.now()
        path = self._create_event(now - timedelta(minutes=30), now + timedelta(hours=1))
        _, _, recorder = self._miss(path)
        self.assertNotIn("event-page-ended", recorder.built)
        self.assertTrue(any(name == "event-qna-link" and bucket for name, bucket in recorder.keys))
        self.assertEqual(recorder.page_ttls, [PAGE_CACHE_TTL_SECONDS])


class _ArticlePages(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        articles = catalogue.articles()
        if not articles:
            self.skipTest("the fixture catalogue has no article")
        self.path = articles[0]["public_path"]

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _built(self) -> list[str]:
        drop_stored_pages(ARTICLE_VIEW, [self.path])
        with _Recorder() as recorder:
            response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        return recorder.built


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, SHARED_PUBLIC_FAMILY_AUDIT=True)
class ArticleViewValueTests(_ArticlePages):
    """AC5: the rendered article moves only with the article."""

    def test_event_course_and_knowledge_base_writes_keep_the_rendered_body(self) -> None:
        self.assertIn("article-view", self._built())
        for family in (EVENTS_FAMILY, COURSES_FAMILY, KNOWLEDGE_BASE_FAMILY):
            with self.subTest(family=family):
                invalidate_anonymous_page_cache(family=family)
                self.assertNotIn("article-view", self._built())

    def test_member_reuses_anonymous_article_composition_and_keeps_member_chrome(self) -> None:
        from django.contrib.auth import get_user_model

        member = get_user_model().objects.create_user(
            username="article-cache-member@example.invalid",
            email="article-cache-member@example.invalid",
        )
        anonymous = self.client.get(self.path)
        self.assertContains(anonymous, 'data-authenticated="false"')
        self.client.force_login(member)
        _drop_process_caches()
        with mock.patch.object(catalogue, "article", wraps=catalogue.article) as article_read:
            response = self.client.get(self.path)
        self.assertContains(response, 'data-authenticated="true"')
        self.assertContains(response, f'data-account-id="{member.pk}"')
        article_read.assert_not_called()

    def test_an_article_change_rebuilds_the_body(self) -> None:
        from content.models import SyncedDocument

        self.assertIn("article-view", self._built())
        document = SyncedDocument.objects.filter(content_kind="article").first()
        if document is None:
            self.skipTest("the fixture articles are not synced documents")
        with self.captureOnCommitCallbacks(execute=True):
            document.save()
        self.assertIn("article-view", self._built())


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, SHARED_PUBLIC_FAMILY_AUDIT=True)
class EventPageFollowUpTests(_EventPages):
    """Production 12 Dec 2026 (AC6 still open): the misses that remained after AC2.

    145 of 253 event-detail misses in 4 h were the ~25 upcoming pages,
    re-rendered once a registration anywhere was five minutes old, and every
    one of the 108 ended-event misses also built its value.
    """

    def test_an_upcoming_page_is_not_re_rendered_by_a_registration(self) -> None:
        from core.page_cache import _COUNTS_CHANGED_KEY

        path = self._create_event(timezone.now() + timedelta(days=5))
        first, _, recorder = self._miss(path)
        self.assertContains(first, "data-registration-count-url")
        self.assertEqual(recorder.page_ttls, [PAGE_CACHE_TTL_SECONDS])
        # A registration elsewhere, long enough ago to have re-rendered a
        # count-bearing page: the page's script fetches the live count, so the
        # stored page is still served.
        stored_at_later = page_cache.time.time() + 3600
        page_cache._backend().set(_COUNTS_CHANGED_KEY, stored_at_later - 1, 3600)
        with mock.patch.object(page_cache.time, "time", return_value=stored_at_later):
            response = self.client.get(path)
        self.assertEqual(response.wsgi_request.META[PAGE_CACHE_ENVIRON_KEY], "hit")
        self.assertEqual(response.content, first.content)

    def test_an_upcoming_page_is_never_kept_past_its_start(self) -> None:
        path = self._create_event(timezone.now() + timedelta(minutes=10))
        _, _, recorder = self._miss(path)
        self.assertEqual(len(recorder.page_ttls), 1)
        ttl = recorder.page_ttls[0]
        assert ttl is not None
        self.assertLessEqual(ttl, 600)
        self.assertGreater(ttl, 500)

    def test_an_upcoming_page_reads_the_shared_host_titles(self) -> None:
        path = self._create_event(timezone.now() + timedelta(days=5))
        self._miss(path)
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        _, statements, recorder = self._miss(path)
        self.assertNotIn("event-host-titles", recorder.built)
        self.assertFalse(
            any("events_host" in sql and "WHERE" in sql and " IN (" in sql for sql in statements),
            statements,
        )

    def test_prebuilt_ended_values_leave_a_crawler_miss_only_the_render(self) -> None:
        from content.event_page_values import prebuild_ended_event_values
        from core.navigation import public_primary_navigation
        from core.site_settings import public_announcement

        ended = self._ended_events()[:3]
        if not ended:
            self.skipTest("the fixture catalogue has no ended event")
        built = prebuild_ended_event_values()
        self.assertGreaterEqual(built, len(ended))
        # Done for this generation: the next refresher tick builds nothing.
        self.assertEqual(prebuild_ended_event_values(), 0)
        # The site chrome every other route keeps warm.
        public_announcement()
        public_primary_navigation()
        for record in ended:
            with self.subTest(path=record["public_path"]):
                _, statements, recorder = self._miss(record["public_path"])
                self.assertEqual(recorder.built, [])
                self.assertLessEqual(len(statements), 2, statements)
        # An events write re-keys the values; the next tick builds them again.
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        self.assertGreaterEqual(prebuild_ended_event_values(), len(ended))

    def test_the_prebuild_stops_at_its_budget_and_resumes(self) -> None:
        from content import event_page_values

        if len(self._ended_events()) < 2:
            self.skipTest("the fixture catalogue has fewer than two ended events")
        with mock.patch.object(event_page_values, "PREBUILD_BATCH_SIZE", 1):
            first = event_page_values.prebuild_ended_event_values(budget_seconds=0)
            self.assertEqual(first, 1)
            rest = event_page_values.prebuild_ended_event_values()
        self.assertGreaterEqual(rest, 1)
        self.assertEqual(event_page_values.prebuild_ended_event_values(), 0)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, SHARED_PUBLIC_FAMILY_AUDIT=True)
class ArticleViewReleaseTests(_ArticlePages):
    """The rendered article survives a release that changes ``content.public_views``."""

    def test_a_change_to_the_route_module_keeps_the_rendered_body(self) -> None:
        import content.public_views as public_views

        self.assertIn("article-view", self._built())
        real_digest = shared_public_cache.source_digest

        def digest(filename: str) -> str:
            if filename == public_views.__file__:
                return "changed-route"
            return real_digest(filename)

        with mock.patch.object(shared_public_cache, "source_digest", digest):
            self.assertNotIn("article-view", self._built())
