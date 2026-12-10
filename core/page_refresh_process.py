"""Which process runs the public page refresher, and the loop that keeps it alive.

``core.public_page_refresh`` renews the course family pages for the whole site;
one running copy is enough (a shared claim lets only one refresh at a time).
Until 10 Dec 2026 every production web replica started its own, one extra
Django boot per replica per release on a host that loses CPU in the afternoon
and evening (intake e232976d).  Now the production worker container
(``jobs_worker``) runs the only one, and the web replicas run none.

``PAGE_CACHE_REFRESH`` picks the process:

- ``worker`` (default, also ``true``/``on``): the worker container.
- ``web``: every gunicorn web replica (the old behaviour).
- ``false``/``off``/``0``/``no``: nowhere (staging sets this).

The refresher stores anonymous pages that visitors of the web replicas are
served, so in the worker it must render exactly as the web does.  The worker
service's own environment does not say how: its release identity (shown in
the page footer) is not updated by a promotion, and it has no apex-cutover
flag or public host.  So every production web boot publishes the few
non-secret values that shape a page (``WEB_RENDER_KEYS``) in the cache Redis
under its render fingerprint (``publish_web_environment``, from
gunicorn.conf.py), and the worker's refresher runs with the values published
for its own fingerprint -- the same templates and static files -- and waits
while there are none (``worker_environment``).

This module imports only the standard library (and ``redis`` lazily):
gunicorn.conf.py uses it before Django starts.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

PRODUCTION_SETTINGS = "website.settings.production"
WORKER_SETTINGS = "website.settings.worker"

#: The settings module each refresher host runs with in production.
HOST_SETTINGS = {"web": PRODUCTION_SETTINGS, "worker": WORKER_SETTINGS}

_OFF = {"0", "false", "no", "off", "none"}

#: Wait after a refresher exits, or while no web environment is published,
#: before trying again.
RESTART_SECONDS = 60

#: The web environment values a stored anonymous page depends on.  None is a
#: secret: the release identity (page footer), the apex cutover flag (canonical
#: origin) and the served hosts (which host the refresher requests).
WEB_RENDER_KEYS = (
    "VERSION",
    "SOURCE_SHA",
    "IMAGE_DIGEST",
    "DTC_APEX_CUTOVER",
    "DJANGO_ALLOWED_HOSTS",
)

#: A published web environment outlives any gap between releases.
WEB_ENVIRONMENT_TTL_SECONDS = 7 * 24 * 3600

BASE_DIR = Path(__file__).resolve().parents[1]


def refresher_host(environ: Mapping[str, str] | None = None) -> str:
    """``"worker"``, ``"web"`` or ``""`` (off) from ``PAGE_CACHE_REFRESH``."""

    environ = os.environ if environ is None else environ
    raw = environ.get("PAGE_CACHE_REFRESH", "worker").strip().lower()
    if raw in _OFF:
        return ""
    if raw == "web":
        return "web"
    return "worker"


def refresh_command(process: str, environ: Mapping[str, str] | None = None) -> list[str] | None:
    """The refresher command if ``process`` (``web``/``worker``) runs it, else ``None``.

    Production boots only: the web replicas run ``website.settings.production``
    and the worker ``website.settings.worker``; tests, development and
    management commands never start one.
    """

    environ = os.environ if environ is None else environ
    if environ.get("DJANGO_SETTINGS_MODULE", "") != HOST_SETTINGS.get(process):
        return None
    if refresher_host(environ) != process:
        return None
    return [
        sys.executable,
        "manage.py",
        "refresh_public_pages",
        # After the process's own boot work; below live work in CPU priority.
        "--delay",
        "15",
        "--nice",
        "10",
    ]


def web_environment_key(fingerprint: str, environ: Mapping[str, str]) -> str:
    """One key per database and render fingerprint (staging never reads production's)."""

    database = environ.get("DEPLOY_EXPECTED_DATABASE", "") or "-"
    return f"dtc:page-refresh:web-env:{database}:{fingerprint}"


def _redis_client(environ: Mapping[str, str]) -> Any:
    url = environ.get("CACHE_REDIS_URL", "").strip()
    if not url:
        return None
    import redis

    return redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)


