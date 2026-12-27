from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import deque
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol
from unittest.mock import patch
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import Browser, BrowserContext, Route
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from pytest_django import live_server_helper

from test_support.email_backend import SYNTHETIC_EMAIL_BACKEND
from test_support.messaging import (
    CaptureSafetyError,
    artifact_canaries,
    owned_publication_roots,
    redact_trace_emails,
    scan_artifacts,
)
from test_support.network import NetworkGuard
from test_support.provenance import validate_public_fixture
from test_support.runtime import (
    DEFAULT_FROZEN_AT,
    current_worker_id,
    get_test_runtime,
)
from test_support.safety import (
    LOCAL_MARKERS,
    SAFETY_MARKERS,
    SafetyAuthorization,
    authorize_from_environment,
)

PUBLIC_FIXTURE_ROOT = Path(__file__).resolve().parent / "test_support" / "fixtures" / "public"
OFFLINE_ROUTE_FIXTURES: dict[str, tuple[str, str, str]] = {}
EXPECTED_LOCAL_RESPONSES: dict[str, tuple[tuple[re.Pattern[str], int], ...]] = {
    "test_homework_submit_after_cookie_expiry_restores_the_posted_form": (
        (re.compile(r"^/courses/browser-homework-course/01-homework/homework/review$"), 401),
    ),
    "test_homework_autosave_401_blocks_saving_and_restores_the_answer_after_login": (
        (re.compile(r"^/api/homework-drafts/\d+/questions/q-\d+$"), 401),
    ),
    "test_stale_live_homework_shows_refusal_for_autosave_and_submit": (
        (re.compile(r"^/api/homework-drafts/\d+/questions/q-\d+$"), 403),
    ),
    # The course download's Weekly form answers a bad address with its retry page.
    "test_download_chapter_signup_and_states": (
        (re.compile(r"^/resources/ml-zoomcamp-roadmap-tracker/subscribe$"), 400),
    ),
    # The Resources form answers a missing newsletter box with its own page, 400.
    "test_catalogue_detail_and_download": (
        (re.compile(r"^/resources/data-engineering-roadmap-tracker$"), 400),
    ),
    "test_unknown_same_origin_image_reaches_the_media_view": (
        (re.compile(r"^/images/not-a-recorded-media-object\.png$"), 404),
    ),
    "test_event_page_studio_launch_browser_journey": (
        (re.compile(r"^/studio/events/[\da-f-]{36}/launch$"), 400),
    ),
    # The homepage's article card names a post cover the offline media store
    # does not hold; the journey is about the podcast, not that image.
    "test_homepage_latest_episode_and_global_podcast_journey": (
        (re.compile(r"^/images/posts/[a-z0-9-]+/og-image\.jpg$"), 404),
    ),
    # The homepage's latest-article card draws the article's picture; the test
    # media store holds no objects, so the synthetic article's picture is a 404.
    "test_home_events_and_detail_match_cmp_composition": (
        (re.compile(r"^/images/posts/ai-dev-tools-zoomcamp/og-image\.jpg$"), 404),
    ),
    # The rich profile's article row draws the synthetic article's picture.
    "test_rich_and_sparse_profiles_render_the_design_system_in_both_themes": (
        (re.compile(r"^/images/posts/ai-dev-tools-zoomcamp/og-image\.jpg$"), 404),
    ),
    # The article's body figures offer responsive WebP copies of their
    # original (/images/_w/...); the offline media store holds no objects, so
    # every copy is a 404 like the original itself.
    "test_the_article_page_renders_the_design_system_in_both_themes": (
        (re.compile(r"^/images/_w/[0-9]+/[0-9a-f]{12}/posts/[^/]+/[^/]+\.webp$"), 404),
    ),
    "test_the_body_reads_at_a_measure_and_keeps_its_anchors": (
        (re.compile(r"^/images/_w/[0-9]+/[0-9a-f]{12}/posts/[^/]+/[^/]+\.webp$"), 404),
    ),
    "test_a_code_sample_uses_language_tokens_in_both_themes": (
        (re.compile(r"^/images/_w/[0-9]+/[0-9a-f]{12}/posts/[^/]+/[^/]+\.webp$"), 404),
    ),
    "test_alias_query_and_safe_denial_browser_matrix": (
        (re.compile(r"^/podcast/s[0-9]+/?$"), 404),
    ),
    "test_complete_accessibility_registry": (
        (re.compile(r"^/_accessibility/identity-conflict/$"), 409),
        (re.compile(r"^/__accessibility_missing__$"), 404),
        (re.compile(r"^/people(?:/|\.html)?$"), 404),
        (re.compile(r"^/studio$"), 403),
        (re.compile(r"^/studio/audit$"), 403),
        (re.compile(r"^/studio/access/api-credentials$"), 403),
        (re.compile(r"^/register/synthetic-[a-z0-9-]+/$"), 404),
    ),
    "test_reflow_zoom_spacing_reduced_motion_and_forced_colors": (
        (re.compile(r"^/_accessibility/identity-conflict/$"), 409),
    ),
    "test_deployed_public_and_studio_html_are_exact_and_read_only": (
        (re.compile(r"^/courses/__dtc_deployed_smoke_missing_course__$"), 404),
        (re.compile(r"^/__dtc_deployed_smoke_missing__$"), 404),
    ),
    "test_fixture_redirect_gone_and_unknown_are_direct": (
        (re.compile(r"^/gone$"), 410),
        (re.compile(r"^/does-not-exist$"), 404),
    ),
    # The draft preview redraws a deliberately incomplete check with 400.
    "test_staff_preview_checks_answers_in_the_browser_and_stores_nothing": (
        (re.compile(r"^/studio/surveys/browser-draft/preview$"), 400),
    ),
    "test_staff_preview_combobox_opens_when_typed_before_scripts_finish": (
        (re.compile(r"^/studio/surveys/browser-draft-race/preview$"), 400),
    ),
    # The partner-code form deliberately submits an off-site destination first.
    "test_operator_creates_and_disables_a_code_and_the_link_routes": (
        (re.compile(r"^/studio/partners$"), 400),
    ),
    "test_preview_token_and_response_matrix_are_safe": (
        (re.compile(r"^/private/preview/$"), 400),
        (re.compile(r"^/deliberate-missing$"), 404),
    ),
    # UX-02: the failed-toggle scenarios deliberately refuse the toggle POST
    # so the page's own failure status region is what the member sees.
    "test_a_rejected_privacy_save_reverts_and_says_what_still_holds": (
        (
            re.compile(r"^/courses/toggle-reject/[^/]+/enrollment/toggle$"),
            500,
        ),
    ),
    "test_an_ended_session_is_named_as_the_reason": (
        (
            re.compile(r"^/courses/toggle-session/[^/]+/enrollment/toggle$"),
            403,
        ),
    ),
    "test_a_failed_theme_save_still_reverts_and_says_so": (
        (re.compile(r"^/accounts/settings/toggle/$"), 500),
    ),
    "test_no_database_course_catalog_uses_the_design_system_empty_state": (
        (re.compile(r"^/courses/de-zoomcamp/2026$"), 404),
    ),
    "test_empty_optional_and_error_states_are_responsive": (
        (re.compile(r"^/events/not-a-real-event$"), 404),
    ),
    "test_revocation_prevents_back_cache_and_reload": ((re.compile(r"^/studio/audit$"), 403),),
    "test_stale_browser_save_is_atomic_and_retryable": (
        (re.compile(r"^/studio/settings$"), 409),
        (re.compile(r"^/studio/navigation$"), 409),
    ),
    "test_duplicate_conflict_guidance_is_generic_and_accessible": (
        (re.compile(r"^/_identity-fixtures/link-conflict/$"), 409),
    ),
    "test_returning_learner_keeps_one_account_across_site_and_courses": (
        (re.compile(r"^/accounts/settings/email-preferences/$"), 503),
    ),
    "test_fixture_exercises_exact_case_unicode_query_and_slash_contracts": (
        (re.compile(r"^/docs/(?:exact/|Exact)$"), 404),
    ),
}
_STATUS_CONSOLE_RE = re.compile(r"server responded with a status of ([1-5][0-9]{2})")
_EMAIL_PREFERENCES_CONSOLE_RE = re.compile(
    r"^Error loading email preferences: Error: Email preferences fetch failed\n"
    r"\s+at http://127\.0\.0\.1:[0-9]+/static/settings_toggles\.js:44:17$"
)
_OFFLINE_ROUTE_BYTES: dict[str, tuple[bytes, str]] = {}
_YOUTUBE_EMBED_ORIGIN = "https://www.youtube-nocookie.com"
_SPOTIFY_EMBED_ORIGIN = "https://creators.spotify.com"
# The reviewed provider embeds an episode page may frame, keyed by origin and by
# the exact path shape `content.podcast_content` builds. The origins are the same
# ones `core.middleware`'s `frame-src` allows; the path shapes keep the stub to
# the embed endpoint rather than the whole host. The creator profile inside the
# path is content, not a boundary -- pinning one account's slug here is what made
# the stub stop matching when the browser database moved to the synthetic
# catalogue.
_PROVIDER_EMBED_ROUTES = (
    (_YOUTUBE_EMBED_ORIGIN, re.compile(r"^/embed/")),
    (_SPOTIFY_EMBED_ORIGIN, re.compile(r"^/pod/[^/]+/[^/]+/embed/episodes/")),
    ("https://open.spotify.com", re.compile(r"^/embed/episode/")),
)
PUBLIC_EVENT_TEST_NOW = datetime(2026, 8, 12, tzinfo=ZoneInfo("Europe/Berlin"))
_LIVE_SERVER_READY_TIMEOUT_SECONDS = 10.0
_LIVE_SERVER_SHUTDOWN_TIMEOUT_SECONDS = 10.0
# A failed browser step can leave the page unable to run script (a navigation
# that never commits, a stalled renderer).  The failure screenshot's redaction
# uses page.evaluate, which has no timeout, so teardown first proves the page
# answers within this bound and skips the screenshot when it does not.
_FAILURE_CAPTURE_PROBE_MS = 5_000
# How many browser network events a failed test's report keeps.
_NETWORK_TIMELINE_EVENTS = 80


