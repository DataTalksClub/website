"""The page cache stays warm through unrelated writes (intake 78b03d11).

On 9 Dec 2026 64-66% of anonymous requests missed the page cache on a healthy
host.  Docs and wiki syncs re-saved every page on every push, each save bumped
the global generation, lessons, docs, blog, Academy and FAQ pages depended on
every family, past event pages re-rendered after every registration, and the
shared values and member home were keyed on every family at once.  These tests
pin that an unrelated write leaves a stored page (or value) alone and that a
write to what the page shows still refreshes it.
"""

from __future__ import annotations

import inspect
import re
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.media import media_store
from community_base.content_sync.parsers import get_parser
from community_base.knowledge_base.models import (
    SECTION_DOCS,
    STATUS_PUBLISHED,
    KnowledgeBasePage,
)
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import connection
from django.db.models.signals import post_save
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches
from content.tests.test_sync_parsers import (
    _docs_page,
    _source,
    _write_tree,
)
from core import shared_public_cache
from core.page_cache import (
    _COUNTS_CHANGED_KEY,
    CONTENT_FAMILY,
    COUNT_FRESHNESS_SECONDS,
    COURSES_FAMILY,
    EVENTS_FAMILY,
    KNOWLEDGE_BASE_FAMILY,
    PROJECT_GALLERY_FAMILY,
    _backend,
    _handle_model_write,
    _write_family,
    _write_kind,
    coalesced_invalidations,
    invalidate_anonymous_page_cache,
    reset_page_cache_state,
    view_families,
)
from courses.models import Course, SharedLesson
from courses.services.curriculum_import import import_course_repository_curriculum
from courses.tests.test_shared_curriculum_import import fixture_snapshot, make_command
from test_support.cache_clearing import clear_all_read_caches


