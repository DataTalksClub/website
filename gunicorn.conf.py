"""Gunicorn serving config: threaded workers so one slow request cannot stall health.

WEB_CONCURRENCY defaults to 4 workers; WEB_THREADS defaults to 2 threads per
worker with the gthread class. The entrypoint keeps the same explicit CLI flags
(timeout 90, access-log format, logger class) so the source-policy contract
stays byte-stable; this file is the in-repo canonical record the deploy files
mirror.
"""

import gc
import logging
import os
import random
import subprocess
import sys
import threading
import time


def _int_env(name: str, default: int, minimum: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        value = default
    return max(minimum, value)


workers = _int_env("WEB_CONCURRENCY", 4, 2)
threads = _int_env("WEB_THREADS", 2, 2)
worker_class = "gthread"
# Import Django once per release. Set GUNICORN_PRELOAD_APP=false and restart
# the master to return to per-worker imports.
preload_app = os.getenv("GUNICORN_PRELOAD_APP", "true").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
timeout = 90
graceful_timeout = 30
bind = "0.0.0.0:8000"
keepalive = 5
# Recycling a worker drops its compiled templates, catalogue stamps and
# database connection, so its next request re-renders from scratch (measured
# 0.9-2.9 s per page on prod).  /health/ready probes count towards
# max_requests, so 1000 recycled both workers roughly every half hour on
# health checks alone, and those cold renders dominated real-traffic p95.
# 20000 keeps the leak-hedge recycle at a few-times-a-day cadence instead.
max_requests = 20000
max_requests_jitter = 2000

_health_server = None


def _start_indexnow_boot_ping() -> None:
    """Spawn a one-shot post-deploy IndexNow ping on production boots.

    Runs only when ``INDEXNOW_KEY`` is set, ``DTC_APEX_CUTOVER`` is enabled,
    and ``INDEXNOW_PING_ON_BOOT`` is not disabled.  Executes in a child process
    reaped by a daemon thread so Gunicorn master memory stays small, startup
    and ``/health/ready`` are never blocked, and failures never affect serving.
    """

    key = os.getenv("INDEXNOW_KEY", "").strip()
    apex_enabled = os.getenv("DTC_APEX_CUTOVER", "").strip().lower() in {"1", "true", "yes", "on"}
    boot_enabled = os.getenv("INDEXNOW_PING_ON_BOOT", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if not key or not apex_enabled or not boot_enabled:
        return

    def _run() -> None:
        logger = logging.getLogger("gunicorn.error")
        try:
            completed = subprocess.run(
                [sys.executable, "manage.py", "indexnow_ping", "--wait-for-key"],
                check=False,
                timeout=180,
            )
            if completed.returncode != 0:
                logger.warning("indexnow_boot_ping_exited returncode=%s", completed.returncode)
        except Exception as error:
            logger.warning(
                "indexnow_boot_ping_failed exception_type=%s",
                type(error).__name__,
            )

    threading.Thread(target=_run, name="indexnow-boot-ping", daemon=True).start()


def _page_cache_warm_command() -> list[str] | None:
    """The one-shot page-cache warm command for this boot, or ``None``.

    Production only (``website.settings.production``) and unless
    ``PAGE_CACHE_WARM_ON_BOOT`` disables it.  The command itself also no-ops
    when the anonymous page cache is off, and replicas booting the same
    release share one run through a claim in the shared cache.
    """

    settings_module = os.getenv("DJANGO_SETTINGS_MODULE", "")
    enabled = os.getenv("PAGE_CACHE_WARM_ON_BOOT", "true").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }
    if settings_module != "website.settings.production" or not enabled:
        return None
    return [
        sys.executable,
        "manage.py",
        "warm_anonymous_page_cache",
        # Let the workers finish their own warmup first, then render at a
        # lower CPU priority than live requests.
        "--delay",
        "20",
        "--nice",
        "10",
    ]


def _start_page_cache_warm() -> None:
    """Spawn the release's anonymous page-cache warm in a reaped child process.

    Every deploy changes the release segment of the page-cache key, so the
    long-tail anonymous pages (lessons, podcast episodes and transcripts)
    otherwise miss and render cold on their first visitor of each release.
    """

    command = _page_cache_warm_command()
    if command is None:
        return

    def _run() -> None:
        logger = logging.getLogger("gunicorn.error")
        try:
            completed = subprocess.run(command, check=False, timeout=30 * 60)
            if completed.returncode != 0:
                logger.warning("page_cache_warm_exited returncode=%s", completed.returncode)
        except Exception as error:
            logger.warning("page_cache_warm_failed exception_type=%s", type(error).__name__)

    threading.Thread(target=_run, name="page-cache-warm", daemon=True).start()


def _public_page_refresh_command() -> list[str] | None:
    """The family-page refresher for this web boot, or ``None``.

    Only when ``PAGE_CACHE_REFRESH=web``: by default the production worker
    container runs the site's one refresher (core/page_refresh_process.py,
    intakes 8b1768de and e232976d).
    """

    from core.page_refresh_process import refresh_command

    return refresh_command("web")


def _start_public_page_refresh() -> None:
    """Run the refresher in a child process, restarting it if it ever exits."""

    from core.page_refresh_process import start

    start("web", logger=logging.getLogger("gunicorn.error"))


def on_starting(server) -> None:  # noqa: ARG001
    """Compute the render fingerprint once, for every worker and the warm process.

    Content-only pages in the anonymous page cache are keyed by it
    (core/render_fingerprint.py, intake a76a3764); hashing the templates and
    the static manifest here keeps that work off every worker's first request.
    """

    try:
        from core.render_fingerprint import ENVIRONMENT_VARIABLE, compute

        os.environ.setdefault(ENVIRONMENT_VARIABLE, compute())
    except Exception as error:  # Workers fall back to computing it themselves.
        logging.getLogger("gunicorn.error").warning(
            "render_fingerprint_failed exception_type=%s", type(error).__name__
        )
        return
    try:
        # How this release renders, for the worker's page refresher.
        from core.page_refresh_process import publish_web_environment

        publish_web_environment(os.environ.get(ENVIRONMENT_VARIABLE, ""))
    except Exception as error:
        logging.getLogger("gunicorn.error").warning(
            "page_refresh_web_env_publish_failed exception_type=%s", type(error).__name__
        )


def _check_preload_resources() -> None:
    """Refuse to share application connections across the fork boundary."""
    from django.core.cache import caches
    from django.db import connections

    # Database wrappers may be created while importing models. An actual
    # connection or a configured cache client must only exist in workers.
    # RedisCache.close() does not guarantee its connection pool is closed.
    if any(db.connection is not None for db in connections.all(initialized_only=True)):
        raise RuntimeError("Gunicorn preload opened a database connection")
    if caches.all(initialized_only=True):
        raise RuntimeError("Gunicorn preload initialized a cache backend")


def pre_fork(server, worker) -> None:  # noqa: ARG001
    # Space consecutive forks in the master. The first worker and a lone
    # replacement after an idle interval start immediately.
    gap_ms = min(_int_env("GUNICORN_FORK_GAP_MS", 350, 0), 1000)
    previous = getattr(server, "_dtc_last_fork", None)
    if gap_ms and previous is not None:
        delay = previous + gap_ms * random.uniform(1, 1.25) / 1000 - time.monotonic()
        if delay > 0:
            time.sleep(delay)
    server._dtc_last_fork = time.monotonic()
    # Recheck on worker replacement as well as the first boot.
    if server.cfg.preload_app:
        _check_preload_resources()


def post_fork(server, worker) -> None:  # noqa: ARG001
    global _health_server
    if server.cfg.preload_app and _health_server is not None:
        # Only the master serves health. Its thread does not survive fork.
        # shutdown()/stop() would wait for that missing thread indefinitely.
        _health_server._httpd.socket.close()
        _health_server = None


def when_ready(server) -> None:
    """Start the dedicated health server off the worker request pool."""
    global _health_server
    from core.health_server import start_for_gunicorn

    if server.cfg.preload_app:
        # Gunicorn loads WSGI before this hook. Resolve the URL imports
        # while still single threaded, before starting master-only services.
        # DB-backed warmup, provider I/O and queue instrumentation remain in
        # post_worker_init, after staging readiness, including on recycle.
        from django.urls import get_resolver

        _ = get_resolver().url_patterns
        gc.collect()
        _check_preload_resources()
        if threading.active_count() != 1:
            raise RuntimeError("Gunicorn preload started a background thread")
        gc.freeze()
    _health_server = start_for_gunicorn(server)
    _start_indexnow_boot_ping()
    _start_page_cache_warm()
    _start_public_page_refresh()


def on_exit(server) -> None:  # noqa: ARG001
    """Stop the dedicated health server on master shutdown."""
    global _health_server
    if _health_server is not None:
        _health_server.stop()
        _health_server = None


WARMUP_TEMPLATES = (
    "core/home.html",
    "core/member_home.html",
    "core/tour.html",
    "accounts/account_settings.html",
    "account/welcome.html",
    "courses/course_list.html",
    "courses/course_family.html",
    "courses/_family_public_body.html",
    "courses/course.html",
    "courses/shared_module.html",
    "courses/shared_lesson.html",
    # The landing page of every sign-up's confirmation email (intake 8fe34533):
    # its first render after a rollout compiled the page and its base.
    "courses/registration_confirm.html",
    # Studio landing cold open t4449u: the first GET /studio/ in a fresh
    # worker compiled home + base + section nav + shell head (~150 ms in the
    # shell profile) while production p95 was measured across rolling
    # workers. Warm them with the public set so a fresh worker serves Studio
    # from compiled templates.
    "studio/home.html",
    "studio/base.html",
    "studio/_section_nav.html",
    "core/_site_shell_head.html",
    "public/podcast_hub.html",
    "public/podcast_detail.html",
    "public/podcast_transcript.html",
    "public/collection_hub.html",
    "public/article_detail.html",
    "public/events.html",
    "public/event_detail.html",
    "public/book_detail.html",
    "public/person_detail.html",
    "public/wiki_hub.html",
    "public/wiki_detail.html",
    "review/course_faq.html",
    "review/course_faq_module.html",
    "404.html",
)


def _warm_home_template_dependencies() -> set[str]:
    """Compile nested ``extends``, ``include``, and inclusion-tag templates for ``/``.

    ``get_template("core/home.html")`` and ``get_template("core/member_home.html")``
    parse only the top-level files; ``ExtendsNode`` (``core/content_page.html``),
    ``IncludeNode`` partials, and ``InclusionNode`` tags otherwise compile lazily
    on the first live request after ``gc.freeze()`` (measured 98-363 ms on prod).
    """

    from django.template.base import Node, NodeList
    from django.template.library import InclusionNode
    from django.template.loader import get_template
    from django.template.loader_tags import ExtendsNode, IncludeNode

    queue = ["core/home.html", "core/member_home.html"]
    seen: set[str] = set()
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        try:
            loaded = get_template(name)
        except Exception:
            continue
        inner = getattr(loaded, "template", loaded)
        nodelists: list[NodeList] = []
        root_nodelist = getattr(inner, "nodelist", None)
        if isinstance(root_nodelist, NodeList):
            nodelists.append(root_nodelist)
        extra_data = getattr(inner, "extra_data", None)
        if isinstance(extra_data, dict):
            partials = extra_data.get("partials")
            if isinstance(partials, dict):
                for partial in partials.values():
                    partial_nodelist = getattr(partial, "nodelist", None)
                    if isinstance(partial_nodelist, NodeList):
                        nodelists.append(partial_nodelist)
        for nodelist in nodelists:
            for node in nodelist.get_nodes_by_type(Node):
                target: object = None
                if isinstance(node, ExtendsNode):
                    target = getattr(node.parent_name, "var", None)
                elif isinstance(node, IncludeNode):
                    target = getattr(node.template, "var", None)
                elif isinstance(node, InclusionNode):
                    target = getattr(node, "filename", None)
                if isinstance(target, str) and target and target not in seen:
                    queue.append(target)
    return seen


def _warm_worker() -> None:
    try:
        from django.conf import settings
        from django.template.loader import get_template
        from django.urls import get_resolver

        from accounts.services.timezones import build_timezone_options
        from content import (
            catalogue,
            docs_reader,
            event_content,
            faq_data,
            podcast_content,
            podcast_hub,
            topic_reading,
            tour_content,
            wiki_content,
            wiki_reader,
        )
        from core.db_router import replica_reads
        from core.navigation import public_primary_navigation
        from core.request_cache import bind_request_memo, reset_request_memo

        get_resolver()._populate()
        build_timezone_options()
        from core.views import warm_not_found

        warm_not_found()
        for template_name in WARMUP_TEMPLATES:
            get_template(template_name)
        _warm_home_template_dependencies()

        token = bind_request_memo()
        try:
            nav = public_primary_navigation()
            if settings.ANONYMOUS_PAGE_CACHE_ENABLED:
                from django.db import router

                from core.context_processors import seed_miss_chrome_cache
                from core.models import OperationalSetting
                from core.site_settings import public_announcement
                from core.views import anonymous_home_sections
                from courses.services.member_home import (
                    _PUBLIC_CATALOGUE_CACHE,
                    _public_home_catalogue,
                    upcoming_events,
                )
                from events.queries import _UPCOMING_LINKS_CACHE

                try:
                    _PUBLIC_CATALOGUE_CACHE._shared.ensure_generation()
                    _UPCOMING_LINKS_CACHE._shared.ensure_generation()
                    with replica_reads():
                        _public_home_catalogue()
                        upcoming_events()
                        ann = public_announcement(read_using=router.db_for_read(OperationalSetting))
                        seed_miss_chrome_cache(ann, nav)
                        anonymous_home_sections()
                except Exception as error:
                    logging.getLogger("gunicorn.error").warning(
                        "gunicorn_member_home_warmup_failed exception_type=%s",
                        type(error).__name__,
                    )
            catalogue.collection_counts()
            catalogue.wiki_graph()
            catalogue.people()
            catalogue.articles()
            catalogue.books()
            catalogue.media_at("/images/_warmup")
            # The episode pages resolve guests through the lightweight chip
            # index, not the event-backed catalogue above: warm its lru entry
            # so the first live episode render does not build it.
            catalogue.chip_people_by_slug()
            catalogue.chip_people_by_path()
            podcast_hub.event_index()
            wiki_reader.wiki_pages_by_slug()
            wiki_reader.wiki_pages_by_path()
            podcasts = podcast_content.ordered_podcasts()
            if podcasts:
                podcast_content.detail_navigation(catalogue.podcasts())
                wiki_content.episode_graph(podcasts[0])
                wiki_content.related_episode_matches(podcasts[0])
                # Pre-build the stamp-cached detail parse, related ranking and
                # guest index for the newest episode so the first live render
                # after a rolling restart does not pay the cold miss.
                try:
                    podcast_content.detail_episode(podcasts[0])
                except Exception:
                    pass
                podcast_hub.guest_cards(
                    podcast_content.episode_view(
                        podcasts[0],
                        people_by_slug=catalogue.chip_people_by_slug(),
                        include_transcript=False,
                    ).guests,
                    records=catalogue.podcasts(),
                    current_slug=str(podcasts[0].get("slug") or ""),
                )
                # Long-tail detail pages miss one per distinct episode after
                # every rolling restart (each worker holds stamp-cached
                # per-slug entries: detail parse lru512, related-match
                # ranking lru512).  The 60m p95 stays >300ms on 6-8 such
                # cold singletons while warm 5m buckets pass <300ms, so
                # pre-build every slug at boot: identical values, no DB
                # reads on warm hits.  Per-episode failures never abort
                # the worker boot (empty/migrating DB stays servable).
                for record in podcasts:
                    try:
                        wiki_content.episode_graph(record)
                    except Exception:
                        pass
                    try:
                        wiki_content.related_episode_matches(record)
                    except Exception:
                        pass
                    try:
                        podcast_content.detail_episode(record)
                    except Exception:
                        pass
            wiki_content.topic_episode_weights("/wiki/_warmup")
            topic_reading.articles_citing("/wiki/_warmup")
            event_content.event_groups()
            podcast_hub.published_hub_episodes_by_slug()
            faq_data.faq_courses()
            docs_reader.docs_page(docs_reader.DOCS_ROOT_PATH)
            tour_content.tour_page()
            # The wiki hub's search index is per process: /wiki/search went
            # from p50 54 ms to 300-434 ms while each restarted worker rebuilt
            # it on its first search (intake cc786590).
            try:
                from content import wiki_hub

                wiki_hub.warm_index()
            except Exception:
                pass
        finally:
            reset_request_memo(token)
        # /courses/<slug> was the slowest signed-in route: a fresh worker's
        # first course page cost 585 ms after the warmup above (intake
        # f74583be).  Each family gets its own request memo inside the helper.
        from courses.views.course_page_context import warm_course_family_pages

        warm_course_family_pages()
    except Exception as error:
        logging.getLogger("gunicorn.error").warning(
            "gunicorn_warmup_failed exception_type=%s",
            type(error).__name__,
        )
        return


def _install_request_phase_timing(worker) -> None:
    """Time the wait for a free gthread thread (``queue_ms`` in the access log)."""

    if worker is None:
        return
    try:
        from core.request_phases import install_gthread_queue_timing

        install_gthread_queue_timing(worker)
    except Exception as error:
        logging.getLogger("gunicorn.error").warning(
            "request_phase_timing_install_failed exception_type=%s",
            type(error).__name__,
        )


def _start_provider_keepwarm(worker) -> None:
    """Keep this worker's sign-in provider connections warm (intake f4482c77)."""

    if worker is None:
        return
    try:
        from accounts.auth import start_provider_keepwarm

        start_provider_keepwarm()
    except Exception as error:
        logging.getLogger("gunicorn.error").warning(
            "provider_keepwarm_start_failed exception_type=%s",
            type(error).__name__,
        )


def post_worker_init(worker) -> None:
    """Warm process-local caches and templates before serving traffic.

    Every fresh or recycled worker otherwise compiles the large design-system
    templates and populates ``content.catalogue``, ``content.event_content``,
    ``content.faq_data``, ``content.wiki_reader``, ``content.docs_reader``, and
    timezone options on its first live request.  A failure is reported without
    logging exception text, then worker boot continues so an empty or migrating
    database does not prevent the app from starting.
    """

    if os.getenv("STAGING_WEB_READINESS") == "true":
        # Docker no longer filters staging traffic on container health.
        # Run the same checks before this worker can accept a request.
        from django.db import connections
        from django.http import HttpRequest

        from core.views import readiness

        request = HttpRequest()
        request.method = "GET"
        try:
            if readiness(request).status_code != 200:
                raise RuntimeError("Staging web readiness failed")
        finally:
            connections.close_all()

    _install_request_phase_timing(worker)
    _start_provider_keepwarm(worker)
    async_warmup = worker is not None and os.getenv(
        "GUNICORN_ASYNC_WARMUP", ""
    ).strip().lower() in {"1", "true", "yes", "on"}
    if async_warmup:
        # This is still before the worker accepts traffic. Freezing after
        # asynchronous warmup could pin objects owned by an in-flight request.
        gc.collect()
        gc.freeze()
        threading.Thread(target=_warm_worker, name="gunicorn-warmup", daemon=True).start()
        return
    _warm_worker()
    if worker is not None:
        # Keep compiled templates, URLs, and startup data out of full
        # collections. Objects allocated while serving still collect normally.
        gc.collect()
        gc.freeze()
