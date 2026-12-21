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

The sync runs on the dedicated worker (``website-production-worker``), not in
a web worker (intake cc786590: 18 syncs in three hours each held a Gunicorn
worker's thread and CPU for about a minute).  ``POST`` records a worker-only
durable job (``CONTENT_SYNC_HANDLER``); the worker picks it up on its next
poll (every 10 s) and runs :func:`run_sync`.  The workflow's polling is
unchanged: it waits for a sync log that started after ``requested_at``.

A deploy or restart can still kill a sync mid-run.  The engine only writes the
sync log's terminal status at the end, so a killed run would otherwise stay
``running`` forever and the workflow would wait out its whole budget
(2026-12-07 16:16 UTC: a ``66bab44`` prod promote replaced the web containers
two minutes into a dtc-content sync).  While a sync runs, a heartbeat thread
refreshes the source's ``sync_locked_at``; a ``running`` log whose heartbeat
has gone stale is reaped as ``failed`` with an ``interrupted:`` error and its
lock is released, so the workflow sees a terminal state and requests the sync
again.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, timedelta
from typing import Any

import jwt
import requests
from community_base.content_sync import github as engine_github
from community_base.content_sync.checkout import CheckoutError
from community_base.content_sync.models import ContentSource, SyncLog, SyncStatus
from community_base.content_sync.orchestration import sync_content_source
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from django.conf import settings
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.db.models import FilteredRelation, OuterRef, Q, Subquery
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from core.page_cache import coalesced_invalidations
from core.worker_healthcheck import touch_worker_heartbeat

logger = logging.getLogger(__name__)

GITHUB_OIDC_ISSUER = "https://token.actions.githubusercontent.com"
GITHUB_OIDC_JWKS_URL = f"{GITHUB_OIDC_ISSUER}/.well-known/jwks"
MAX_REQUEST_BYTES = 4096
CLOCK_LEEWAY_SECONDS = 30
# A running sync refreshes its lock this often ...
HEARTBEAT_SECONDS = 15
# ... and is presumed dead once neither the lock nor the log is this fresh.
STALE_AFTER_SECONDS = 90
# How long a running sync vouches for the worker's liveness file (see _heartbeat).
WORKER_LIVENESS_BUDGET_SECONDS = 600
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


#: GitHub's OIDC key set in the shared default cache (Redis in production), so
#: a restarted worker does not fetch it again (425-790 ms each, intake cc786590).
JWKS_CACHE_KEY = "content-sync-ci:github-oidc-jwks:v2"
JWKS_CACHE_SECONDS = 3600
JWKS_LOCAL_SECONDS = 60
#: An unknown key id refetches the set (GitHub rotated its keys), at most this
#: often per process, so tokens naming made-up key ids cannot make us hammer GitHub.
JWKS_REFETCH_MIN_SECONDS = 60
_last_jwks_fetch: float | None = None
_local_jwks: tuple[float, dict[str, Any]] | None = None
_jwks_lock = threading.Lock()


def _fetch_jwks() -> tuple[float, dict[str, Any]]:
    global _last_jwks_fetch
    _last_jwks_fetch = time.monotonic()
    try:
        response = requests.get(GITHUB_OIDC_JWKS_URL, timeout=10)
        response.raise_for_status()
        jwks = response.json()
    except (requests.RequestException, ValueError) as error:
        raise jwt.PyJWKClientError("GitHub OIDC key set is unavailable") from error
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        raise jwt.PyJWKClientError("GitHub OIDC key set is malformed")
    entry = (time.time() + JWKS_CACHE_SECONDS, jwks)
    cache.set(JWKS_CACHE_KEY, entry, JWKS_CACHE_SECONDS)
    return entry


def _remember_jwks(entry: tuple[float, dict[str, Any]] | None) -> dict[str, Any]:
    global _local_jwks
    if entry is None:
        return {}
    expires, jwks = entry
    remaining = expires - time.time()
    if remaining <= 0:
        return {}
    try:
        key_set = jwt.PyJWKSet.from_dict(jwks)
    except jwt.PyJWKError:
        return {}
    keys: dict[str, Any] = {}
    for key in key_set.keys:
        if key.key_id is not None:
            keys.setdefault(key.key_id, key.key)
    _local_jwks = (time.monotonic() + min(remaining, JWKS_LOCAL_SECONDS), keys)
    return keys


def _local_signing_key(kid: str):
    entry = _local_jwks
    if entry is not None and time.monotonic() < entry[0]:
        return entry[1].get(kid)
    return None


def signing_key(token: str):
    """Use a parsed local key, consulting the shared set on expiry or rotation."""

    kid = jwt.get_unverified_header(token).get("kid")
    if not isinstance(kid, str) or not kid:
        raise jwt.InvalidTokenError("token names no signing key")
    key = _local_signing_key(kid)
    if key is not None:
        return key
    with _jwks_lock:
        key = _local_signing_key(kid)
        if key is not None:
            return key
        cached = cache.get(JWKS_CACHE_KEY)
        key = _remember_jwks(cached).get(kid)
        if key is not None:
            return key
        last_fetch = _last_jwks_fetch
        if (
            cached is None
            or last_fetch is None
            or (time.monotonic() - last_fetch >= JWKS_REFETCH_MIN_SECONDS)
        ):
            key = _remember_jwks(_fetch_jwks()).get(kid)
            if key is not None:
                return key
    raise jwt.PyJWKClientError("unknown signing key id")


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


def _source_with_latest(slug: str) -> dict[str, Any] | None:
    """Read the status and newest log together, without loading job details or secrets."""

    latest_id = (
        SyncLog.objects.filter(source_id=OuterRef("pk")).order_by("-started_at").values("pk")[:1]
    )
    return (
        ContentSource.objects.filter(slug=slug)
        .annotate(
            latest=FilteredRelation("sync_logs", condition=Q(sync_logs__pk=Subquery(latest_id)))
        )
        .values(
            "pk",
            "slug",
            "repo_name",
            "is_enabled",
            "last_sync_status",
            "last_synced_commit",
            "last_synced_at",
            "sync_locked_at",
            "latest__status",
            "latest__commit_sha",
            "latest__started_at",
            "latest__finished_at",
            "latest__items_created",
            "latest__items_updated",
            "latest__items_unchanged",
            "latest__items_deleted",
            "latest__errors",
            "latest__warnings",
        )
        .first()
    )


def _state(source: dict[str, Any]) -> dict[str, Any]:
    return {
        "source": source["slug"],
        "repository": source["repo_name"],
        "enabled": source["is_enabled"],
        "last_sync_status": source["last_sync_status"] or None,
        "last_synced_commit": source["last_synced_commit"] or None,
        "last_synced_at": _iso(source["last_synced_at"]),
        "latest_sync": None
        if source["latest__status"] is None
        else {
            "status": source["latest__status"],
            "commit": source["latest__commit_sha"] or None,
            "started_at": _iso(source["latest__started_at"]),
            "finished_at": _iso(source["latest__finished_at"]),
            "created": source["latest__items_created"],
            "updated": source["latest__items_updated"],
            "unchanged": source["latest__items_unchanged"],
            "deleted": source["latest__items_deleted"],
            "errors": list(source["latest__errors"] or [])[:20],
            "warnings": list(source["latest__warnings"] or [])[:20],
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


def _may_be_interrupted(source: dict[str, Any]) -> bool:
    """Whether the read shows a ``running`` latest log that no live process owns.

    The status poll reads the standby.  While a sync runs, its heartbeat
    refreshes ``sync_locked_at`` every ``HEARTBEAT_SECONDS``; a lock fresher
    than ``STALE_AFTER_SECONDS`` on the standby is at least that fresh on the
    primary (the heartbeat only moves forward, and the lock is released only
    after the terminal status is written), so the run is alive and the poll
    answers from the standby alone.  Only a missing or stale lock goes on to
    :func:`reap_interrupted_sync`, whose compare-and-swap on the primary
    decides.  A lagging standby can only make a lock look older, never
    fresher, so it can cost a primary check but never hide an orphan.

    dtc-content syncs run ~160 s at p50 and the workflow polls every 10 s, so
    before this check every poll past 90 s sent a no-op UPDATE, a re-read and
    a WAL-position lookup to the primary (3.4 SQL, 1.8 primary per poll in
    prod), and the UPDATE could queue behind the sync's own row lock.
    """

    started_at = source["latest__started_at"]
    if (
        source["latest__status"] != SyncStatus.RUNNING
        or started_at is None
        or started_at >= timezone.now() - timedelta(seconds=STALE_AFTER_SECONDS)
    ):
        return False
    locked_at = source["sync_locked_at"]
    return locked_at is None or locked_at < timezone.now() - timedelta(seconds=STALE_AFTER_SECONDS)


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
    source = _source_with_latest(slug)
    if source is None:
        return _error("source_not_found", 404)
    if _may_be_interrupted(source) and reap_interrupted_sync(source["pk"]):
        # Re-read after the reap so the source and log report the same outcome.
        source = _source_with_latest(slug)
        if source is None:
            return _error("source_not_found", 404)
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
    start_sync(source["pk"], force, commit)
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


CONTENT_SYNC_HANDLER = "content_sync.ci.run"


def start_sync(source_id, force: bool, commit: str | None = None) -> bool:
    """Queue the sync for the worker; the request answers 202 at once.

    A full sync takes about a minute, longer than the CDN in front of the site
    waits for an origin response, so the request only queues it; the workflow
    polls ``GET`` for the resulting sync log.  ``available_at`` lies two
    seconds ahead so ``dispatch_after_commit`` records the intent without
    submitting it to Relay (which would run it on Gunicorn through
    ``internal/jobs/run``); the worker claims it on its next poll.  Every
    request gets its own job: the workflow waits for a log started after its
    own ``requested_at``.
    """

    payload: dict[str, object] = {
        "source_id": str(source_id),
        "force": bool(force),
        "commit": commit or "",
    }
    with transaction.atomic():
        _, created = dispatch_after_commit(
            CONTENT_SYNC_HANDLER,
            f"content-sync-ci:{source_id}:{uuid.uuid4().hex}",
            payload,
            max_attempts=1,
            available_at=timezone.now() + timedelta(seconds=2),
        )
    return created


@register_handler(CONTENT_SYNC_HANDLER)
def run_sync_job(context: JobContext, payload: JobPayload) -> None:
    """Worker side of :func:`start_sync`."""

    del context
    commit = payload.get("commit")
    run_sync(
        str(payload["source_id"]),
        bool(payload.get("force")),
        commit if isinstance(commit, str) and commit else None,
    )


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
    """Keep the source lock, and the worker's liveness file, fresh while this sync runs.

    The sync runs inline in ``jobs_worker``'s single loop, which touches
    ``/tmp/jobs-worker.heartbeat`` once per tick; the production monitor calls
    a heartbeat older than 90 s a stalled worker.  A dtc-content sync takes
    about 160 s at p50, so without this every long sync paged as a worker
    outage (intake 87c0ab49: a 98 s sync at 2026-12-21 09:55 UTC).  The worker
    heartbeat is only kept fresh for ``WORKER_LIVENESS_BUDGET_SECONDS``: a sync
    hung past that still lets the file go stale and the monitor alert.
    """

    liveness_deadline = time.monotonic() + WORKER_LIVENESS_BUDGET_SECONDS
    try:
        while not stop.wait(HEARTBEAT_SECONDS):
            try:
                ContentSource.objects.filter(pk=source_id, sync_locked_at__isnull=False).update(
                    sync_locked_at=timezone.now()
                )
            except Exception:
                logger.warning("content sync CI trigger: heartbeat failed", exc_info=True)
            if time.monotonic() < liveness_deadline:
                try:
                    touch_worker_heartbeat()
                except OSError:
                    logger.warning("content sync CI trigger: worker heartbeat touch failed")
    finally:
        connection.close()


def _alert_failed_sync(log: SyncLog) -> None:
    """Make a failed sync loud: an error log line and an ops-alert mail.

    The sync log's errors (for a GitHub refusal: status, rate limit or
    credential reason, quota and reset time) stay on the log, readable through
    the workflow's state GET; the mail names only the log id.
    """

    from core.operator_alerts import notify_operator_alert, safe_error_fields

    logger.error(
        "content_sync_failed source=%s sync_log_id=%s errors=%s",
        log.source.slug,
        log.pk,
        json.dumps(log.errors, default=str)[:1000],
    )
    try:
        notify_operator_alert("content_sync_failed", {"sync_log_id": log.pk})
    except Exception as error:
        logger.warning("content_sync_failed alert not queued", extra=safe_error_fields(error))


def run_sync(source_id, force: bool, commit: str | None = None) -> None:
    """Run one sync with its heartbeat; never raises (the workflow re-requests)."""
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
                # One page-cache bump per family per sync, not one per
                # changed row (intake 78b03d11).
                with pinned_commit(source.repo_name, commit), coalesced_invalidations():
                    log = sync_content_source(source, force=force)
            finally:
                stop.set()
                beat.join(timeout=HEARTBEAT_SECONDS)
            if log.status == SyncStatus.FAILED:
                _alert_failed_sync(log)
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