class _PageLifecycle(Protocol):
    @property
    def main_frame(self) -> object: ...


class _RequestLifecycle(Protocol):
    url: str

    @property
    def frame(self) -> object: ...

    def is_navigation_request(self) -> bool: ...


class _ThreadShareableConnection(Protocol):
    def inc_thread_sharing(self) -> None: ...

    def dec_thread_sharing(self) -> None: ...


@dataclass
class _PendingAbortBatch:
    generation: int
    commit_generation: int | None
    last_event: int
    failures: list[tuple[str, str]]


@dataclass
class _NavigationAttempt:
    generation: int
    main_request: object | None = None


@dataclass(frozen=True)
class _TrackedRequest:
    page: _PageLifecycle
    generation: int
    same_origin: bool
    attempt_generation: int | None
    main_navigation: bool


class NavigationCancellationTracker:
    """Classify same-origin aborts using browser navigation/close lifecycle."""

    def __init__(self, allowed_origin: str | None) -> None:
        self._allowed_origin = allowed_origin
        self._context_closing = False
        self._page_generations: dict[_PageLifecycle, int] = {}
        self._page_events: dict[_PageLifecycle, int] = {}
        self._committed_generations: dict[_PageLifecycle, int] = {}
        self._active_attempts: dict[_PageLifecycle, _NavigationAttempt] = {}
        self._closing_pages: set[_PageLifecycle] = set()
        self._requests: dict[object, _TrackedRequest] = {}
        self._pending_aborts: dict[_PageLifecycle, _PendingAbortBatch] = {}
        self._unexplained_aborts: list[tuple[str, str]] = []

    def request_started(
        self,
        page: _PageLifecycle,
        request: _RequestLifecycle,
    ) -> None:
        event = self._next_event(page)
        generation = self._page_generations.setdefault(page, 0)
        same_origin = self._is_same_origin(request.url)
        main_navigation = (
            same_origin and request.is_navigation_request() and request.frame == page.main_frame
        )
        attempt_generation: int | None = None
        if main_navigation:
            attempt = self._active_attempts.get(page)
            if attempt is not None and attempt.main_request is None:
                self._seal_inactive_pending(page)
                attempt.main_request = request
            else:
                self._resolve_renderer_navigation_batch(page, generation, event)
                attempt = self._start_navigation(page, main_request=request)
            generation = attempt.generation
            attempt_generation = attempt.generation
        else:
            self._seal_inactive_pending(page)
            attempt = self._active_attempts.get(page)
            if same_origin and attempt is not None:
                attempt_generation = attempt.generation
        self._requests[request] = _TrackedRequest(
            page=page,
            generation=generation,
            same_origin=same_origin,
            attempt_generation=attempt_generation,
            main_navigation=main_navigation,
        )

    def request_finished(self, request: object) -> None:
        state = self._requests.pop(request, None)
        if state is None:
            return
        page = state.page
        self._next_event(page)
        if state.main_navigation:
            self._end_attempt(page, state.attempt_generation)
            self._finalize_pending(page)
        else:
            self._seal_inactive_pending(page)

    def begin_page_close(self, page: _PageLifecycle) -> None:
        self._next_event(page)
        self._finalize_pending(page)
        self._active_attempts.pop(page, None)
        self._closing_pages.add(page)

    def begin_navigation(self, page: _PageLifecycle) -> int:
        self._next_event(page)
        self._finalize_pending(page)
        return self._start_navigation(page).generation

    def _start_navigation(
        self,
        page: _PageLifecycle,
        *,
        main_request: object | None = None,
    ) -> _NavigationAttempt:
        generation = self._page_generations.setdefault(page, 0) + 1
        self._page_generations[page] = generation
        attempt = _NavigationAttempt(generation, main_request)
        self._active_attempts[page] = attempt
        return attempt

    def navigation_committed(self, page: _PageLifecycle) -> None:
        self._next_event(page)
        generation = self._page_generations.setdefault(page, 0)
        if self._committed_generations.get(page) == generation:
            self._finalize_pending(page)
        else:
            self._resolve_commit_batch(page, generation)
            self._committed_generations[page] = generation
        self._active_attempts.pop(page, None)

    def navigation_failed(self, page: _PageLifecycle) -> None:
        self._next_event(page)
        self._finalize_pending(page)
        self._active_attempts.pop(page, None)

    def begin_context_close(self) -> None:
        for page in tuple(self._pending_aborts):
            self._finalize_pending(page)
        self._active_attempts.clear()
        self._context_closing = True

    def track_abort(
        self,
        page: _PageLifecycle,
        request: _RequestLifecycle,
        failure: str | None,
    ) -> bool:
        state = self._requests.pop(request, None)
        event = self._next_event(page)
        if failure != "net::ERR_ABORTED" or not self._is_same_origin(request.url):
            self._finalize_pending(page)
            if state is not None and state.main_navigation:
                self._end_attempt(state.page, state.attempt_generation)
            return False
        if self._context_closing or page in self._closing_pages:
            self._finalize_pending(page)
            if state is not None and state.main_navigation:
                self._end_attempt(state.page, state.attempt_generation)
            return True
        if state is None:
            self._finalize_pending(page)
            return False
        if state.page is not page or not state.same_origin:
            self._finalize_pending(page)
            if state.main_navigation:
                self._end_attempt(state.page, state.attempt_generation)
            return False
        superseded = state.generation < self._page_generations.get(page, 0)
        if superseded:
            self._seal_inactive_pending(page)
            return True
        if state.main_navigation:
            self._end_attempt(page, state.attempt_generation)

        pending = self._pending_aborts.get(page)
        if (
            pending is None
            or pending.generation != state.generation
            or pending.commit_generation != state.attempt_generation
            or (pending.last_event != event - 1 and pending.commit_generation is None)
        ):
            self._finalize_pending(page)
            pending = _PendingAbortBatch(
                state.generation,
                state.attempt_generation,
                event,
                [],
            )
            self._pending_aborts[page] = pending
        pending.last_event = event
        pending.failures.append((request.url, failure))
        return True

    def take_unexplained_aborts(self) -> list[tuple[str, str]]:
        for page in tuple(self._pending_aborts):
            self._finalize_pending(page)
        unexplained = self._unexplained_aborts
        self._unexplained_aborts = []
        return unexplained

    def _finalize_pending(self, page: _PageLifecycle) -> None:
        pending = self._pending_aborts.pop(page, None)
        if pending is not None:
            self._unexplained_aborts.extend(pending.failures)

    def _seal_inactive_pending(self, page: _PageLifecycle) -> None:
        pending = self._pending_aborts.get(page)
        attempt = self._active_attempts.get(page)
        if pending is not None and (
            pending.commit_generation is None
            or attempt is None
            or pending.commit_generation != attempt.generation
        ):
            self._finalize_pending(page)

    def _next_event(self, page: _PageLifecycle) -> int:
        event = self._page_events.setdefault(page, 0) + 1
        self._page_events[page] = event
        return event

    def _resolve_renderer_navigation_batch(
        self,
        page: _PageLifecycle,
        generation: int,
        event: int,
    ) -> None:
        pending = self._pending_aborts.get(page)
        if (
            pending is not None
            and pending.generation == generation
            and pending.last_event == event - 1
        ):
            self._pending_aborts.pop(page)
            return
        self._finalize_pending(page)

    def _resolve_commit_batch(
        self,
        page: _PageLifecycle,
        generation: int,
    ) -> None:
        pending = self._pending_aborts.get(page)
        if pending is not None and pending.commit_generation == generation:
            self._pending_aborts.pop(page)
            return
        self._finalize_pending(page)

    def _end_attempt(
        self,
        page: _PageLifecycle,
        generation: int | None,
    ) -> None:
        attempt = self._active_attempts.get(page)
        if attempt is not None and attempt.generation == generation:
            self._active_attempts.pop(page)

    def _is_same_origin(self, url: str) -> bool:
        parsed = urlsplit(url)
        return self._allowed_origin == f"{parsed.scheme}://{parsed.netloc}"