def _tables(statements: list[dict[str, Any]]) -> set[str]:
    tables: set[str] = set()
    for query in statements:
        tables.update(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', query["sql"]))
    return tables


def _family_by_table() -> dict[str, str]:
    found: dict[str, str] = {}
    for model in apps.get_models(include_auto_created=True):
        family = _write_family(model)
        if family is not None and _write_kind(model) != "private":
            found[model._meta.db_table] = family
    return found


def _cold() -> None:
    _drop_process_caches()
    clear_all_read_caches()
    caches["default"].clear()
    reset_page_cache_state()


class _PageFixture(TestCase):
    """Reference data plus a shared-curriculum course and the Academy tree."""

    def setUp(self) -> None:
        super().setUp()
        _cold()
        import_course_repository_curriculum(make_command(fixture_snapshot()))
        from academy.tests.content import publish

        publish()
        _cold()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def pages(self) -> dict[str, str]:
        """One path per newly scoped view."""

        lesson = SharedLesson.objects.select_related("module__curriculum__course").first()
        assert lesson is not None
        module = lesson.module
        course: Course = module.curriculum.course
        docs = (
            KnowledgeBasePage.objects.filter(section=SECTION_DOCS, status=STATUS_PUBLISHED)
            .exclude(public_path="/docs/")
            .exclude(public_path__isnull=True)
            .first()
        )
        assert docs is not None and docs.public_path
        transcripts = [
            record
            for record in catalogue.podcasts()
            if record.get("has_transcript") or record.get("transcript")
        ]
        pages = {
            "content.public_views.collection_hub": "/blog",
            "content.public_views.article_detail": catalogue.articles()[0]["public_path"],
            "content.public_views.podcast_hub": "/podcast",
            "content.public_views.podcast_detail": catalogue.podcasts()[0]["public_path"],
            "content.public_views.podcast_transcript": (
                f"{transcripts[0]['public_path']}/transcript"
            ),
            "content.review_views.docs_home": "/docs",
            "content.review_views.docs_page": docs.public_path.rstrip("/"),
            "content.review_views.faq_home": "/faq",
            "content.review_views.course_faq": "/courses/de-zoomcamp/faq",
            "content.review_views.course_faq_module": "/courses/de-zoomcamp/faq/templating",
            "content.public_views.wiki_graph": "/wiki/graph",
            "content.public_views.wiki_search": "/wiki/search",
            "academy.views.page": "/academy",
            "courses.views.shared_course.shared_lesson_view": (
                f"/courses/{course.slug}/{module.slug}/{lesson.slug}"
            ),
        }
        for view_path, path in pages.items():
            match = resolve(path.split("?")[0])
            self.assertEqual(f"{match.func.__module__}.{match.func.__name__}", view_path, path)
        return pages

    def get(self, path: str) -> Any:
        # A fresh client each time: a page that sets a cookie must not turn
        # the next request into a private one.
        return Client().get(path)

    def store(self, *paths: str) -> None:
        for path in paths:
            first = self.get(path)
            self.assertEqual(first.status_code, 200, path)
            self.assertEqual(self.get(path).headers.get("X-Page-Cache"), "HIT", path)

    def is_hit(self, path: str) -> bool:
        return bool(self.get(path).headers.get("X-Page-Cache") == "HIT")

    def commit_write(self, label: str, instance: Any = None) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model(label), instance=instance)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ScopedViewFamilyTests(_PageFixture):
    def test_scoped_views_read_no_table_of_a_family_they_do_not_declare(self) -> None:
        family_by_table = _family_by_table()
        for view_path, path in self.pages().items():
            with self.subTest(view=view_path, path=path):
                _cold()
                with CaptureQueriesContext(connection) as captured:
                    response = self.get(path)
                self.assertEqual(response.status_code, 200, path)
                read = {
                    family_by_table[table]
                    for table in _tables(captured.captured_queries)
                    if table in family_by_table
                }
                self.assertLessEqual(read, set(view_families(view_path)))

    def test_an_event_write_leaves_lesson_docs_blog_academy_and_faq_pages(self) -> None:
        pages = self.pages()
        kept = [path for view, path in pages.items() if EVENTS_FAMILY not in view_families(view)]
        # Episode pages list the guest's events and Academy pages their info
        # sessions: both stay on the events family.
        self.assertIn(EVENTS_FAMILY, view_families("content.public_views.podcast_detail"))
        self.assertIn(EVENTS_FAMILY, view_families("academy.views.page"))
        self.store(*kept)
        self.commit_write("events.event")
        self.commit_write("events.eventseries")
        for path in kept:
            self.assertTrue(self.is_hit(path), path)

    def test_a_write_to_what_a_page_shows_still_refreshes_it(self) -> None:
        pages = self.pages()
        cases = (
            ("cb_knowledge_base.knowledgebasepage", "content.review_views.docs_page"),
            ("courses.sharedlesson", "courses.views.shared_course.shared_lesson_view"),
            ("content.synceddocument", "academy.views.page"),
            ("content.synceddocument", "content.public_views.article_detail"),
            ("content.synceddocument", "content.review_views.course_faq"),
            ("events.event", "content.public_views.podcast_detail"),
        )
        for label, view in cases:
            with self.subTest(write=label, view=view):
                path = pages[view]
                self.store(path)
                self.commit_write(label)
                self.assertFalse(self.is_hit(path), path)

    def test_a_docs_sync_leaves_every_page_that_reads_no_documentation(self) -> None:
        pages = self.pages()
        kept = [
            path for view, path in pages.items() if KNOWLEDGE_BASE_FAMILY not in view_families(view)
        ]
        docs = pages["content.review_views.docs_page"]
        self.store(docs, *kept)
        self.commit_write("cb_knowledge_base.knowledgebasepage")
        for path in kept:
            self.assertTrue(self.is_hit(path), path)
        self.assertFalse(self.is_hit(docs))

    def test_a_wiki_graph_write_refreshes_the_podcast_listing(self) -> None:
        from content.models import SyncedDocument

        path = self.pages()["content.public_views.podcast_hub"]
        self.store(path)
        self.commit_write("content.synceddocument", SyncedDocument(content_kind="wiki_graph"))
        self.assertFalse(self.is_hit(path), path)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class PastEventCountTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _cold()
        html = self.client.get("/events/past").content.decode()
        links = [
            link
            for link in re.findall(r'href="(/events/[^"#?]+)"', html)
            if link.rstrip("/") not in {"/events", "/events/past"}
            and not link.startswith("/events/series")
        ]
        self.assertTrue(links, "fixture needs a past event")
        self.path = links[0]
        _cold()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def test_a_registration_no_longer_makes_a_past_event_page_stale(self) -> None:
        Client().get(self.path)
        self.assertEqual(Client().get(self.path).headers.get("X-Page-Cache"), "HIT")
        # A registration anywhere marks counts changed; the page is old enough
        # for the count-freshness rule to re-render a count-sensitive page.
        _backend().set(_COUNTS_CHANGED_KEY, time.time() + 1, 600)
        later = time.time() + COUNT_FRESHNESS_SECONDS + 60
        with mock.patch("core.page_cache.time.time", return_value=later):
            self.assertEqual(Client().get(self.path).headers.get("X-Page-Cache"), "HIT")
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model("events.event"))
        self.assertNotEqual(Client().get(self.path).headers.get("X-Page-Cache"), "HIT")


