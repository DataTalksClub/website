"""CI-triggered editorial content sync, authenticated by GitHub Actions OIDC.

`.github/workflows/content-sync.yml` in this repository is the only caller.  It
requests a short-lived GitHub Actions OIDC token for the audience in
``CONTENT_SYNC_CI["audience"]`` and presents it as a bearer token.  The token is
verified against GitHub's published signing keys and must name this repository
(by immutable id as well as by name), the content-sync workflow file on the
default branch, and an allowed trigger.  Nothing is shared between GitHub and
production: there is no static secret to store, rotate or leak.

``GET`` reports the source's sync state and its latest sync log, so the
workflow can skip a run when the source repository's HEAD is already
synchronised and can wait for the outcome of a run it started.  ``POST`` starts
``community_base.content_sync``'s ``sync_content_source`` for one declared
source and answers 202 at once.  The engine's per-source lock keeps concurrent
runs from overlapping.

The sync runs in a thread of the serving web process, so a rolling deploy or
restart can kill it mid-run (Gunicorn's 30 s graceful timeout is shorter than a
sync).  The engine only writes the sync log's terminal status at the end, so a
killed run would otherwise stay ``running`` forever and the workflow would wait
out its whole budget (2026-12-07 16:16 UTC: a ``66bab44`` prod promote replaced
the web containers two minutes into a dtc-content sync).  While a sync started
here runs, a heartbeat thread refreshes the source's ``sync_locked_at``; a
``running`` log whose heartbeat has gone stale is reaped as ``failed`` with an
``interrupted:`` error and its lock is released, so the workflow sees a terminal
state and requests the sync again.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, timedelta
from functools import lru_cache
from typing import Any

import jwt
import requests
from community_base.content_sync import github as engine_github
from community_base.content_sync.checkout import CheckoutError
from community_base.content_sync.models import ContentSource, SyncLog, SyncStatus
from community_base.content_sync.orchestration import sync_content_source
from django.conf import settings
from django.db import connection, connections, transaction
from django.db.models import Q
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

logger = logging.getLogger(__name__)

GITHUB_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_JWKS_URL = f"{GITHUB_OIDC_ISSUER}/.well-known/jwks"
MAX_REQUEST_BYTES = 4096
CLOCK_LEEWAY_SECONDS = 30
# A running sync refreshes its lock this often ...
HEARTBEAT_SECONDS = 15
# ... and is presumed dead once neither the lock nor the log is this fresh.
STALE_AFTER_SECONDS = 90
# Prefix the workflow matches to re-request a sync instead of failing.
INTERRUPTED_ERROR = (
    "interrupted: the process running this sync stopped before it finished "
    "(deploy or restart); the sync must be requested again"
)


COMMIT_PATTERN = re.compile(r"^[0-9a-f]{40}$")
CODELOAD_URL = "https://codeload.github.com"
# One monotonic budget for the whole archive download, on top of the
# per-read socket timeout, so a dribbling stream cannot hold the sync.
ARCHIVE_FETCH_BUDGET_SECONDS = 300

_pinned = threading.local()


class PinnedCommitGitHubClient(engine_github.GitHubClient):
    """The engine's GitHub client, minus REST API calls for a CI-posted commit.

    While :func:`pinned_commit` is active in the calling thread for a
    repository, ``resolve_commit`` returns the posted commit and
    ``download_archive`` streams that commit's tarball from codeload, so the
    sync spends nothing from the anonymous REST budget.  Every other call is the
    engine's.  :class:`ContentSyncConfig.ready` installs this class as the
    engine module's ``GitHubClient``, which ``sync_content_source`` looks up at
    call time.
    """

    @staticmethod
    def _pin(repo_name):
        return getattr(_pinned, "commits", {}).get(repo_name)

    def resolve_commit(self, repo_name, ref="HEAD", *, private=False):
        pinned = self._pin(repo_name)
        if pinned is None or ref != "HEAD" or private:
            return super().resolve_commit(repo_name, ref, private=private)
        self._validate_repository(repo_name)
        return pinned

    def download_archive(self, repo_name, commit_sha, destination, *, private=False):
        if private or self._pin(repo_name) != commit_sha:
            return super().download_archive(repo_name, commit_sha, destination, private=private)
        self._validate_repository(repo_name)
        deadline = time.monotonic() + ARCHIVE_FETCH_BUDGET_SECONDS
        try:
            response = self.session.request(
                "GET",
                f"{CODELOAD_URL}/{repo_name}/tar.gz/{commit_sha}",
                timeout=self.timeout,
                stream=True,
            )
        except requests.RequestException:
            raise engine_github.GitHubClientError("GitHub archive request failed") from None
        try:
            if not 200 <= response.status_code < 300:
                raise engine_github.GitHubClientError(
                    f"GitHub archive request failed with status {response.status_code}"
                )
            size = 0
            with open(destination, "wb") as output:
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if time.monotonic() > deadline:
                        raise engine_github.GitHubClientError(
                            "GitHub archive download exceeded its time budget"
                        )
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > self.max_archive_bytes:
                        raise CheckoutError("GitHub archive exceeds configured size limit")
                    output.write(chunk)
        except requests.RequestException:
            raise engine_github.GitHubClientError("GitHub archive download failed") from None
        finally:
            response.close()


@contextmanager
def pinned_commit(repo_name: str, commit_sha: str | None) -> Iterator[None]:
    """Pin ``repo_name``'s HEAD to ``commit_sha`` for syncs in this thread."""

    if not commit_sha:
        yield
        return
    commits = getattr(_pinned, "commits", None)
    if commits is None:
        commits = _pinned.commits = {}
    commits[repo_name] = commit_sha
    try:
        yield
    finally:
        commits.pop(repo_name, None)