def pytest_configure(config: pytest.Config) -> None:
    for url, (fixture_name, provenance_name, content_type) in OFFLINE_ROUTE_FIXTURES.items():
        fixture = PUBLIC_FIXTURE_ROOT / fixture_name
        provenance = PUBLIC_FIXTURE_ROOT / provenance_name
        validate_public_fixture(fixture, provenance)
        _OFFLINE_ROUTE_BYTES[url] = (fixture.read_bytes(), content_type)
    runtime = get_test_runtime(Path(__file__).resolve().parent)
    if config.option.basetemp is None:
        config.option.basetemp = runtime.worker(current_worker_id()).browser / "pytest"
    for marker, description in (
        ("smoke", "bounded availability/auth local Playwright coverage"),
        ("core", "bounded release-critical local Playwright coverage"),
        ("full", "additional deterministic local Playwright coverage"),
        ("remote_readonly", "explicit deployed read-only coverage"),
        ("remote_mutation", "explicit isolated-development synthetic mutation"),
        ("live_email", "explicit controlled-recipient live email smoke"),
        ("live_provider", "explicit provider/webhook integration smoke"),
    ):
        config.addinivalue_line("markers", f"{marker}: {description}")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        path = Path(str(item.path)).as_posix()
        markers = {marker.name for marker in item.iter_markers()}
        local = markers & LOCAL_MARKERS
        safety = markers & SAFETY_MARKERS
        if (
            "/playwright_tests/" in f"/{path}"
            and local
            and ("live_server" in getattr(item, "fixturenames", ()) or "django_db" in markers)
        ):
            item.add_marker(
                pytest.mark.django_db(transaction=True, serialized_rollback=True),
                append=False,
            )
        if "/playwright_tests/" in f"/{path}" and len(local) != 1:
            raise pytest.UsageError(
                f"{item.nodeid}: every Playwright test requires exactly one smoke/core/full marker"
            )
        if len(safety) > 1:
            raise pytest.UsageError(
                f"{item.nodeid}: a test cannot combine multiple live/remote safety markers"
            )


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    safety = sorted({marker.name for marker in item.iter_markers()} & SAFETY_MARKERS)
    if safety:
        authorize_from_environment(safety[0])


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call):
    outcome = yield
    report = outcome.get_result()
    setattr(item, f"rep_{report.when}", report)