class _Saves:
    def __init__(self, label: str) -> None:
        self.label = label
        self.count = 0

    def __call__(self, sender: Any, **kwargs: Any) -> None:
        if sender._meta.label_lower == self.label:
            self.count += 1


@contextmanager
def _counting_saves(label: str) -> Iterator[_Saves]:
    saves = _Saves(label)
    post_save.connect(saves, weak=False, dispatch_uid=f"test-page-cache-families-{label}")
    try:
        yield saves
    finally:
        post_save.disconnect(dispatch_uid=f"test-page-cache-families-{label}")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class KnowledgeBaseSyncTests(TestCase):
    TREE = {
        "index.md": _docs_page("Docs Home"),
        "general/one.md": _docs_page("One", parent="Docs Home"),
        "general/two.md": _docs_page("Two", parent="Docs Home"),
    }

    def setUp(self) -> None:
        super().setUp()
        KnowledgeBasePage.objects.filter(section=SECTION_DOCS).delete()
        self.source = _source("dtc-docs")
        self.parser = get_parser("docs")

    def _sync(self, tree: dict[str, bytes], commit: str) -> list[str]:
        actions = []
        with ImmutableCheckout(_write_tree(tree), commit_sha=commit) as checkout:
            for item in self.parser.discover(checkout, self.source):
                actions.append(self.parser.upsert(item, self.source, media_store()).action)
        return actions

    def test_a_push_that_changes_no_page_writes_no_row_and_bumps_nothing(self) -> None:
        self._sync(self.TREE, "a" * 40)
        with (
            _counting_saves("cb_knowledge_base.knowledgebasepage") as saves,
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
            coalesced_invalidations(),
        ):
            actions = self._sync({**self.TREE, "README.md": b"new readme\n"}, "b" * 40)
        self.assertEqual(set(actions), {"unchanged"})
        self.assertEqual(saves.count, 0)
        bump.assert_not_called()

    def test_a_sync_that_changes_pages_bumps_the_knowledge_base_family_once(self) -> None:
        self._sync(self.TREE, "a" * 40)
        changed = {
            **self.TREE,
            "general/one.md": _docs_page("One", parent="Docs Home", body="Edited.\n"),
            "general/two.md": _docs_page("Two", parent="Docs Home", body="Edited.\n"),
        }
        with (
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
            coalesced_invalidations(),
        ):
            actions = self._sync(changed, "c" * 40)
        self.assertEqual(Counter(actions)["updated"], 2)
        self.assertEqual(
            [call.kwargs.get("family") for call in bump.call_args_list],
            [KNOWLEDGE_BASE_FAMILY],
        )

    def test_the_content_sync_runs_inside_one_coalesced_block(self) -> None:
        from content_sync import ci_trigger

        source = inspect.getsource(ci_trigger.run_sync)
        self.assertRegex(source, r"coalesced_invalidations\(\):\s+log = sync_content_source")

    def test_wiki_singletons_join_the_knowledge_base_family(self) -> None:
        from content.models import SyncedDocument

        model = apps.get_model("content.synceddocument")
        for kind in ("wiki_graph", "wiki_search", "wiki_assets", "wiki_course_archive"):
            self.assertEqual(
                _write_family(model, SyncedDocument(content_kind=kind)), KNOWLEDGE_BASE_FAMILY
            )
        # Every other synced kind joins the content family (intake 51f0348a):
        # a content sync orphans only the pages that read the synced tables.
        for kind in (
            "article",
            "podcast",
            "book",
            "people",
            "faq",
            "download_worksheet",
            "media",
            "slack_page",
            "podcast_platforms",
            "course",
        ):
            self.assertEqual(
                _write_family(model, SyncedDocument(content_kind=kind)), CONTENT_FAMILY
            )
        self.assertEqual(_write_family(model), CONTENT_FAMILY)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ContentSyncTests(TestCase):
    """A docs/knowledge-base sync and a content sync orphan at most the pages
    that read the synced tables, at most once per sync run (intake 51f0348a).

    On 9 Dec 2026 the docs sync committed each page separately, so the
    per-commit batch did not merge and 112 knowledge-base writes each bumped
    the global generation; content syncs, a contenttypes row written by the
    boot after a model-adding release, and a resource-settings write did the
    same.  Each global bump orphaned all ~2,500 stored pages.
    """

    def test_a_content_sync_bumps_the_content_family_once_per_run(self) -> None:
        from content.models import SyncedDocument

        model = apps.get_model("content.synceddocument")
        rows = [SyncedDocument(content_kind=kind) for kind in ("article", "podcast")]
        with (
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
            coalesced_invalidations(),
        ):
            for row in rows:
                _handle_model_write(sender=model, instance=row)
        self.assertEqual(
            [call.kwargs.get("family") for call in bump.call_args_list],
            [CONTENT_FAMILY],
        )

    def test_uncoalesced_content_commits_stay_inside_the_content_family(self) -> None:
        from content.models import SyncedDocument

        model = apps.get_model("content.synceddocument")
        rows = [SyncedDocument(content_kind=kind) for kind in ("article", "podcast")]
        with mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump:
            for row in rows:
                with self.captureOnCommitCallbacks(execute=True):
                    _handle_model_write(sender=model, instance=row)
        # One bump per commit, but never the global one: even an uncoalesced
        # sync leaves every page that reads no synced content alone.
        self.assertEqual(
            [call.kwargs.get("family") for call in bump.call_args_list],
            [CONTENT_FAMILY, CONTENT_FAMILY],
        )

    def test_a_resource_settings_write_bumps_the_content_family(self) -> None:
        with (
            mock.patch("core.page_cache.invalidate_anonymous_page_cache") as bump,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _handle_model_write(sender=apps.get_model("content.resourcepagesettings"))
        self.assertEqual(
            [call.kwargs.get("family") for call in bump.call_args_list],
            [CONTENT_FAMILY],
        )


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ContentScopedPageTests(_PageFixture):
    """A content sync refreshes only the pages that read the synced tables."""

    def _kept(self, pages: dict[str, str]) -> list[str]:
        kept = [path for view, path in pages.items() if CONTENT_FAMILY not in view_families(view)]
        self.assertTrue(kept, "fixture needs a page that reads no synced content")
        return kept

    def test_a_content_sync_leaves_pages_that_read_no_synced_content(self) -> None:
        from content.models import SyncedDocument

        pages = self.pages()
        kept = self._kept(pages)
        refreshed = [
            pages["content.public_views.article_detail"],
            pages["content.public_views.podcast_detail"],
        ]
        self.store(*refreshed, *kept)
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(
                sender=apps.get_model("content.synceddocument"),
                instance=SyncedDocument(content_kind="article"),
            )
        for path in kept:
            self.assertTrue(self.is_hit(path), path)
        for path in refreshed:
            self.assertFalse(self.is_hit(path), path)

    def test_a_resource_settings_write_refreshes_only_content_reading_pages(self) -> None:
        pages = self.pages()
        kept = self._kept(pages)
        refreshed = [pages["content.public_views.article_detail"]]
        self.store(*refreshed, *kept)
        self.commit_write("content.resourcepagesettings")
        for path in kept:
            self.assertTrue(self.is_hit(path), path)
        for path in refreshed:
            self.assertFalse(self.is_hit(path), path)


class PodwikiChecksumTests(TestCase):
    def test_the_wiki_checksum_ignores_the_commit_it_was_read_at(self) -> None:
        from content.sync_parsers.podwiki import _derived_checksum

        provenance = {"revision": "a" * 40, "source_key": "page", "checksum": "x"}
        record: dict[str, Any] = {"title": "Page", "provenance": provenance}
        moved = {**record, "provenance": {**provenance, "revision": "b" * 40}}
        edited = {**record, "title": "Edited"}
        self.assertEqual(_derived_checksum("x", record), _derived_checksum("x", moved))
        self.assertNotEqual(_derived_checksum("x", record), _derived_checksum("x", edited))


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SharedValueFamilyTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _value(self, builder: Any, **kwargs: Any) -> Any:
        return shared_public_cache.shared_public_value("family-test", builder, **kwargs)

    def test_a_course_value_survives_an_event_bump_and_refreshes_on_a_course_bump(self) -> None:
        builds: mock.Mock = mock.Mock()
        builds.side_effect = lambda: builds.call_count
        families = shared_public_cache.COURSE_FAMILIES
        self.assertEqual(self._value(builds, families=families), 1)
        self.assertEqual(self._value(builds, families=families), 1)
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
        self.assertEqual(self._value(builds, families=families), 1)
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        self.assertEqual(self._value(builds, families=families), 2)
        invalidate_anonymous_page_cache()  # the global generation still applies
        self.assertEqual(self._value(builds, families=families), 3)

    def test_a_project_repo_import_leaves_course_values_and_refreshes_gallery_ones(self) -> None:
        """On 10 Dec 2026 a facets import bumped ``courses`` ~1,900 times an hour.

        The gallery family is opt-in (intake 5dc7f3e2): an unscoped value keys
        on the default families and survives too; a value that names the
        family refreshes.
        """

        from core.page_cache import ALL_FAMILIES, _family_key, _new_token

        for label in ("courses.projectrepoenrichment", "courses.projectrepofacet"):
            self.assertEqual(_write_family(apps.get_model(label)), PROJECT_GALLERY_FAMILY)
        # A token older than the family's minimum re-render age turns over at once.
        _backend().set(_family_key(PROJECT_GALLERY_FAMILY), _new_token(time.time() - 3600), 3600)
        course_builds: mock.Mock = mock.Mock()
        course_builds.side_effect = lambda: course_builds.call_count
        unscoped_builds: mock.Mock = mock.Mock()
        unscoped_builds.side_effect = lambda: unscoped_builds.call_count
        gallery_builds: mock.Mock = mock.Mock()
        gallery_builds.side_effect = lambda: gallery_builds.call_count
        families = shared_public_cache.COURSE_FAMILIES

        def gallery() -> Any:
            return shared_public_cache.shared_public_value(
                "family-test-gallery", gallery_builds, families=ALL_FAMILIES
            )

        self.assertEqual(self._value(course_builds, families=families), 1)
        self.assertEqual(self._value(unscoped_builds), 1)
        self.assertEqual(gallery(), 1)
        invalidate_anonymous_page_cache(family=PROJECT_GALLERY_FAMILY)
        self.assertEqual(self._value(course_builds, families=families), 1)
        self.assertEqual(self._value(unscoped_builds), 1)
        self.assertEqual(gallery(), 2)

    def test_an_unscoped_value_still_reads_every_family(self) -> None:
        builds: mock.Mock = mock.Mock()
        builds.side_effect = lambda: builds.call_count
        self.assertEqual(self._value(builds), 1)
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        self.assertEqual(self._value(builds), 2)

    def test_course_page_builders_key_on_the_course_families(self) -> None:
        from courses.services import course_rail
        from courses.views import shared_course

        for module in (course_rail, shared_course):
            functions = [
                value
                for value in vars(module).values()
                if inspect.isfunction(value) and value.__module__ == module.__name__
            ]
            self.assertTrue(functions)
            self.assertEqual(
                shared_public_cache.value_families(functions[0]),
                shared_public_cache.COURSE_FAMILIES,
            )
        self.assertIsNone(shared_public_cache.value_families(lambda: None))

    def test_member_home_survives_unrelated_bumps_and_refreshes_on_structure_writes(
        self,
    ) -> None:
        from courses.models import Cohort, Course, Homework
        from courses.services.member_home_cache import cached_member_home_context

        user = get_user_model().objects.create_user(
            username="family-member", email="family-member@example.invalid"
        )
        family = Course.objects.create(slug="family-member-home", title="Family")
        cohort = Cohort.objects.create(
            course=family, slug="family-member-home-2026", title="Cohort", identifier="2026"
        )
        homework = Homework.objects.create(
            course=cohort, slug="hw1", title="Homework 1", due_date=timezone.now()
        )
        builds: mock.Mock = mock.Mock()
        builds.side_effect = lambda: {"n": builds.call_count}
        self.assertEqual(cached_member_home_context(user, builds), {"n": 1})
        invalidate_anonymous_page_cache(family=EVENTS_FAMILY)
        invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
        self.assertEqual(cached_member_home_context(user, builds), {"n": 1})
        # The page cache's course generation no longer re-stamps member entries.
        invalidate_anonymous_page_cache(family=COURSES_FAMILY)
        self.assertEqual(cached_member_home_context(user, builds), {"n": 1})
        # Another member's submission is that member's own row: nobody else's
        # entry retires.
        from courses.models import Enrollment, Submission

        stranger = get_user_model().objects.create_user(
            username="family-stranger", email="family-stranger@example.invalid"
        )
        enrollment = Enrollment.objects.create(student=stranger, course=cohort)
        Submission.objects.create(homework=homework, student=stranger, enrollment=enrollment)
        self.assertEqual(cached_member_home_context(user, builds), {"n": 1})
        # A structure write (the homework the entry embeds) retires it.
        homework.title = "Homework 1, renamed"
        homework.save(update_fields=["title"])
        self.assertEqual(cached_member_home_context(user, builds), {"n": 2})


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True, SHARED_PUBLIC_FAMILY_AUDIT=True)
class ScopedValueAuditTests(_PageFixture):
    """Signed-in course pages build their shared values under the family audit."""

    def test_signed_in_course_pages_read_only_the_families_their_values_declare(self) -> None:
        member = get_user_model().objects.create_user(
            username="audit-member", email="audit-member@example.invalid"
        )
        self.client.force_login(member)
        pages = self.pages()
        for view in ("courses.views.shared_course.shared_lesson_view",):
            with self.subTest(view=view):
                _cold()
                self.assertEqual(self.client.get(pages[view]).status_code, 200)

    def test_the_member_home_entry_reads_only_its_families(self) -> None:
        from courses.services import member_home_cache

        family_by_table = _family_by_table()
        read: set[str] = set()
        original = member_home_cache.cached_member_home_context

        def audited(user: Any, build: Any) -> dict[str, Any]:
            def build_and_record() -> dict[str, Any]:
                with CaptureQueriesContext(connection) as captured:
                    context: dict[str, Any] = build()
                read.update(
                    family_by_table[table]
                    for table in _tables(captured.captured_queries)
                    if table in family_by_table
                )
                return context

            return original(user, build_and_record)

        member = get_user_model().objects.create_user(
            username="home-member", email="home-member@example.invalid"
        )
        self.client.force_login(member)
        with mock.patch.object(member_home_cache, "cached_member_home_context", audited):
            self.assertEqual(self.client.get("/").status_code, 200)
        self.assertLessEqual(read, set(member_home_cache._families()))
