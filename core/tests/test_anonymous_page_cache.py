"""Anonymous-only full-page cache (intake fast-pages, AC2).

Public pages must stay fast for logged-out readers without ever serving one
viewer's bytes to another: the first anonymous ``GET`` renders normally and
the second one is served from the shared page cache with two cache-table
reads (generation token + page entry) and no template render, while
logged-in requests bypass lookup and store alike and keep their ``private,
no-store`` directives.  Any database write bumps the shared generation once
it commits, so content published between two requests is visible on the
next one.
"""

from __future__ import annotations

import pathlib
from typing import Any

from django.contrib.auth import get_user_model
from django.db import connection
from django.http import HttpResponse
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from content import catalogue
from content.tests.test_public_page_query_budgets import _drop_process_caches, _key_pages
from core import migrations as core_migrations
from core.page_cache import (
    CACHEABLE_VIEWS,
    cache_generation,
    cached_response,
    reset_page_cache_state,
    store_response,
)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class AnonymousPageCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _miss_then_hit(self, path: str) -> tuple[Any, Any]:
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200, path)
        self.assertNotIn("X-Page-Cache", first.headers, path)
        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(path)
        self.assertEqual(second.status_code, 200, path)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT", path)
        # A hit reads the shared generation token and the page entry from the
        # cache table and nothing else: the cap proves no page-level query
        # (stamps, catalogue, events) runs on the served path.
        self.assertLessEqual(len(captured), 2, f"{path} hit spent {len(captured)} queries")
        return first, second

    def test_key_pages_serve_the_second_anonymous_hit_from_two_cache_reads(self) -> None:
        for _key, path in _key_pages():
            with self.subTest(page=path):
                first, second = self._miss_then_hit(path)
                self.assertEqual(second.content, first.content, path)
                self.assertEqual(
                    second.headers.get("Cache-Control"),
                    first.headers.get("Cache-Control"),
                    path,
                )
                self.assertIn("Cookie", second.headers.get("Vary", ""), path)

    def test_store_preserves_cache_vary_and_rejects_vetoed_headers(self) -> None:
        for headers in (
            {"Set-Cookie": "opaque=value; Secure"},
            {"Vary": "Accept-Language"},
            {"Vary": "*"},
            {"Cache-Control": "private"},
            {"Cache-Control": "no-store"},
            {"Cache-Control": "no-cache"},
        ):
            with self.subTest(headers=headers):
                store_response("eligible", HttpResponse("", headers=headers))
                self.assertIsNone(cached_response("eligible"))

        store_response("eligible", HttpResponse("", headers={"Vary": "Cookie, Authorization"}))
        response = cached_response("eligible")
        self.assertIsNotNone(response)
        assert response is not None
        self.assertEqual(response["Vary"], "Cookie, Authorization")

    def test_shared_backend_table_names_agree(self) -> None:
        """The settings alias, the module constant and the migration are one table."""

        from django.conf import settings

        from core.page_cache import PAGE_CACHE_TABLE

        caches_setting: dict[str, Any] = settings.CACHES
        self.assertEqual(caches_setting["anonymous_pages"]["LOCATION"], PAGE_CACHE_TABLE)
        migration_source = (
            pathlib.Path(core_migrations.__file__).parent / "0011_anonymous_page_cache_table.py"
        ).read_text()
        self.assertIn(f'TABLE_NAME = "{PAGE_CACHE_TABLE}"', migration_source)

    def test_every_key_page_view_is_cache_eligible(self) -> None:
        for _budget_key, path in _key_pages():
            with self.subTest(page=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                match = response.wsgi_request.resolver_match
                self.assertIsNotNone(match, path)
                assert match is not None
                func = match.func
                view_class = getattr(func, "view_class", None)
                if view_class is not None:
                    view_path = f"{view_class.__module__}.{view_class.__name__}"
                else:
                    view_path = f"{func.__module__}.{func.__name__}"
                self.assertIn(view_path, CACHEABLE_VIEWS, path)

    def test_logged_in_requests_neither_hit_nor_store(self) -> None:
        member = get_user_model().objects.create_user(
            username="page-cache-member@example.invalid",
            email="page-cache-member@example.invalid",
        )
        self.client.force_login(member)
        for path in ("/blog", "/"):
            with self.subTest(page=path):
                first = self.client.get(path)
                self.assertEqual(first.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", first.headers, path)
                second = self.client.get(path)
                self.assertEqual(second.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", second.headers, path)
                directives = {
                    directive.strip().casefold()
                    for directive in second.headers.get("Cache-Control", "").split(",")
                }
                self.assertTrue({"private", "no-store"}.issubset(directives), path)
        # A logged-in render must not prime the anonymous cache either.
        self.client.logout()
        response = self.client.get("/blog")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Page-Cache", response.headers)

    def test_unknown_cookie_bypasses_but_preference_and_analytics_cookies_hit(self) -> None:
        self._miss_then_hit("/blog")
        preference = self.client_class()
        preference.cookies.load({"browser_timezone": "Europe/Berlin"})
        hit = preference.get("/blog")
        self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
        analytics = self.client_class()
        analytics.cookies.load(
            {
                "_ga": "GA1.2.123456.789",
                "_ga_XYZ123": "GS1.1.1",
                "_gid": "GA1.2.987654.321",
                "_gcl_au": "1.1.111.222",
            }
        )
        analytics_hit = analytics.get("/blog")
        self.assertEqual(analytics_hit.headers.get("X-Page-Cache"), "HIT")
        csrf_only = self.client_class()
        csrf_only.cookies.load({"csrftoken": "opaque-csrf-token"})
        csrf_hit = csrf_only.get("/blog")
        self.assertEqual(csrf_hit.headers.get("X-Page-Cache"), "HIT")
        stranger = self.client_class()
        stranger.cookies.load({"someone_elses_state": "1"})
        miss = stranger.get("/blog")
        self.assertEqual(miss.status_code, 200)
        self.assertNotIn("X-Page-Cache", miss.headers)

    def test_search_query_is_never_cached(self) -> None:
        for _ in range(2):
            response = self.client.get("/wiki/search", {"q": "launch"})
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("X-Page-Cache", response.headers)

    def test_player_cue_and_marketing_queries_share_the_canonical_entry(
        self,
    ) -> None:
        """Every ``?t=`` cue and campaign tag is served the canonical page.

        The player reads ``?t=`` from the address (intake 2a3f03c4), so the
        server bytes are the same for every cue and a crawler walking each
        chapter link of an episode costs one render, not one per second.
        """

        podcasts = catalogue.podcasts()
        self.assertTrue(podcasts)
        episode_path = podcasts[0]["public_path"]
        transcript_path = next(
            (
                f"{episode['public_path']}/transcript"
                for episode in podcasts
                if episode.get("has_transcript") or "transcript" in episode
            ),
            None,
        )
        canonical_paths = [episode_path]
        if transcript_path is not None:
            probe = self.client.get(transcript_path)
            if probe.status_code == 200:
                canonical_paths.append(transcript_path)
                reset_page_cache_state()
        for path in canonical_paths:
            with self.subTest(path=path):
                first = self.client.get(f"{path}?t=95")
                self.assertEqual(first.status_code, 200, path)
                self.assertNotIn("X-Page-Cache", first.headers, path)
                for cued in (path, f"{path}?t=95", f"{path}?t=600", f"{path}?t=x"):
                    again = self.client.get(cued)
                    self.assertEqual(again.headers.get("X-Page-Cache"), "HIT", cued)
                    self.assertEqual(again.content, first.content, cued)
        # A campaign tag is never read by the episode view either, so it shares
        # the canonical entry too (intake 9da950e8, core.page_cache.QUERY_READ_KEYS).
        for path in (f"{episode_path}?utm_source=test", f"{episode_path}?t=95&utm_source=test"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertEqual(response.headers.get("X-Page-Cache"), "HIT", path)

    def test_uncacheable_statuses_are_never_stored(self) -> None:
        response = self.client.get("/no-such-page-here")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("X-Page-Cache", response.headers)
        again = self.client.get("/no-such-page-here")
        self.assertEqual(again.status_code, 404)
        self.assertNotIn("X-Page-Cache", again.headers)

    def test_out_of_range_pagination_is_never_stored(self) -> None:
        for path in ("/blog?page=99", "/events/past?page=99"):
            with self.subTest(page=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404, path)
                self.assertNotIn("X-Page-Cache", response.headers)
                again = self.client.get(path)
                self.assertEqual(again.status_code, 404, path)
                self.assertNotIn("X-Page-Cache", again.headers)

    def test_a_published_write_between_requests_is_visible_next(self) -> None:
        from community_base.content_sync.models import (
            ContentSource as EngineContentSource,
        )

        from content.models import SyncedDocument
        from core.public_page_refresh import refresh_stale_pending

        before = self.client.get("/blog")
        self.assertEqual(before.status_code, 200)
        self.assertNotContains(before, "Fast pages cache probe", status_code=200)
        generation = cache_generation()

        source = EngineContentSource.objects.get(slug=catalogue.EDITORIAL_SOURCE_SLUG)
        template = (
            SyncedDocument.objects.filter(source=source, content_kind="article", is_published=True)
            .values_list("record", flat=True)
            .first()
        )
        self.assertIsInstance(template, dict)
        assert isinstance(template, dict)
        probe_record = {
            **template,
            "slug": "zzz-fast-pages-cache-probe",
            "title": "Fast pages cache probe",
            "public_path": "/blog/zzz-fast-pages-cache-probe.html",
        }
        # The invalidation waits for the write to commit (transaction.on_commit),
        # so the test replays the commit through the capture helper.
        with self.captureOnCommitCallbacks(execute=True):
            SyncedDocument.objects.create(
                source=source,
                content_kind="article",
                stable_key="zzz-fast-pages-cache-probe",
                slug="zzz-fast-pages-cache-probe",
                title="Fast pages cache probe",
                summary="A probe, published.",
                public_path="/blog/zzz-fast-pages-cache-probe.html",
                source_path="probe/article.md",
                checksum="1" * 64,
                record=probe_record,
                is_published=True,
            )
        try:
            # The committed write orphaned the stored page: the next request
            # is served those bytes stale while one worker re-render is queued
            # (intake 60469e10), and the request after the worker's refresh is
            # a fresh hit with the probe.
            self.assertIsNotNone(cache_generation())
            self.assertNotEqual(cache_generation(), generation)
            stale = self.client.get("/blog")
            self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
            self.assertNotContains(stale, "Fast pages cache probe", status_code=200)
            self.assertEqual(refresh_stale_pending().refreshed, 1)
            after = self.client.get("/blog")
            self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")
            self.assertContains(after, "Fast pages cache probe", status_code=200)
            third = self.client.get("/blog")
            self.assertEqual(third.headers.get("X-Page-Cache"), "HIT")
            self.assertContains(third, "Fast pages cache probe", status_code=200)
        finally:
            SyncedDocument.objects.filter(stable_key="zzz-fast-pages-cache-probe").delete()

    def test_user_and_session_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            user = get_user_model().objects.create_user(
                username="no-churn@example.invalid",
                email="no-churn@example.invalid",
            )
            user.first_name = "Updated"
            user.save(update_fields=["first_name"])
        self.assertEqual(cache_generation(), generation_before)
        after = self.client.get("/sponsors")
        self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")

    def test_deploy_boot_bookkeeping_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        # A deploy that applies a migration or ships a mail template change
        # writes these rows at boot; before intake a76a3764 each one orphaned
        # every stored page right after the boot warm-up had filled them.
        from django.db import connection
        from django.db.migrations.recorder import MigrationRecorder

        from core.models import MailTemplatePublication

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            MigrationRecorder(connection).record_applied("core", "9999_page_cache_probe")
            MailTemplatePublication.objects.update_or_create(
                key="page-cache-probe", defaults={"version": 7}
            )
        self.assertEqual(cache_generation(), generation_before)
        after = self.client.get("/sponsors")
        self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")

    def test_stored_page_body_is_compressed_and_older_raw_entries_still_serve(self) -> None:
        from core import page_cache

        first, _ = self._miss_then_hit("/sponsors")
        backend = page_cache._backend()
        key = page_cache.lookup_key(first.wsgi_request)
        entry = backend.get(key)
        self.assertNotIn("body", entry)
        self.assertLess(len(entry["body_z"]), len(first.content))
        hit = self.client.get("/sponsors")
        self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(hit.content, first.content)
        # An entry a previous release stored uncompressed keeps serving.
        raw = dict(entry)
        raw["body"] = page_cache.zlib.decompress(raw.pop("body_z"))
        backend.set(key, raw, 600)
        older = self.client.get("/sponsors")
        self.assertEqual(older.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(older.content, first.content)

    def test_every_cache_exclusion_label_names_a_real_app_or_model(self) -> None:
        # A label that matches nothing is silently ignored and lets write
        # churn back in (7 Dec 2026: "community_base.jobintent" instead of
        # "cb_jobs.jobintent" orphaned every stored page every few seconds).
        from django.apps import apps

        from core.page_cache import (
            _COUNT_ONLY_CACHE_MODELS,
            _NON_PUBLIC_CACHE_APPS,
            _NON_PUBLIC_CACHE_MODELS,
        )

        app_labels = {config.label for config in apps.get_app_configs()}
        model_labels = {model._meta.label_lower for model in apps.get_models()}
        self.assertEqual(set(_NON_PUBLIC_CACHE_APPS) - app_labels, set())
        self.assertEqual(set(_NON_PUBLIC_CACHE_MODELS) - model_labels, set())
        self.assertEqual(set(_COUNT_ONLY_CACHE_MODELS) - model_labels, set())

    def test_every_installed_model_is_classified_for_the_page_cache(self) -> None:
        # An unclassified model invalidates every stored page on each write.
        # On 9 Dec 2026 the new per-address courses.emailverification did that
        # about every 3 minutes, so a new model must be put on one list.
        from django.apps import apps

        from core.page_cache import (
            _COUNT_ONLY_CACHE_MODELS,
            _NON_PUBLIC_CACHE_APPS,
            _NON_PUBLIC_CACHE_MODELS,
            _PUBLIC_CACHE_MODELS,
        )

        model_labels = {model._meta.label_lower for model in apps.get_models()}
        self.assertEqual(set(_PUBLIC_CACHE_MODELS) - model_labels, set())
        unclassified = []
        doubly_classified = []
        for model in apps.get_models():
            meta = model._meta
            hits = [
                meta.app_label in _NON_PUBLIC_CACHE_APPS
                or meta.label_lower in _NON_PUBLIC_CACHE_MODELS,
                meta.label_lower in _COUNT_ONLY_CACHE_MODELS,
                meta.label_lower in _PUBLIC_CACHE_MODELS,
            ]
            if not any(hits):
                unclassified.append(meta.label_lower)
            elif sum(hits) > 1:
                doubly_classified.append(meta.label_lower)
        self.assertEqual(
            sorted(unclassified),
            [],
            "list each model in _PUBLIC_CACHE_MODELS (changes public pages) or "
            "_NON_PUBLIC_CACHE_MODELS (per-user/operational) in core/page_cache.py",
        )
        self.assertEqual(sorted(doubly_classified), [])

    def test_email_verification_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model("courses", "EmailVerification"))
        self.assertEqual(cache_generation(), generation_before)
        self.assertEqual(self.client.get("/sponsors").headers.get("X-Page-Cache"), "HIT")

    def test_curriculum_import_bumps_the_generation_once_per_commit(self) -> None:
        # On 9 Dec 2026 each curriculum import saved ~500 shared lessons and
        # assets in one transaction and logged ~500 invalidations at commit.
        from unittest import mock

        from django.apps import apps

        from core.page_cache import _handle_model_write

        lesson = apps.get_model("courses", "SharedLesson")
        asset = apps.get_model("courses", "SharedCurriculumAsset")
        run = apps.get_model("courses", "CourseCurriculumImportRun")
        with mock.patch("core.page_cache.invalidate_anonymous_page_cache") as invalidate:
            with self.captureOnCommitCallbacks(execute=True):
                _handle_model_write(sender=run)
                for _ in range(200):
                    _handle_model_write(sender=lesson)
                    _handle_model_write(sender=asset)
                _handle_model_write(sender=run)
            self.assertEqual(invalidate.call_count, 1)
            invalidate.assert_called_once_with(reason="courses.sharedlesson", family="courses")
            # The run row alone is bookkeeping and never invalidates.
            with self.captureOnCommitCallbacks(execute=True):
                _handle_model_write(sender=run)
            self.assertEqual(invalidate.call_count, 1)
            # The next commit with a content write bumps again.
            with self.captureOnCommitCallbacks(execute=True):
                _handle_model_write(sender=asset)
            self.assertEqual(invalidate.call_count, 2)

    def test_background_job_writes_do_not_invalidate_anonymous_page_cache(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            for label in ("cb_jobs.jobintent", "cb_mail.emaildelivery"):
                _handle_model_write(sender=apps.get_model(label))
        self.assertEqual(cache_generation(), generation_before)
        self.assertEqual(self.client.get("/sponsors").headers.get("X-Page-Cache"), "HIT")

    def test_count_only_writes_refresh_pages_after_the_freshness_floor(self) -> None:
        from unittest import mock

        from django.apps import apps

        from core import page_cache
        from core.public_page_refresh import refresh_stale_pending

        self._miss_then_hit("/events")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            page_cache._handle_model_write(sender=apps.get_model("events.eventregistration"))
        # A count write never bumps the generation, so a burst of registrations
        # cannot orphan every stored page at once ...
        self.assertEqual(cache_generation(), generation_before)
        # ... a page younger than the floor keeps serving ...
        self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")
        # ... and once it is older than the floor, the next read is served
        # stale while the worker re-renders it (intake 60469e10).
        later = page_cache.time.time() + page_cache.COUNT_FRESHNESS_SECONDS + 1
        with mock.patch.object(page_cache.time, "time", return_value=later):
            stale = self.client.get("/events")
            self.assertEqual(stale.headers.get("X-Page-Cache"), "STALE")
            self.assertEqual(refresh_stale_pending().refreshed, 1)
            self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")

    def test_count_free_views_ignore_count_only_writes(self) -> None:
        from unittest import mock

        from django.apps import apps

        from core import page_cache

        for path in ("/sponsors", "/events/past", "/blog"):
            with self.subTest(page=path):
                self._miss_then_hit(path)
                with self.captureOnCommitCallbacks(execute=True):
                    page_cache._handle_model_write(
                        sender=apps.get_model("events.eventregistration")
                    )
                later = page_cache.time.time() + page_cache.COUNT_FRESHNESS_SECONDS + 1
                with mock.patch.object(page_cache.time, "time", return_value=later):
                    self.assertEqual(self.client.get(path).headers.get("X-Page-Cache"), "HIT")

    def test_person_page_without_an_upcoming_event_ignores_count_only_writes(self) -> None:
        # Intake a76a3764: every registration re-rendered every person page
        # older than five minutes, so warmed person pages rarely hit.
        from unittest import mock

        from django.apps import apps

        from content.person_content import person_view
        from core import page_cache

        def has_upcoming(record: dict[str, Any]) -> bool:
            profile = person_view(record)
            return any(item.state_label for group in profile.groups for item in group.items)

        people = catalogue.people()
        past_only = next(record for record in people if not has_upcoming(record))
        upcoming = next((record for record in people if has_upcoming(record)), None)
        expected = {str(past_only["public_path"]): True}
        if upcoming is not None:
            expected[str(upcoming["public_path"])] = False
        for path, count_free in expected.items():
            with self.subTest(page=path):
                self._miss_then_hit(path)
                with self.captureOnCommitCallbacks(execute=True):
                    page_cache._handle_model_write(
                        sender=apps.get_model("events.eventregistration")
                    )
                later = page_cache.time.time() + page_cache.COUNT_FRESHNESS_SECONDS + 1
                with mock.patch.object(page_cache.time, "time", return_value=later):
                    hit = self.client.get(path).headers.get("X-Page-Cache") == "HIT"
                self.assertEqual(hit, count_free)

    def test_count_mark_deferred_skips_only_count_marks_and_always_resets(self) -> None:
        """Guards the finish click handing its count mark to the job (intake 59a84e14)."""

        from unittest import mock

        from django.apps import apps

        from core import page_cache

        registration = apps.get_model("courses.courseregistration")
        with mock.patch.object(page_cache, "mark_public_counts_changed") as mark:
            with self.captureOnCommitCallbacks(execute=True):
                with page_cache.count_mark_deferred():
                    page_cache._handle_model_write(sender=registration)
            mark.assert_not_called()
            generation_before = cache_generation()
            with self.captureOnCommitCallbacks(execute=True):
                with page_cache.count_mark_deferred():
                    # Content writes inside the block still invalidate.
                    page_cache._handle_model_write(sender=apps.get_model("content.synceddocument"))
            self.assertNotEqual(cache_generation(), generation_before)
            # An exception inside the block must not leave later writers deferred.
            with self.assertRaises(RuntimeError):
                with page_cache.count_mark_deferred():
                    raise RuntimeError("boom")
            with self.captureOnCommitCallbacks(execute=True):
                page_cache._handle_model_write(sender=registration)
            mark.assert_called_once()

    def test_learner_answers_and_operational_records_do_not_invalidate(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        generation_before = cache_generation()
        with self.captureOnCommitCallbacks(execute=True):
            for label in (
                "courses.answer",
                "core.idempotencyrecord",
                "courses.peerreview",
                "cb_coursework.submission",
                "cb_coursework.projectsubmission",
                "cb_curriculum.enrollment",
                "cb_curriculum.courseenrollment",
                "courses.learnerprofile",
                "cb_content_sync.contentsource",
                "cb_content_sync.synclog",
                "cb_coursework.homeworkstatistics",
                "cb_coursework.projectstatistics",
                "content.podcastepisodepicture",
                "courses.homeworkstatistics",
                "courses.invitecode",
                "courses.projectstatistics",
                "courses.automatedcertificateissue",
                "events.eventfeedback",
                "event_livestream.eventlivestream",
            ):
                _handle_model_write(sender=apps.get_model(label))
        self.assertEqual(cache_generation(), generation_before)
        self.assertEqual(self.client.get("/sponsors").headers.get("X-Page-Cache"), "HIT")

    def test_invalidation_logs_triggering_model_label(self) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        self._miss_then_hit("/sponsors")
        with (
            self.assertLogs("core.page_cache", level="INFO") as logs,
            self.captureOnCommitCallbacks(execute=True),
        ):
            _handle_model_write(sender=apps.get_model("content.synceddocument"))
        self.assertTrue(
            any(
                "anonymous_page_cache_invalidated model=content.synceddocument" in entry
                for entry in logs.output
            ),
            logs.output,
        )

    def test_count_free_views_are_cacheable_views(self) -> None:
        from core.page_cache import CACHEABLE_VIEWS, COUNT_FREE_VIEWS

        self.assertEqual(set(COUNT_FREE_VIEWS) - set(CACHEABLE_VIEWS), set())

    def test_a_release_keeps_every_page_unless_its_render_inputs_change(self) -> None:
        # Intake 949f18e6: pages with live registration state (here /events)
        # are keyed by the render fingerprint too, not the release; a release
        # that changes templates or the static manifest (the fingerprint)
        # misses, so an older page never names an asset that no longer exists.
        from unittest import mock

        from core import render_fingerprint
        from core.page_cache import RELEASE_STABLE_VIEWS

        self.assertNotIn("content.public_views.events", RELEASE_STABLE_VIEWS)
        with mock.patch.object(render_fingerprint, "render_fingerprint", return_value="f1"):
            with override_settings(SOURCE_SHA="a" * 40):
                self._miss_then_hit("/events")
            with override_settings(SOURCE_SHA="b" * 40):
                kept = self.client.get("/events")
            self.assertEqual(kept.headers.get("X-Page-Cache"), "HIT")
        with mock.patch.object(render_fingerprint, "render_fingerprint", return_value="f2"):
            with override_settings(SOURCE_SHA="b" * 40):
                fresh = self.client.get("/events")
        self.assertEqual(fresh.status_code, 200)
        self.assertNotIn("X-Page-Cache", fresh.headers)

    def test_a_key_version_bump_misses(self) -> None:
        from unittest import mock

        self._miss_then_hit("/events")
        with mock.patch("core.page_cache.PAGE_CACHE_KEY_VERSION", 99):
            fresh = self.client.get("/events")
        self.assertNotIn("X-Page-Cache", fresh.headers)

    def test_an_entry_that_does_not_unpickle_is_a_miss_not_a_5xx(self) -> None:
        import base64

        from django.db import connection

        from core.page_cache import PAGE_CACHE_TABLE

        self._miss_then_hit("/events")
        with connection.cursor() as cursor:
            cursor.execute(
                f"UPDATE {PAGE_CACHE_TABLE} SET value = %s "
                "WHERE cache_key LIKE %s AND cache_key NOT LIKE %s",
                [
                    base64.b64encode(b"\x80\x05garbage").decode(),
                    "%anon-page:v%/events:%",
                    "%zzz-%",
                ],
            )
            self.assertGreater(cursor.rowcount, 0)
        with self.assertLogs("core.page_cache", level="WARNING"):
            fresh = self.client.get("/events")
        self.assertEqual(fresh.status_code, 200)
        self.assertNotIn("X-Page-Cache", fresh.headers)
        self.assertEqual(self.client.get("/events").headers.get("X-Page-Cache"), "HIT")

    def test_content_only_pages_survive_a_release_with_the_same_render_inputs(self) -> None:
        # Intake a76a3764: a release that changes no template, tag, setting or
        # hashed asset keeps serving content-only pages; a render change does not.
        from unittest import mock

        from core import render_fingerprint
        from core.page_cache import RELEASE_STABLE_VIEWS

        for view in (
            "content.public_views.book_detail",
            "content.public_views.person_detail",
            "content.public_views.wiki_detail",
            "core.views.sponsors",
        ):
            self.assertIn(view, RELEASE_STABLE_VIEWS)
        with mock.patch.object(render_fingerprint, "render_fingerprint", return_value="f1"):
            with override_settings(SOURCE_SHA="a" * 40):
                self._miss_then_hit("/sponsors")
            with override_settings(SOURCE_SHA="b" * 40):
                kept = self.client.get("/sponsors")
            self.assertEqual(kept.headers.get("X-Page-Cache"), "HIT")
        with mock.patch.object(render_fingerprint, "render_fingerprint", return_value="f2"):
            with override_settings(SOURCE_SHA="b" * 40):
                changed = self.client.get("/sponsors")
            self.assertNotIn("X-Page-Cache", changed.headers)

    def test_control_keys_sort_after_page_keys_for_database_cache_cull(self) -> None:
        from django.test import RequestFactory

        from core.page_cache import _COUNTS_CHANGED_KEY, _GENERATION_KEY, lookup_key

        request = RequestFactory().get("/")
        page_key = lookup_key(request)
        self.assertIsNotNone(page_key)
        assert page_key is not None
        self.assertLess(page_key, _GENERATION_KEY)
        self.assertLess(page_key, _COUNTS_CHANGED_KEY)

    def test_course_cohort_view_is_cacheable_and_count_sensitive(self) -> None:
        from django.test import RequestFactory

        from core.page_cache import CACHEABLE_VIEWS, COUNT_FREE_VIEWS, lookup_key

        self.assertIn("courses.views.course.course_view", CACHEABLE_VIEWS)
        self.assertNotIn("courses.views.course.course_view", COUNT_FREE_VIEWS)
        request = RequestFactory().get("/courses/de-zoomcamp/2027")
        key = lookup_key(request)
        self.assertIsNotNone(key)
        assert key is not None
        self.assertIn("courses.views.course.course_view", key)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class SessionCookieVisitorTests(TestCase):
    """A signed-out visitor carrying a session cookie (intake 81894e85).

    The event page is served from the anonymous entry only when the session
    holds nothing the page reads; a visitor whose session names this event's
    pending registration, or any key the page was not reviewed against, still
    gets a render of their own, and that render never enters the shared entry.
    """

    def setUp(self) -> None:
        import uuid
        from datetime import timedelta

        from community_base.events.models import Event, EventRegistration
        from django.utils import timezone

        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        start = timezone.now() + timedelta(days=5)
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9481,
            slug="session-visitor-event",
            title="Session Visitor Event",
            status="upcoming",
            start_datetime=start,
        )
        self.other = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9482,
            slug="session-visitor-other",
            title="Session Visitor Other",
            status="upcoming",
            start_datetime=start,
        )
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"
        self.registration = EventRegistration.objects.create(
            event=self.event,
            original_email="pending-visitor@example.invalid",
            normalized_email="pending-visitor@example.invalid",
            status=EventRegistration.Status.PENDING_VERIFICATION,
        )
        self.other_registration = EventRegistration.objects.create(
            event=self.other,
            original_email="other-visitor@example.invalid",
            normalized_email="other-visitor@example.invalid",
            status=EventRegistration.Status.PENDING_VERIFICATION,
        )

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _visitor(self, **values: Any) -> Any:
        from django.conf import settings
        from django.test import Client

        client = Client()
        session = client.session
        for key, value in values.items():
            session[key] = value
        session.save()
        assert session.session_key is not None
        client.cookies[settings.SESSION_COOKIE_NAME] = session.session_key
        return client

    def _remembered(self, registration: Any) -> dict[str, Any]:
        return {
            "event_email_registrations": {
                str(registration.event_id): {
                    "registration": str(registration.pk),
                    "email": registration.original_email,
                }
            }
        }

    def _anonymous_page(self) -> bytes:
        first = self.client.get(self.path)
        self.assertEqual(first.status_code, 200)
        second = self.client.get(self.path)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        return bytes(second.content)

    def test_session_holding_only_unread_keys_is_served_the_anonymous_page(self) -> None:
        anonymous = self._anonymous_page()
        visitor = self._visitor(
            **{"course-context:ml-zoomcamp": "2026", "socialaccount_states": {"x": "y"}},
            **self._remembered(self.other_registration),
        )
        with CaptureQueriesContext(connection) as captured:
            response = visitor.get(self.path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(response.content, anonymous)
        # Served to a credentialed request, so never shareable downstream.
        self.assertIn("private", response.headers.get("Cache-Control", ""))
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        # Session row, the event row for the other-event check, cache reads.
        self.assertLessEqual(len(captured), 4, [q["sql"][:80] for q in captured])

    def _card(self, client: Any, **query: str) -> Any:
        return client.get(f"/events/{self.event.public_id}/registration-card", query)

    def test_pending_registration_for_this_event_gets_the_shared_page_and_its_own_card(
        self,
    ) -> None:
        """Intake 7e1c92f6: the page is shared, the card is the browser's own."""

        anonymous = self._anonymous_page()
        self.assertNotIn(b"pending-visitor@example.invalid", anonymous)
        self.assertIn(b"data-registration-card-url=", anonymous)
        visitor = self._visitor(**self._remembered(self.registration))
        with CaptureQueriesContext(connection) as captured:
            response = visitor.get(self.path)
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(response.content, anonymous)
        self.assertIn("no-store", response.headers.get("Cache-Control", ""))
        # Session row, the shared entry; no registration or event read.
        self.assertLessEqual(len(captured), 4, [q["sql"][:80] for q in captured])
        card = self._card(visitor)
        self.assertEqual(card.status_code, 200)
        self.assertContains(card, "pending-visitor@example.invalid")
        self.assertContains(card, "One last step")
        self.assertEqual(card.headers["Cache-Control"], "private, no-store, max-age=0")
        resent = self._card(visitor, registered="resent")
        self.assertContains(resent, "We sent it again.")

    def test_pending_visitor_miss_stores_only_the_anonymous_page(self) -> None:
        visitor = self._visitor(**self._remembered(self.registration))
        own = visitor.get(self.path)
        self.assertEqual(own.status_code, 200)
        self.assertNotContains(own, "pending-visitor@example.invalid")
        stranger = self.client.get(self.path)
        self.assertEqual(stranger.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(stranger.content, own.content)
        self.assertNotContains(stranger, "pending-visitor@example.invalid")
        self.assertNotContains(self._card(self.client), "pending-visitor@example.invalid")
        neutral = self._visitor(**{"course-context:de-zoomcamp": "2027"})
        self.assertNotContains(self._card(neutral), "pending-visitor@example.invalid")

    def test_card_states_for_registered_unregistered_and_anonymous_visitors(self) -> None:
        from community_base.events.models import EventRegistration
        from django.utils import timezone

        anonymous = self._card(self.client)
        self.assertEqual(anonymous.status_code, 200)
        self.assertContains(anonymous, "Register for this event")
        self.assertContains(anonymous, "Log in to register")
        self.assertNotContains(anonymous, "You&#x27;re registered")
        self.assertNotContains(anonymous, "@example.invalid")

        # Registered by email, link followed: confirmed, with the one-click
        # account offer this browser earned by following it.
        self.registration.status = EventRegistration.Status.CONFIRMED
        self.registration.save(update_fields=["status"])
        confirmed = self._visitor(
            **self._remembered(self.registration),
            event_quick_account={
                "email": self.registration.normalized_email,
                "event": str(self.event.pk),
                "registration": str(self.registration.pk),
                "at": timezone.now().isoformat(),
            },
        )
        card = self._card(confirmed)
        self.assertContains(card, "registered for this event.")
        self.assertContains(card, "Create my free account")
        self.assertContains(card, "pending-visitor@example.invalid")
        self.assertNotContains(card, "One last step")

        member = get_user_model().objects.create_user(
            username="card-member", email="card-member@example.invalid", first_name="Card"
        )
        member_client = self.client_class()
        member_client.force_login(member)
        unregistered = self._card(member_client)
        # t4430u: a signed-in visitor registers in one click with an inline
        # submit, no confirm modal and no greeting; only the event's own
        # answers stay, so the card names no address.
        self.assertContains(unregistered, "event-register-one-click")
        self.assertContains(unregistered, 'id="event-register-one-click-form"')
        self.assertNotContains(unregistered, "<dialog")
        self.assertNotContains(unregistered, "Welcome, Card!")
        EventRegistration.objects.create(
            event=self.event,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        registered = self._card(member_client)
        self.assertContains(registered, "registered for this event.")
        self.assertNotContains(registered, "event-register-one-click")
        # The member's own page still renders the card inline.
        page = member_client.get(self.path)
        self.assertNotIn("X-Page-Cache", page.headers)
        self.assertContains(page, "registered for this event.")
        self.assertNotContains(page, "data-registration-card-url")

    def test_card_for_a_past_event_is_empty_and_never_cached(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        self.event.start_datetime = timezone.now() - timedelta(days=3)
        self.event.status = "completed"
        self.event.save(update_fields=["start_datetime", "status"])
        _drop_process_caches()
        response = self._card(self.client)
        self.assertIn(response.status_code, {200, 204})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(
            self.client.post(f"/events/{self.event.public_id}/registration-card").status_code, 405
        )

    def test_registration_marker_cookie_alone_shares_the_anonymous_page(self) -> None:
        anonymous = self._anonymous_page()
        marked = self.client_class()
        marked.cookies["dtc_event_reg"] = "1"
        response = marked.get(self.path)
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(response.content, anonymous)
        # A browser whose session no longer remembers a registration stops asking.
        card = self._card(marked)
        self.assertEqual(card.cookies["dtc_event_reg"].value, "")

    def test_unreviewed_session_keys_keep_the_full_render(self) -> None:
        self._anonymous_page()
        for values in (
            {"_messages": "[]"},
            {"loginas_original_user": "1"},
            {"course-context:ml-zoomcamp": "2026", "someone_new": "1"},
        ):
            with self.subTest(keys=sorted(values)):
                response = self._visitor(**values).get(self.path)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("X-Page-Cache", response.headers)

    def test_queued_flash_message_keeps_a_private_render_out_of_the_shared_entry(self) -> None:
        from django.contrib.messages import constants
        from django.contrib.messages.storage.base import Message
        from django.contrib.messages.storage.session import SessionStorage
        from django.test import RequestFactory

        anonymous = self._anonymous_page()
        holder = RequestFactory().get(self.path)
        holder.session = self.client.session
        encoded = SessionStorage(holder).serialize_messages(
            [Message(constants.SUCCESS, "flash-for-this-visitor-only")]
        )
        visitor = self._visitor(**{"course-context:ml-zoomcamp": "2026", "_messages": encoded})
        own = visitor.get(self.path)
        self.assertEqual(own.status_code, 200)
        self.assertNotIn("X-Page-Cache", own.headers)
        self.assertIn("no-store", own.headers.get("Cache-Control", ""))
        stranger = self.client.get(self.path)
        self.assertEqual(stranger.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(stranger.content, anonymous)
        self.assertNotContains(stranger, "flash-for-this-visitor-only")

    def test_session_plus_unknown_cookie_or_signed_in_user_never_hits(self) -> None:
        self._anonymous_page()
        visitor = self._visitor(**{"course-context:ml-zoomcamp": "2026"})
        visitor.cookies["someone_elses_state"] = "1"
        self.assertNotIn("X-Page-Cache", visitor.get(self.path).headers)
        member = get_user_model().objects.create_user(
            username="session-visitor-member", email="session-visitor-member@example.invalid"
        )
        self.client.force_login(member)
        response = self.client.get(self.path)
        self.assertNotIn("X-Page-Cache", response.headers)
        self.assertContains(response, "session-visitor-member@example.invalid")

    def test_neutral_session_visitor_miss_stores_the_anonymous_bytes(self) -> None:
        visitor = self._visitor(**{"course-context:ml-zoomcamp": "2026"})
        first = visitor.get(self.path)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("X-Page-Cache", first.headers)
        anonymous = self.client.get(self.path)
        self.assertEqual(anonymous.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(anonymous.content, first.content)

    def test_empty_session_shares_any_cacheable_page_and_drops_the_stale_cookie(self) -> None:
        from django.conf import settings
        from django.test import Client

        self._miss_then_hit_anonymous("/blog")
        stale = Client()
        stale.cookies[settings.SESSION_COOKIE_NAME] = "expiredsessionkey0000000000000000"
        response = stale.get("/blog")
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(response.cookies[settings.SESSION_COOKIE_NAME].value, "")

    def test_views_without_a_review_keep_non_empty_sessions_on_a_render(self) -> None:
        self._miss_then_hit_anonymous("/blog")
        visitor = self._visitor(**{"course-context:ml-zoomcamp": "2026"})
        self.assertNotIn("X-Page-Cache", visitor.get("/blog").headers)

    def _miss_then_hit_anonymous(self, path: str) -> None:
        self.client.get(path)
        self.assertEqual(self.client.get(path).headers.get("X-Page-Cache"), "HIT", path)


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ContentFamilyInvalidationTests(TestCase):
    """Event and course writes orphan only the pages that read them (intake ba090043).

    On 9 Dec 2026 every non-private write replaced one global generation, so
    an event edit or an address confirmation re-rendered every podcast
    transcript and event page.  A write now bumps only its family's token
    when it has one, and a page checks the global token plus the tokens of
    the families it reads.
    """

    def setUp(self) -> None:
        super().setUp()
        _drop_process_caches()
        reset_page_cache_state()
        from events.queries import published_event_records

        transcripts = [
            record
            for record in catalogue.podcasts()
            if record.get("has_transcript") or record.get("transcript")
        ]
        self.assertTrue(transcripts, "fixture catalogue needs a podcast with a transcript")
        self.transcript_path = f"{transcripts[0]['public_path']}/transcript"
        events = published_event_records()
        self.assertTrue(events, "fixture needs a published event")
        self.event_path = str(events[0]["public_path"])

    def tearDown(self) -> None:
        reset_page_cache_state()
        super().tearDown()

    def _store(self, *paths: str) -> None:
        for path in paths:
            self.client.get(path)
            hit = self.client.get(path)
            self.assertEqual(hit.headers.get("X-Page-Cache"), "HIT", path)

    def _commit_write(self, label: str) -> None:
        from django.apps import apps

        from core.page_cache import _handle_model_write

        with self.captureOnCommitCallbacks(execute=True):
            _handle_model_write(sender=apps.get_model(label))

    def _is_hit(self, path: str) -> bool:
        return self.client.get(path).headers.get("X-Page-Cache") == "HIT"

    def test_event_write_invalidates_event_pages_but_not_transcripts(self) -> None:
        self._store(self.transcript_path, self.event_path, "/events")
        self._commit_write("events.event")
        self.assertTrue(self._is_hit(self.transcript_path))
        self.assertFalse(self._is_hit(self.event_path))
        self.assertFalse(self._is_hit("/events"))

    def test_course_material_write_leaves_transcript_and_event_pages(self) -> None:
        self._store(self.transcript_path, self.event_path, "/courses")
        for label in ("courses.homework", "courses.sharedlesson", "cb_curriculum.unit"):
            self._commit_write(label)
        self.assertTrue(self._is_hit(self.transcript_path))
        self.assertTrue(self._is_hit(self.event_path))
        # The course list reads every family, so it still re-renders.
        self.assertFalse(self._is_hit("/courses"))

    def test_books_people_and_wiki_pages_survive_writes_of_families_they_do_not_read(
        self,
    ) -> None:
        # Intake a76a3764: unlisted, they were orphaned by every course
        # project or curriculum write and an anonymous visit rarely hit.
        key_pages = dict(_key_pages())
        book, person, wiki = key_pages["book"], key_pages["person"], key_pages["wiki_page"]
        self._store(book, person, wiki, "/wiki")
        for label in ("courses.project", "courses.sharedcurriculum"):
            self._commit_write(label)
        for path in (book, person, wiki, "/wiki"):
            self.assertTrue(self._is_hit(path), path)
        # Person and wiki pages credit event speakers, so an event edit re-renders them.
        self._commit_write("events.event")
        self.assertTrue(self._is_hit(book))
        self.assertTrue(self._is_hit("/wiki"))
        self.assertFalse(self._is_hit(person))
        self.assertFalse(self._is_hit(wiki))

    def test_cohort_write_invalidates_event_pages_that_show_cohort_chips(self) -> None:
        self._store(self.transcript_path, self.event_path)
        self._commit_write("courses.cohort")
        self.assertTrue(self._is_hit(self.transcript_path))
        self.assertFalse(self._is_hit(self.event_path))

    def test_global_write_still_invalidates_every_page(self) -> None:
        from core.public_page_refresh import refresh_stale_pending

        self._store(self.transcript_path, self.event_path)
        self._commit_write("core.operationalsetting")
        self.assertFalse(self._is_hit(self.transcript_path))
        self.assertFalse(self._is_hit(self.event_path))
        # The worker's re-render restores fresh hits (intake 60469e10).
        refresh_stale_pending()
        self._store(self.transcript_path, self.event_path)

    def test_a_content_write_invalidates_content_reading_pages(self) -> None:
        # Intake 51f0348a: a synced-document write used to bump the global
        # generation and orphan every stored page, like the operational
        # setting above still does.  The transcript and the event page read
        # synced rows (the episode, its speakers), so they re-render; pages
        # that read no synced content keep serving (pinned by
        # ContentScopedPageTests in test_page_cache_families).
        self._store(self.transcript_path, self.event_path)
        self._commit_write("content.synceddocument")
        self.assertFalse(self._is_hit(self.transcript_path))
        self.assertFalse(self._is_hit(self.event_path))

    def test_email_verification_writes_invalidate_nothing(self) -> None:
        self._store(self.transcript_path, self.event_path, "/courses")
        generation = cache_generation()
        self._commit_write("courses.emailverification")
        self.assertEqual(cache_generation(), generation)
        self.assertTrue(self._is_hit(self.transcript_path))
        self.assertTrue(self._is_hit(self.event_path))
        self.assertTrue(self._is_hit("/courses"))

    def test_contenttype_writes_invalidate_nothing(self) -> None:
        # Intake 51f0348a: post_migrate writes one contenttypes row per new
        # model on a boot after a release that adds one, which orphaned every
        # stored page on that deploy although no public page renders them.
        self._store(self.transcript_path, self.event_path, "/courses")
        generation = cache_generation()
        self._commit_write("contenttypes.contenttype")
        self.assertEqual(cache_generation(), generation)
        self.assertTrue(self._is_hit(self.transcript_path))
        self.assertTrue(self._is_hit(self.event_path))
        self.assertTrue(self._is_hit("/courses"))

    def test_combined_generation_moves_on_a_family_write(self) -> None:
        # core.shared_public_cache keys signed-in public values on it and is
        # not scoped, so a family bump must still orphan those values.
        generation = cache_generation()
        self._commit_write("courses.homework")
        self.assertNotEqual(cache_generation(), generation)

    def test_family_labels_name_real_apps_and_models(self) -> None:
        from django.apps import apps

        from core.page_cache import (
            _FAMILY_BY_APP,
            _FAMILY_BY_MODEL,
            ALL_FAMILIES,
            CACHEABLE_VIEWS,
            VIEW_FAMILIES,
        )

        app_labels = {config.label for config in apps.get_app_configs()}
        model_labels = {model._meta.label_lower for model in apps.get_models()}
        self.assertEqual(set(_FAMILY_BY_APP) - app_labels, set())
        self.assertEqual(set(_FAMILY_BY_MODEL) - model_labels, set())
        self.assertEqual(set(VIEW_FAMILIES) - set(CACHEABLE_VIEWS), set())
        for family in (*_FAMILY_BY_APP.values(), *_FAMILY_BY_MODEL.values()):
            self.assertIn(family, ALL_FAMILIES)
        for families in VIEW_FAMILIES.values():
            self.assertEqual(set(families) - set(ALL_FAMILIES), set())

    def test_scoped_views_read_no_table_of_a_family_they_do_not_declare(self) -> None:
        """A cold render's SQL proves the view's declared families are complete.

        Every table a scoped view reads must belong to a model that is
        private, global, or of a family the view lists in ``VIEW_FAMILIES``;
        otherwise a write to that table would leave the page stale.
        """

        import re

        from django.apps import apps
        from django.core.cache import caches

        from core.page_cache import _write_family, _write_kind, view_families
        from test_support.cache_clearing import clear_all_read_caches

        family_by_table: dict[str, str] = {}
        for model in apps.get_models(include_auto_created=True):
            family = _write_family(model)
            if family is not None and _write_kind(model) != "private":
                family_by_table[model._meta.db_table] = family
        key_pages = dict(_key_pages())
        pages = {
            "content.public_views.podcast_transcript": self.transcript_path,
            "content.public_views.event_detail": self.event_path,
            "content.public_views.events": "/events",
            "content.public_views.events_past": "/events/past",
            "content.public_views.book_detail": key_pages["book"],
            "content.public_views.person_detail": key_pages["person"],
            "content.public_views.wiki_detail": key_pages["wiki_page"],
            "content.public_views.wiki_hub": "/wiki",
        }
        for view_path, path in pages.items():
            with self.subTest(view=view_path):
                _drop_process_caches()
                clear_all_read_caches()
                caches["default"].clear()
                reset_page_cache_state()
                with CaptureQueriesContext(connection) as captured:
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 200, path)
                tables: set[str] = set()
                for query in captured.captured_queries:
                    tables.update(re.findall(r'(?:FROM|JOIN)\s+"([a-z0-9_]+)"', query["sql"]))
                read_families = {family_by_table[t] for t in tables if t in family_by_table}
                self.assertLessEqual(read_families, set(view_families(view_path)), tables)