@pytest.fixture(autouse=True)
def _fresh_public_media_store() -> Generator[None]:
    """Drop the process-cached media stores so an upload never leaks into the next test."""

    from content.media_store import _build_media_store, clear_original_cache
    from core.ttl_cache import clear_all_ttl_caches

    _build_media_store.cache_clear()
    clear_original_cache()
    clear_all_ttl_caches()
    yield
    _build_media_store.cache_clear()
    clear_original_cache()
    clear_all_ttl_caches()


@pytest.fixture(autouse=True)
def _deny_external_network() -> Generator[None]:
    from django.conf import settings

    if settings.configured:
        settings.EMAIL_BACKEND = SYNTHETIC_EMAIL_BACKEND
    with NetworkGuard():
        yield


def _live_server_connections(
    server: live_server_helper.LiveServer,
) -> tuple[_ThreadShareableConnection, ...]:
    return tuple(server.thread.connections_override.values())


def _live_server_diagnostic(
    server: live_server_helper.LiveServer,
    *,
    phase: str,
    timeout_seconds: float,
    outcome: str = "timed out",
    shutdown_thread_alive: bool | None = None,
) -> str:
    thread = server.thread
    error = thread.error
    error_detail = "none" if error is None else f"{type(error).__name__}: {error}"
    details = [
        f"live-server {phase} {outcome} after {timeout_seconds:.1f}s",
        f"thread_alive={thread.is_alive()}",
        f"ready={thread.is_ready.is_set()}",
        f"thread_id={thread.ident}",
        f"port={thread.port}",
        f"error={error_detail}",
    ]
    if shutdown_thread_alive is not None:
        details.append(f"shutdown_thread_alive={shutdown_thread_alive}")
    return "; ".join(details)


def _restore_live_server_connections(
    connections: tuple[_ThreadShareableConnection, ...],
) -> None:
    for connection in reversed(connections):
        connection.dec_thread_sharing()