def install_pinned_commit_client() -> None:
    engine_github.GitHubClient = PinnedCommitGitHubClient


class CITokenError(Exception):
    """The bearer token is absent, invalid, or not from the allowed workflow."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _config() -> dict[str, Any]:
    return settings.CONTENT_SYNC_CI


@lru_cache(maxsize=1)
def _jwks_client() -> jwt.PyJWKClient:
    # PyJWKClient caches the key set and refetches it when an unknown key id
    # appears, so GitHub's key rotation needs no deploy.
    return jwt.PyJWKClient(GITHUB_OIDC_JWKS_URL, cache_keys=True, lifespan=3600, timeout=10)


def signing_key(token: str):
    return _jwks_client().get_signing_key_from_jwt(token).key


def verify_token(token: str) -> dict[str, Any]:
    """Return the verified claims of a GitHub Actions OIDC token, or raise."""

    config = _config()
    try:
        claims = jwt.decode(
            token,
            signing_key(token),
            algorithms=["RS256"],
            audience=config["audience"],
            issuer=GITHUB_OIDC_ISSUER,
            leeway=CLOCK_LEEWAY_SECONDS,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except jwt.PyJWKClientError as error:
        raise CITokenError("signing_key_unavailable") from error
    except jwt.InvalidTokenError as error:
        raise CITokenError("invalid_token") from error

    repository = config["repository"]
    expected = {
        "repository": repository,
        "repository_id": str(config["repository_id"]),
        "ref": config["ref"],
        "workflow_ref": f"{repository}/{config['workflow_path']}@{config['ref']}",
    }
    for claim, value in expected.items():
        if str(claims.get(claim, "")) != value:
            raise CITokenError(f"unexpected_{claim}")
    if claims.get("event_name") not in config["events"]:
        raise CITokenError("unexpected_event_name")
    return claims


def _bearer(request: HttpRequest) -> str:
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise CITokenError("missing_token")
    return token.strip()


def _error(code: str, status: int) -> JsonResponse:
    return JsonResponse({"error": code}, status=status)


def _iso(value) -> str | None:
    # Fixed width UTC, so the workflow can order timestamps as strings.
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ") if value else None


def _state(source: ContentSource) -> dict[str, Any]:
    latest = SyncLog.objects.filter(source=source).order_by("-started_at").first()
    return {
        "source": source.slug,
        "repository": source.repo_name,
        "enabled": source.is_enabled,
        "last_sync_status": source.last_sync_status or None,
        "last_synced_commit": source.last_synced_commit or None,
        "last_synced_at": _iso(source.last_synced_at),
        "latest_sync": None
        if latest is None
        else {
            "status": latest.status,
            "commit": latest.commit_sha or None,
            "started_at": _iso(latest.started_at),
            "finished_at": _iso(latest.finished_at),
            "created": latest.items_created,
            "updated": latest.items_updated,
            "unchanged": latest.items_unchanged,
            "deleted": latest.items_deleted,
            "errors": list(latest.errors or [])[:20],
            "warnings": list(latest.warnings or [])[:20],
        },
    }


def _request_options(request: HttpRequest) -> tuple[str, bool, str | None]:
    if request.method == "GET":
        return request.GET.get("source", ""), False, None
    if len(request.body) > MAX_REQUEST_BYTES:
        raise ValueError("payload_too_large")
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError as error:
        raise ValueError("invalid_payload") from error
    if not isinstance(payload, dict):
        raise ValueError("invalid_payload")
    force = payload.get("force", False)
    if not isinstance(force, bool):
        raise ValueError("invalid_payload")
    commit = payload.get("commit")
    if commit is not None and (not isinstance(commit, str) or not COMMIT_PATTERN.fullmatch(commit)):
        raise ValueError("invalid_payload")
    return str(payload.get("source", "")), force, commit


@csrf_exempt
def content_sync(request: HttpRequest) -> JsonResponse:
    if request.method not in {"GET", "POST"}:
        return _error("method_not_allowed", 405)
    try:
        claims = verify_token(_bearer(request))
    except CITokenError as error:
        logger.warning("content sync CI trigger refused: %s", error.code)
        return _error(error.code, 401)
    try:
        slug, force, commit = _request_options(request)
    except ValueError as error:
        return _error(str(error), 400)
    if slug not in _config()["sources"]:
        return _error("source_not_allowed", 400)
    source = ContentSource.objects.filter(slug=slug).first()
    if source is None:
        return _error("source_not_found", 404)
    # Reap before reporting, so the workflow sees a killed run as terminal.
    reap_interrupted_sync(source.pk)
    if request.method == "GET":
        return JsonResponse(_state(source))

    logger.info(
        "content sync CI trigger: source=%s force=%s commit=%s run_id=%s event=%s",
        slug,
        force,
        commit or "",
        claims.get("run_id", ""),
        claims.get("event_name", ""),
    )
    requested_at = timezone.now()
    start_sync(source.pk, force, commit)
    return JsonResponse({**_state(source), "requested_at": _iso(requested_at)}, status=202)


_source_locks_guard = threading.Lock()
_source_locks: dict[str, threading.Lock] = {}


def _source_lock(source_id: Any) -> threading.Lock:
    """Return the per-source in-process lock that serializes overlapping sync threads."""

    key = str(source_id)
    with _source_locks_guard:
        lock = _source_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _source_locks[key] = lock
        return lock


def start_sync(source_id, force: bool, commit: str | None = None) -> threading.Thread:
    """Run the sync off the request thread.

    A full sync takes about a minute, longer than the CDN in front of the site
    waits for an origin response, so the request only starts it; the workflow
    polls ``GET`` for the resulting sync log.

    The thread must be non-daemon: ``ImmutableCheckout`` stores its snapshot in
    a ``tempfile.TemporaryDirectory`` whose ``weakref.finalize`` cleanup runs in
    ``atexit``. On a graceful Gunicorn worker exit (rolling deploy ``SIGTERM``
    or ``max_requests`` recycle), Python runs ``atexit`` before killing daemon
    threads, which deletes ``/tmp/community-base-content-*`` out from under an
    in-flight sync and writes a bogus ``partial`` log. A non-daemon thread is
    joined by ``threading._shutdown()`` before ``atexit`` runs.
    """

    thread = threading.Thread(
        target=run_sync, args=(source_id, force, commit), name="content-sync-ci", daemon=False
    )
    thread.start()
    return thread


def reap_interrupted_sync(source_id) -> int:
    """Fail ``running`` logs whose process died, and release their lock.

    A sync started by :func:`run_sync` refreshes ``sync_locked_at`` every
    ``HEARTBEAT_SECONDS``.  When the lock is gone or older than
    ``STALE_AFTER_SECONDS``, no live process owns the run: the engine always
    releases the lock in ``finally`` after writing the terminal status, so a
    log still ``running`` then was cut off by a kill.  Returns the number of
    logs reaped.
    """

    now = timezone.now()
    stale_before = now - timedelta(seconds=STALE_AFTER_SECONDS)
    orphans = SyncLog.objects.filter(
        source_id=source_id, status=SyncStatus.RUNNING, started_at__lt=stale_before
    )
    if not orphans.exists():
        return 0
    with transaction.atomic():
        # Compare-and-swap on the heartbeat: a heartbeat committed after the
        # check above makes this update match no row, so a live run is kept.
        stale_lock = Q(sync_locked_at__isnull=True) | Q(sync_locked_at__lt=stale_before)
        released = ContentSource.objects.filter(stale_lock, pk=source_id).update(
            sync_locked_at=None,
            last_sync_status=SyncStatus.FAILED,
            last_sync_log=INTERRUPTED_ERROR,
            last_synced_at=now,
            updated_at=now,
        )
        if not released:
            return 0
        reaped = list(orphans.values_list("pk", flat=True))
        orphans.update(
            status=SyncStatus.FAILED, errors=[{"error": INTERRUPTED_ERROR}], finished_at=now
        )
    logger.warning(
        "content sync CI trigger: reaped interrupted sync source=%s logs=%s",
        source_id,
        ",".join(str(pk) for pk in reaped),
    )
    return len(reaped)


def _heartbeat(source_id, stop: threading.Event) -> None:
    """Keep the source lock fresh while this process's sync runs."""

    try:
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                ContentSource.objects.filter(pk=source_id, sync_locked_at__isnull=False).update(
                    sync_locked_at=timezone.now()
                )
            except Exception:
                logger.warning("content sync CI trigger: heartbeat failed", exc_info=True)
    finally:
        connection.close()


def run_sync(source_id, force: bool, commit: str | None = None) -> None:
    try:
        with _source_lock(source_id):
            reap_interrupted_sync(source_id)
            stop = threading.Event()
            beat = threading.Thread(
                target=_heartbeat,
                args=(source_id, stop),
                name="content-sync-heartbeat",
                daemon=True,
            )
            beat.start()
            try:
                source = ContentSource.objects.get(pk=source_id)
                with pinned_commit(source.repo_name, commit):
                    log = sync_content_source(source, force=force)
            finally:
                stop.set()
                beat.join(timeout=HEARTBEAT_SECONDS)
            if log.status in {SyncStatus.SUCCESS, SyncStatus.PARTIAL}:
                from content.jobs import (
                    enqueue_media_variants_pregeneration,
                    enqueue_social_images_regeneration,
                )

                enqueue_social_images_regeneration(
                    "content_sync",
                    key=f"social-images-sync:{log.pk}",
                )
                enqueue_media_variants_pregeneration(
                    "content_sync",
                    key=f"media-variants-sync:{log.pk}",
                )
    except Exception:
        logger.exception("content sync CI trigger: sync raised")
    finally:
        # Connections are per thread; this one must not outlive the thread.
        connections.close_all()