def publish_web_environment(
    fingerprint: str,
    environ: Mapping[str, str] | None = None,
    *,
    client_factory: Callable[[Mapping[str, str]], Any] = _redis_client,
) -> bool:
    """Record how this production web boot renders, for the worker's refresher."""

    environ = os.environ if environ is None else environ
    if not fingerprint or environ.get("DJANGO_SETTINGS_MODULE", "") != PRODUCTION_SETTINGS:
        return False
    client = client_factory(environ)
    if client is None:
        return False
    values = {key: environ.get(key, "") for key in WEB_RENDER_KEYS}
    client.set(
        web_environment_key(fingerprint, environ),
        json.dumps(values, sort_keys=True),
        ex=WEB_ENVIRONMENT_TTL_SECONDS,
    )
    return True


def published_web_environment(
    fingerprint: str,
    environ: Mapping[str, str],
    *,
    client_factory: Callable[[Mapping[str, str]], Any] = _redis_client,
) -> dict[str, str] | None:
    """The values a web boot with ``fingerprint`` published (``None`` if none)."""

    client = client_factory(environ)
    if client is None:
        return None
    raw = client.get(web_environment_key(fingerprint, environ))
    if not raw:
        return None
    values = json.loads(raw)
    if not isinstance(values, dict):
        return None
    return {key: str(values.get(key) or "") for key in WEB_RENDER_KEYS}


def child_environment(
    environ: Mapping[str, str] | None = None,
    published: Mapping[str, str] | None = None,
    fingerprint: str = "",
) -> dict[str, str]:
    """The refresher's environment: the caller's, rendering like a production web boot."""

    from core.render_fingerprint import ENVIRONMENT_VARIABLE

    env = dict(os.environ if environ is None else environ)
    env["DJANGO_SETTINGS_MODULE"] = PRODUCTION_SETTINGS
    for key, value in (published or {}).items():
        if value:
            env[key] = value
        else:
            env.pop(key, None)
    if fingerprint:
        env[ENVIRONMENT_VARIABLE] = fingerprint
    return env


def worker_environment(
    environ: Mapping[str, str] | None = None,
    *,
    compute_fingerprint: Callable[[], str] | None = None,
    client_factory: Callable[[Mapping[str, str]], Any] = _redis_client,
) -> dict[str, str] | None:
    """The worker refresher's environment, or ``None`` while no web boot published one."""

    environ = os.environ if environ is None else environ
    if compute_fingerprint is None:
        from core.render_fingerprint import render_fingerprint

        fingerprint = render_fingerprint()
    else:
        fingerprint = compute_fingerprint()
    if not fingerprint:
        return None
    published = published_web_environment(fingerprint, environ, client_factory=client_factory)
    if published is None:
        return None
    return child_environment(environ, published, fingerprint)


def supervise(
    command: list[str],
    *,
    process: str,
    logger: logging.Logger,
    environment: Callable[[], dict[str, str] | None] = child_environment,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    keep_going: Callable[[], bool] = lambda: True,
) -> None:
    """Run ``command`` and start it again whenever it exits (never raises).

    ``environment`` gives the child's environment, or ``None`` to wait.
    """

    waiting_logged = False
    while keep_going():
        try:
            env = environment()
        except Exception as error:
            env = None
            logger.warning(
                "public_page_refresh_environment_failed process=%s exception_type=%s",
                process,
                type(error).__name__,
            )
        if env is None:
            if not waiting_logged:
                logger.warning("public_page_refresh_waiting process=%s reason=no_web_env", process)
                waiting_logged = True
            sleep(RESTART_SECONDS)
            continue
        waiting_logged = False
        logger.info(
            "public_page_refresh_start process=%s release=%s",
            process,
            env.get("VERSION", ""),
        )
        try:
            completed = run(command, check=False, cwd=str(BASE_DIR), env=env)
            logger.warning(
                "public_page_refresh_exited process=%s returncode=%s",
                process,
                completed.returncode,
            )
        except Exception as error:
            logger.warning(
                "public_page_refresh_failed process=%s exception_type=%s",
                process,
                type(error).__name__,
            )
        sleep(RESTART_SECONDS)


def start(process: str, *, logger: logging.Logger) -> threading.Thread | None:
    """Start the refresher under a daemon supervisor thread if ``process`` runs it."""

    command = refresh_command(process)
    if command is None:
        return None
    environment = worker_environment if process == "worker" else child_environment
    thread = threading.Thread(
        target=supervise,
        args=(command,),
        kwargs={"process": process, "logger": logger, "environment": environment},
        name="public-page-refresh",
        daemon=True,
    )
    thread.start()
    return thread