def _stop_live_server(
    server: live_server_helper.LiveServer,
    *,
    connections: tuple[_ThreadShareableConnection, ...],
) -> None:
    termination_errors: list[BaseException] = []

    def terminate() -> None:
        try:
            server.thread.terminate()
        except BaseException as error:  # pragma: no cover - exercised by a broken server
            termination_errors.append(error)

    shutdown_thread = threading.Thread(
        target=terminate,
        name="dtc-live-server-shutdown",
        daemon=True,
    )
    shutdown_thread.start()
    shutdown_thread.join(timeout=_LIVE_SERVER_SHUTDOWN_TIMEOUT_SECONDS)
    server_thread_alive = server.thread.is_alive()
    if shutdown_thread.is_alive() or server_thread_alive:
        if not server_thread_alive:
            _restore_live_server_connections(connections)
        raise RuntimeError(
            _live_server_diagnostic(
                server,
                phase="shutdown",
                timeout_seconds=_LIVE_SERVER_SHUTDOWN_TIMEOUT_SECONDS,
                shutdown_thread_alive=shutdown_thread.is_alive(),
            )
        )
    if termination_errors:
        _restore_live_server_connections(connections)
        raise RuntimeError(
            "live-server shutdown raised "
            f"{type(termination_errors[0]).__name__}: {termination_errors[0]}"
        ) from termination_errors[0]
    _restore_live_server_connections(connections)


def _start_live_server(server: live_server_helper.LiveServer) -> None:
    connections = _live_server_connections(server)
    for connection in connections:
        connection.inc_thread_sharing()
    try:
        server.thread.start()
    except BaseException:
        _restore_live_server_connections(connections)
        raise

    try:
        if not server.thread.is_ready.wait(timeout=_LIVE_SERVER_READY_TIMEOUT_SECONDS):
            raise RuntimeError(
                _live_server_diagnostic(
                    server,
                    phase="readiness",
                    timeout_seconds=_LIVE_SERVER_READY_TIMEOUT_SECONDS,
                )
            )
        if server.thread.error is not None:
            raise RuntimeError(
                _live_server_diagnostic(
                    server,
                    phase="startup",
                    timeout_seconds=_LIVE_SERVER_READY_TIMEOUT_SECONDS,
                    outcome="reported an error",
                )
            ) from server.thread.error
    except BaseException as start_error:
        try:
            _stop_live_server(server, connections=connections)
        except BaseException as shutdown_error:
            raise RuntimeError(
                f"{start_error} (startup cleanup failed: {shutdown_error})"
            ) from start_error
        raise


@pytest.fixture(scope="session")
def django_db_setup(django_db_setup, django_db_blocker) -> None:
    """Give the browser database the reviewed rows every public page renders from.

    ``test_support.django_runner.IsolatedDiscoverRunner`` loads the reviewed reference
    data — event identities and content, documentation, course FAQ, the editorial
    catalogue and the homepage testimonials — right after ``migrate`` builds a Django
    test database.  pytest-django does not use that runner: its ``django_db_setup``
    calls ``django.test.utils.setup_databases`` directly, so a Playwright session used
    to start on a database holding nothing but schema.

    That is why the browser suite broke when public content moved into the database:
    the pages are correct on an empty database — hubs render empty and details 404 —
    but a browser test that measures an article, a podcast season, a wiki page or an
    event has to own those rows.  Loading exactly what the Django runner loads keeps
    both suites reading one set of rows, so their assertions cannot drift.

    ``serialized_rollback`` restores each transactional test from the snapshot Django
    takes inside ``create_test_db``, which is older than this load, so the snapshot is
    taken again afterwards.  The Django runner needs no such step: it loads the rows
    from inside ``IsolatedSQLiteCreation.create_test_db``, ahead of every clone and
    the snapshot.  Only the runner can do that — the creation class is what it swaps
    in, and ``django.test.utils.setup_databases`` uses the stock one.
    """

    from django.db import connections

    from test_support.reference_data import load_reviewed_reference_data

    del django_db_setup
    with django_db_blocker.unblock():
        for connection in connections.all():
            # A pytest run whose selected tests need no database gets no database, so
            # there is nothing to seed and no schema to seed it into.
            if not connection.introspection.table_names():
                continue
            load_reviewed_reference_data()
            if getattr(connection, "_test_serialized_contents", None) is not None:
                setattr(  # noqa: B010
                    connection,
                    "_test_serialized_contents",
                    connection.creation.serialize_db_to_string(),
                )


@pytest.fixture(scope="session")
def live_server(django_db_setup: None):
    from django.conf import settings

    del django_db_setup
    server = live_server_helper.LiveServer("127.0.0.1", start=False)
    started = False
    try:
        _start_live_server(server)
        started = True
        settings.TEST_RUNTIME.record_server(origin=server.url, worker_id=current_worker_id())
        yield server
    finally:
        if started:
            _stop_live_server(server, connections=_live_server_connections(server))


@pytest.fixture
def stable_public_event_clock() -> Generator[None]:
    """Keep browser event pages aligned with the deterministic public fixture."""

    with patch("content.event_content.timezone.now", return_value=PUBLIC_EVENT_TEST_NOW):
        yield


@pytest.fixture
def homepage_course_catalog(transactional_db: None) -> None:
    """Give the homepage the course rows its catalogue band renders from.

    Issue #307 moved the homepage from the checked projection to ``courses.Course`` /
    ``courses.Cohort``, so the featured panel and the catalogue cards exist only when the
    database holds visible cohorts.  A browser test must therefore own the rows it
    measures instead of standing on whatever a developer database happens to contain.

    This lives here rather than beside one browser test because three separate browser
    modules need the same rows, and they must all measure one shape: six families, the
    featured one shown by the panel and the other five as cards.  It is the same helper
    the Django homepage suites use, so the browser and Django assertions cannot drift.

    ``courses`` models are imported inside the fixture: this conftest is loaded before
    Django's application registry is ready.
    """

    del transactional_db
    from test_support.course_catalog import build_reviewed_catalog

    build_reviewed_catalog()


@pytest.fixture
def browser_context_args() -> dict[str, object]:
    return {
        "accept_downloads": False,
        "color_scheme": "light",
        "locale": "en-US",
        "reduced_motion": "reduce",
        "service_workers": "block",
        "timezone_id": "UTC",
    }


@pytest.fixture
def strict_csp_page(
    browser: Browser,
    browser_context_args: dict[str, object],
    request: pytest.FixtureRequest,
    live_server,
):
    """Provide a browser page that receives and enforces the production CSP.

    The regular ``context`` fixture intentionally enables Playwright's
    ``bypass_csp`` only because its failure screenshot wrapper evaluates a
    redaction script in the page.  This fixture has no screenshot/evaluation
    wrapper, so the browser smoke can prove the response policy itself.
    """

    del browser_context_args
    context = browser.new_context(
        accept_downloads=False,
        color_scheme="light",
        locale="en-US",
        reduced_motion="reduce",
        service_workers="block",
        timezone_id="UTC",
    )
    context_closed = False

    def close_context_after_setup_failure() -> None:
        nonlocal context_closed
        if context_closed:
            return
        try:
            context.close()
        finally:
            context_closed = True

    request.addfinalizer(close_context_after_setup_failure)
    origin = live_server.url

    def route_request(route: Route) -> None:
        url = route.request.url
        parsed = urlsplit(url)
        request_origin = f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme in {"about", "blob", "data"} or request_origin == origin:
            route.continue_()
            return
        route.abort("blockedbyclient")

    context.route("**/*", route_request)
    page = context.new_page()
    try:
        yield page
    finally:
        try:
            context.close()
        except BaseException as error:  # pragma: no cover - browser failure path
            pytest.fail(f"strict CSP browser context cleanup failed ({type(error).__name__})")
        finally:
            context_closed = True


@pytest.fixture
def context(
    browser: Browser,
    browser_context_args: dict[str, object],
    request: pytest.FixtureRequest,
) -> Generator[BrowserContext]:
    from django.conf import settings

    safety_marker = next(
        iter({marker.name for marker in request.node.iter_markers()} & SAFETY_MARKERS),
        None,
    )
    authorization: SafetyAuthorization | None = None
    allowed_origin: str | None = None
    if safety_marker:
        authorization = authorize_from_environment(safety_marker)
        allowed_origin = authorization.base_url
    elif "live_server" in request.fixturenames:
        allowed_origin = request.getfixturevalue("live_server").url

    worker = settings.TEST_RUNTIME.worker(current_worker_id())
    artifact_name = _bounded_artifact_name(request.node.nodeid)
    trace_path = worker.artifacts / f"{artifact_name}.zip"
    screenshot_path = worker.artifacts / f"{artifact_name}.png"
    del browser_context_args
    context = browser.new_context(
        # The fixture's screenshot wrapper uses page.evaluate to redact
        # credentials before writing test artifacts.  Keep that test-harness
        # mechanism independent of the production CSP; real browser clients
        # still receive and enforce the response policy unchanged.
        bypass_csp=True,
        accept_downloads=False,
        color_scheme="light",
        locale="en-US",
        reduced_motion="reduce",
        service_workers="block",
        timezone_id="UTC",
    )
    context_closed = False

    def close_context_after_setup_failure() -> None:
        nonlocal context_closed
        if context_closed:
            return
        try:
            context.close()
        finally:
            context_closed = True

    request.addfinalizer(close_context_after_setup_failure)
    denied_urls: set[str] = set()
    failures: list[str] = []
    cancellation_tracker = NavigationCancellationTracker(allowed_origin)
    # A request that never completes (a click stuck on "waiting for scheduled
    # navigations") leaves no trace in the failure itself.  Keep a short,
    # path-only timeline (method, path, status; never a query, header or body)
    # so a failed run shows whether the POST was sent, answered or never ended.
    network_timeline: deque[str] = deque(maxlen=_NETWORK_TIMELINE_EVENTS)
    timeline_started = time.monotonic()

    def note_network(event: str, method: str, url: str, detail: str = "") -> None:
        parsed = urlsplit(url)
        if allowed_origin != f"{parsed.scheme}://{parsed.netloc}":
            return
        network_timeline.append(
            f"+{time.monotonic() - timeline_started:7.2f}s {event:<8} {method:<4} "
            f"{parsed.path}{' ' + detail if detail else ''}"
        )

    context.add_init_script(_frozen_clock_script())

    def route_request(route: Route) -> None:
        url = route.request.url
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if parsed.scheme in {"about", "blob", "data"}:
            route.continue_()
            return
        if authorization is None and url in _OFFLINE_ROUTE_BYTES:
            body, content_type = _OFFLINE_ROUTE_BYTES[url]
            route.fulfill(
                status=200,
                content_type=content_type,
                body=body,
                headers={"access-control-allow-origin": "*"},
            )
            return
        if authorization is None and any(
            f"{parsed.scheme}://{parsed.netloc}" == origin and pattern.match(parsed.path)
            for origin, pattern in _PROVIDER_EMBED_ROUTES
        ):
            # Episode pages render a validated provider iframe.  Keep every core
            # browser scenario offline while allowing the iframe contract itself
            # to load, just as episode-specific tests do with their page route.
            route.fulfill(status=200, content_type="text/html", body="")
            return
        if allowed_origin and origin == allowed_origin:
            if authorization is not None:
                authorization.authorize_request(route.request.method, url)
            route.continue_()
            return
        denied_urls.add(url)
        failures.append(
            f"external request denied: {parsed.hostname or 'unknown host'}{parsed.path}"
        )
        route.abort("blockedbyclient")

    context.route("**/*", route_request)
    context.tracing.start(screenshots=True, snapshots=True, sources=False)
    expected_statuses: set[int] = set()

    def configure_page(page) -> None:
        original_screenshot = page.screenshot
        original_close = page.close
        screenshot_depth = 0
        page._dtc_screenshot_depth = 0

        def screenshot_without_private_values(*args, **kwargs):
            nonlocal screenshot_depth
            page.evaluate(_SCREENSHOT_REDACTION_SCRIPT)
            screenshot_depth += 1
            page._dtc_screenshot_depth = screenshot_depth
            try:
                return original_screenshot(*args, **kwargs)
            finally:
                screenshot_depth -= 1
                page._dtc_screenshot_depth = screenshot_depth
                page.evaluate(
                    "globalThis.__dtcRestoreScreenshotValues?.(); "
                    "delete globalThis.__dtcRestoreScreenshotValues;"
                )

        page.screenshot = screenshot_without_private_values

        def navigation_with_lifecycle(original_navigation):
            def navigate(*args, **kwargs):
                cancellation_tracker.begin_navigation(page)
                try:
                    result = original_navigation(*args, **kwargs)
                except BaseException:
                    cancellation_tracker.navigation_failed(page)
                    raise
                else:
                    cancellation_tracker.navigation_committed(page)
                    return result

            return navigate

        for navigation_method in (
            "goto",
            "reload",
            "go_back",
            "go_forward",
            "set_content",
        ):
            original_navigation = getattr(page, navigation_method)
            setattr(
                page,
                navigation_method,
                navigation_with_lifecycle(original_navigation),
            )

        def close_with_lifecycle(*args, **kwargs):
            cancellation_tracker.begin_page_close(page)
            return original_close(*args, **kwargs)

        page.close = close_with_lifecycle

        def record_response(response) -> None:
            parsed = urlsplit(response.url)
            if allowed_origin == f"{parsed.scheme}://{parsed.netloc}" and _expected_local_response(
                request.node.name,
                response.status,
                parsed.path,
            ):
                expected_statuses.add(response.status)

        def record_console(message) -> None:
            if message.type != "error":
                return
            test_name = request.node.name.partition("[")[0]
            if (
                test_name == "test_returning_learner_keeps_one_account_across_site_and_courses"
                and _EMAIL_PREFERENCES_CONSOLE_RE.fullmatch(message.text)
            ):
                return
            status = _STATUS_CONSOLE_RE.search(message.text)
            if status and int(status.group(1)) in expected_statuses:
                return
            if not _expected_denial_message(message.text, denied_urls):
                failures.append(f"console error: {message.text}")

        def reject_dialog(dialog) -> None:
            failures.append(f"unexpected dialog: {dialog.type}")
            dialog.dismiss()

        def record_failed_request(failed) -> None:
            parsed_failed = urlsplit(failed.url)
            if (
                screenshot_depth > 0
                and failed.failure == "net::ERR_ABORTED"
                and failed.resource_type == "image"
                and allowed_origin == f"{parsed_failed.scheme}://{parsed_failed.netloc}"
            ):
                # Chromium's full-page screenshot temporarily overrides device
                # metrics, causing responsive ``srcset`` images to switch widths
                # and abort the superseded candidate with ``net::ERR_ABORTED``
                # while the viewport-matched candidate finishes 200 OK.
                cancellation_tracker.request_finished(failed)
                return
            tracked_navigation_abort = cancellation_tracker.track_abort(
                page,
                failed,
                failed.failure,
            )
            if failed.url in denied_urls:
                return
            if _expected_offline_asset_abort(failed.url, failed.failure):
                return
            if _expected_local_request_failure(request.node.name, failed.url):
                return
            if tracked_navigation_abort:
                return
            failures.append(
                f"request failed: {urlsplit(failed.url).path} ({failed.failure or 'unknown'})"
            )

        page.on(
            "request",
            lambda started: note_network("request", started.method, started.url),
        )
        page.on(
            "response",
            lambda response: note_network(
                "response",
                response.request.method,
                response.url,
                str(response.status),
            ),
        )
        page.on(
            "requestfinished",
            lambda done: note_network("finished", done.method, done.url),
        )
        page.on(
            "requestfailed",
            lambda failed: note_network(
                "failed", failed.method, failed.url, failed.failure or "unknown"
            ),
        )
        page.on(
            "framenavigated",
            lambda frame: (
                note_network("navigated", "GET", frame.url) if frame == page.main_frame else None
            ),
        )
        page.on("pageerror", lambda error: failures.append(f"page error: {error}"))
        page.on("console", record_console)
        page.on(
            "request",
            lambda started: cancellation_tracker.request_started(page, started),
        )
        page.on("response", record_response)
        page.on("requestfinished", cancellation_tracker.request_finished)
        page.on("requestfailed", record_failed_request)
        page.on(
            "framenavigated",
            lambda frame: (
                cancellation_tracker.navigation_committed(page)
                if frame == page.main_frame
                else None
            ),
        )
        page.on("close", lambda _closed_page: cancellation_tracker.begin_page_close(page))
        page.on("dialog", reject_dialog)
        page.on("download", lambda download: failures.append("unexpected download"))

    context.on("page", configure_page)
    try:
        yield context
    finally:
        cleanup_errors: list[str] = []
        try:
            for failed_url, failure in cancellation_tracker.take_unexplained_aborts():
                failures.append(f"request failed: {urlsplit(failed_url).path} ({failure})")
            cancellation_tracker.begin_context_close()
        except BaseException as error:
            cleanup_errors.append(f"browser lifecycle finalization failed ({type(error).__name__})")
        pages: list = []
        try:
            report = getattr(request.node, "rep_call", None)
            if report is not None and report.failed:
                request.node.add_report_section(
                    "teardown",
                    "browser network timeline",
                    "\n".join(network_timeline) or "no same-origin requests recorded",
                )
                pages = context.pages
                if pages:
                    try:
                        pages[0].wait_for_function("() => true", timeout=_FAILURE_CAPTURE_PROBE_MS)
                        pages[0].screenshot(
                            path=screenshot_path,
                            full_page=True,
                            timeout=_FAILURE_CAPTURE_PROBE_MS,
                        )
                    except PlaywrightTimeoutError:
                        # The page is stuck (for example a navigation that never
                        # commits).  The test already failed; a page that cannot
                        # answer is left without a screenshot instead of adding a
                        # teardown error that hides the real failure.
                        request.node.add_report_section(
                            "teardown",
                            "browser failure capture",
                            f"skipped: the page did not answer within "
                            f"{_FAILURE_CAPTURE_PROBE_MS} ms "
                            f"(page url {urlsplit(pages[0].url).path})",
                        )
        except BaseException as error:
            cleanup_errors.append(
                f"browser failure capture failed ({type(error).__name__}; "
                f"page url {urlsplit(pages[0].url).path if pages else 'none'})"
            )
        try:
            context.tracing.stop(path=trace_path)
        except BaseException as error:
            cleanup_errors.append(f"browser trace cleanup failed ({type(error).__name__})")
        try:
            redact_trace_emails(trace_path)
        except BaseException as error:
            cleanup_errors.append(f"browser trace redaction failed ({type(error).__name__})")
        try:
            context.close()
        except BaseException as error:
            cleanup_errors.append(f"browser context cleanup failed ({type(error).__name__})")
        finally:
            context_closed = True
        try:
            # Scan only artifacts created by this browser case here.  Re-reading
            # every prior compressed trace after every test is quadratic and can
            # itself cross the per-test diagnostic budget.  Session teardown
            # still scans the complete publication roots once, including the
            # separately captured screenshot handoff tree.
            scan_artifacts(
                worker.artifacts,
                canaries=artifact_canaries(),
                paths=(trace_path, screenshot_path),
            )
        except BaseException as error:
            cleanup_errors.append(f"browser artifact scan failed ({type(error).__name__})")
        failures.extend(cleanup_errors)
        if failures:
            pytest.fail("; ".join(sorted(set(failures))))


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    from django.conf import settings
    from django.db import connections

    del exitstatus
    if settings.configured and hasattr(settings, "TEST_RUNTIME"):
        try:
            worker = settings.TEST_RUNTIME.worker(current_worker_id())
            for root in owned_publication_roots(settings.BASE_DIR, worker.artifacts):
                scan_artifacts(root, canaries=artifact_canaries())
        except CaptureSafetyError as error:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
            reporter = session.config.pluginmanager.get_plugin("terminalreporter")
            if reporter is not None:
                reporter.write_line(
                    f"ERROR: protected value detected in owned test artifacts ({error})",
                    red=True,
                )
        finally:
            connections.close_all()
            settings.TEST_RUNTIME.cleanup()


def _bounded_artifact_name(nodeid: str) -> str:
    stem = "".join(character if character.isalnum() else "-" for character in nodeid)
    stem = "-".join(part for part in stem.split("-") if part)[:72]
    digest = hashlib.sha256(nodeid.encode("utf-8")).hexdigest()[:12]
    return f"{stem or 'test'}-{digest}"


_SCREENSHOT_REDACTION_SCRIPT = r"""
    (() => {
      const email = /[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[a-z0-9-]+(?:\.[a-z0-9-]+)+/gi;
      const restores = [];
      const redact = (value) => value.replace(email, "[REDACTED]");
      const walker = document.createTreeWalker(document.documentElement, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode())) {
        const parent = node.parentElement;
        if (parent && ["SCRIPT", "STYLE"].includes(parent.tagName)) continue;
        const replacement = redact(node.nodeValue || "");
        if (replacement !== node.nodeValue) {
          const current = node;
          const original = current.nodeValue;
          restores.push(() => { current.nodeValue = original; });
          current.nodeValue = replacement;
        }
      }
      for (const element of document.querySelectorAll("input, textarea")) {
        const replacement = redact(element.value || "");
        if (replacement !== element.value) {
          const original = element.value;
          restores.push(() => { element.value = original; });
          element.value = replacement;
        }
      }
      globalThis.__dtcRestoreScreenshotValues = () => {
        for (const restore of restores.reverse()) restore();
      };
    })();
"""


def _frozen_clock_script() -> str:
    milliseconds = int(DEFAULT_FROZEN_AT.timestamp() * 1000)
    return f"""
        (() => {{
          const NativeDate = Date;
          const fixed = {milliseconds};
          class FrozenDate extends NativeDate {{
            constructor(...args) {{ super(...(args.length ? args : [fixed])); }}
            static now() {{ return fixed; }}
          }}
          Object.setPrototypeOf(FrozenDate, NativeDate);
          globalThis.Date = FrozenDate;
        }})();
    """


def _expected_denial_message(message: str, denied_urls: set[str]) -> bool:
    if "ERR_BLOCKED_BY_CLIENT" not in message and "ERR_FAILED" not in message:
        return False
    return bool(denied_urls)


# The reviewed reference articles name a social-card thumbnail whose bytes the browser
# database never records (no media object is loaded), and the homepage's "Latest article"
# row draws that thumbnail.  The 404 is the unrecorded-media contract, not a page fault.
_REFERENCE_ARTICLE_THUMBNAIL = re.compile(r"^/images/posts/[a-z0-9-]+/og-image\.jpg$")


def _expected_local_response(node_name: str, status: int, path: str) -> bool:
    if status == 404 and _REFERENCE_ARTICLE_THUMBNAIL.fullmatch(path):
        return True
    test_name = node_name.partition("[")[0]
    return any(
        expected_status == status and pattern.fullmatch(path)
        for pattern, expected_status in EXPECTED_LOCAL_RESPONSES.get(test_name, ())
    )


def _expected_local_request_failure(node_name: str, url: str) -> bool:
    test_name = node_name.partition("[")[0]
    path = urlsplit(url).path
    return any(
        pattern.fullmatch(path)
        for pattern, _expected_status in EXPECTED_LOCAL_RESPONSES.get(test_name, ())
    )


def _expected_offline_asset_abort(url: str, failure: str | None) -> bool:
    return failure == "net::ERR_ABORTED" and url in _OFFLINE_ROUTE_BYTES
