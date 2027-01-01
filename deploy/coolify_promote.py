"""Coolify digest-bound dev deploy, certification, instant prod promote, rollback & lag check.

Implements Option (b)+(d) from ``_docs/ci-cd-release-design.md`` (AC14, AC15,
AC16, AC17, AC19):

- ``deploy-dev``: points ``website-staging`` (``wodajblzizrjunwme3ossav3``) at an
  already-built ``ghcr.io/datatalksclub/website:<version>`` image (never
  rebuilding on host), enforces forward-only ancestry on ``main`` and operator
  pins, and polls ``https://dev.datatalks.club/health/ready`` at 1s granularity.
- ``certify``: writes the immutable ``certified-release.json`` binding
  ``(version, source_sha, image_digest, image, dev_run_id, certified_at)`` once
  both ``core-backend`` and ``core-playwright`` succeed on that build.
- ``reconcile-dev``: if a push failed a core gate after landing on ``dev``,
  automatically restores ``dev`` to the newest certified green digest.
- ``promote-prod``: promotes the exact certified ``image_digest`` to Coolify
  rolling production applications ``nax9srpks6z7w1jgpebiuwuo`` (web-migrate,
  rolled first and awaited until ready) and then ``d18vjytnnuq6xyzi71ulnnhk``
  (``build_pack="dockerimage"``, zero rebuild, zero re-test, zero downtime)
  and ``website-production-worker`` (``k7iwuoavkuajhiyhrvpgovr2``), verifying digest equality on
  ``https://datatalks.club/health/ready``. Supports ``--target-version`` for
  instant rollback. With ``--scheduled`` it holds during the peak UTC hours
  (``PROD_PROMOTE_PEAK_UTC_HOURS``, default ``18-19,1-3``) and exits
  ``deferred_peak_hours``; a manual release (no ``--scheduled``) never holds.
- ``check-lag``: alerts ``dev@dtcdev.click`` if unpinned production lags the
  newest certified green release by more than ``--max-lag-minutes`` (default 45;
  production promotes on a 30-minute schedule), not counting minutes inside the
  peak UTC hours in which scheduled promotion holds on purpose.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

IMAGE_REPO = "ghcr.io/datatalksclub/website"
STAGING_UUID = "wodajblzizrjunwme3ossav3"
PROD_APP_UUIDS: tuple[str, ...] = (
    "nax9srpks6z7w1jgpebiuwuo",
    "d18vjytnnuq6xyzi71ulnnhk",
)
PROD_WORKER_SERVICE_UUID = "k7iwuoavkuajhiyhrvpgovr2"
#: Production promotes every 30 minutes (deploy-coolify-prod.yml schedule), so
#: a certified release waits up to 30 minutes plus the rollout; alert after 45.
DEFAULT_MAX_LAG_MINUTES = 45.0

#: Scheduled promotions hold during these UTC hours (prod traffic peaks at
#: 18:00-19:59 and 01:00-03:59 UTC; a rollout then pushed contabo-a load to
#: 11.9-14.5 and PgBouncer avg_qry to 31-58 ms). ``vars.PROD_PROMOTE_PEAK_UTC_HOURS``
#: overrides it; ``none`` (or an empty value) disables the hold. Manual releases
#: never hold.
PEAK_HOURS_ENV = "PROD_PROMOTE_PEAK_UTC_HOURS"
DEFAULT_PEAK_UTC_HOURS = "18-19,1-3"
_PEAK_DISABLED_VALUES = frozenset({"", "none", "off", "false"})

DEV_HEALTH_URL = "https://dev.datatalks.club/health/ready"
PROD_HEALTH_URL = "https://datatalks.club/health/ready"
#: Cloudflare in front of datatalks.club answers urllib's default
#: ``Python-urllib/x.y`` agent with 403 (error 1010, browser signature banned).
HEALTH_USER_AGENT = "dtc-coolify-promote/1.0 (+https://github.com/DataTalksClub/website)"

VERSION_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{7}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
CERTIFIED_ARTIFACT_NAME = "certified-release"
LAG_ISSUE_TITLE = "[CI] Production deploy lagging newest certified green release"


@dataclass(frozen=True)
class CertifiedRelease:
    version: str
    source_sha: str
    image_digest: str
    image: str
    dev_run_id: str
    certified_at: str

    def validate(self) -> None:
        if not SHA_RE.fullmatch(self.source_sha):
            raise ValueError(f"Invalid 40-char source_sha: {self.source_sha!r}")
        if not VERSION_RE.fullmatch(self.version) or not self.version.endswith(self.source_sha[:7]):
            raise ValueError(
                f"Version {self.version!r} must match YYYYMMDD-HHMMSS-<7sha> "
                f"for {self.source_sha[:7]}"
            )
        if not DIGEST_RE.fullmatch(self.image_digest):
            raise ValueError(f"Invalid sha256 image_digest: {self.image_digest!r}")
        expected_image = f"{IMAGE_REPO}@{self.image_digest}"
        if self.image != expected_image:
            raise ValueError(f"Image {self.image!r} must equal {expected_image!r}")
        if not self.dev_run_id.isdigit():
            raise ValueError(f"Invalid dev_run_id: {self.dev_run_id!r}")

    def to_dict(self) -> dict[str, str]:
        self.validate()
        return {
            "version": self.version,
            "source_sha": self.source_sha,
            "image_digest": self.image_digest,
            "image": self.image,
            "dev_run_id": self.dev_run_id,
            "certified_at": self.certified_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CertifiedRelease:
        rel = cls(
            version=str(data.get("version", "")),
            source_sha=str(data.get("source_sha", "")),
            image_digest=str(data.get("image_digest", "")),
            image=str(data.get("image", "")),
            dev_run_id=str(data.get("dev_run_id", "")),
            certified_at=str(data.get("certified_at", "")),
        )
        rel.validate()
        return rel


class CoolifyClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned or not token.strip():
            raise ValueError("COOLIFY_URL and COOLIFY_TOKEN are required")
        self.base_url = cleaned
        self.token = token.strip()
        self._urlopen = urlopen

    def request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        try:
            with self._urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
            raise RuntimeError(
                f"Coolify {method} {path} failed with HTTP {exc.code}: {detail}"
            ) from exc


def probe_health(
    url: str,
    *,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> tuple[int, dict[str, Any] | None]:
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "Cache-Control": "no-cache",
            "User-Agent": HEALTH_USER_AGENT,
        },
    )
    try:
        with urlopen(req, timeout=10) as resp:
            status = getattr(resp, "status", 200)
            body = json.loads(resp.read().decode("utf-8"))
            return status, body if isinstance(body, dict) else None
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (OSError, ValueError):
        return 0, None


def is_strictly_older_than_served(
    candidate_sha: str,
    served_sha: str,
    *,
    repo_root: Path | None = None,
    fetch_if_missing: bool = False,
) -> bool:
    """True when ``served_sha`` is already strictly ahead of ``candidate_sha`` in git."""

    if not served_sha or candidate_sha == served_sha or not SHA_RE.fullmatch(served_sha):
        return False
    cwd = repo_root or Path.cwd()
    has_candidate = subprocess.run(
        ["git", "cat-file", "-e", f"{candidate_sha}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if has_candidate.returncode != 0:
        return False
    has_served = subprocess.run(
        ["git", "cat-file", "-e", f"{served_sha}^{{commit}}"],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    if has_served.returncode != 0 and fetch_if_missing:
        subprocess.run(
            ["git", "fetch", "--no-tags", "origin", "refs/heads/main:refs/remotes/origin/main"],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=30,
        )
        has_served = subprocess.run(
            ["git", "cat-file", "-e", f"{served_sha}^{{commit}}"],
            cwd=cwd,
            capture_output=True,
            check=False,
        )
    if has_served.returncode != 0:
        # Fail closed against clobbering an unknown newer commit unless at origin/main.
        main_head = subprocess.run(
            ["git", "rev-parse", "refs/remotes/origin/main"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        return bool(main_head and candidate_sha != main_head)
    proc = subprocess.run(
        ["git", "merge-base", "--is-ancestor", candidate_sha, served_sha],
        cwd=cwd,
        capture_output=True,
        check=False,
    )
    return proc.returncode == 0


def verify_rolling_guard(app: dict[str, Any]) -> None:
    """Enforce zero-downtime health-gated rolling settings before mutating production."""

    settings = app.get("settings") or {}
    raw_labels = str(app.get("custom_labels") or "")
    try:
        labels = base64.b64decode(raw_labels, validate=True).decode("utf-8", errors="replace")
    except Exception:
        labels = raw_labels
    failures: list[str] = []
    if app.get("build_pack") != "dockerimage":
        failures.append(f"build_pack={app.get('build_pack')!r}")
    if app.get("ports_mappings"):
        failures.append(f"ports_mappings={app.get('ports_mappings')!r}")
    if settings.get("is_consistent_container_name_enabled"):
        failures.append("is_consistent_container_name_enabled=True")
    if settings.get("custom_internal_name"):
        failures.append(f"custom_internal_name={settings.get('custom_internal_name')!r}")
    if not app.get("health_check_enabled"):
        failures.append(f"health_check_enabled={app.get('health_check_enabled')!r}")
    if ".loadbalancer.healthcheck.path=/ready" not in labels:
        failures.append("missing_healthcheck_path_ready")
    if ".loadbalancer.healthcheck.port=8099" not in labels:
        failures.append("missing_healthcheck_port_8099")
    if "dtc.rolling-web.application=" not in labels:
        failures.append("missing_dtc_rolling_web_label")
    if "/opt/coolify-healthcheck.py" not in str(app.get("health_check_command") or ""):
        failures.append(f"health_check_command={app.get('health_check_command')!r}")
    if "/opt/rolling-launch.py" not in str(app.get("custom_docker_run_options") or ""):
        failures.append(f"custom_docker_run_options={app.get('custom_docker_run_options')!r}")
    if failures:
        raise RuntimeError(
            f"Coolify application {app.get('uuid')} failed zero-downtime rolling guard check: "
            + ", ".join(failures)
        )


# Coolify serializes deployments; a dev deploy may wait behind another one before it runs.
# Queued time is credited against the execution budget up to this cap.
DEV_QUEUE_GRACE_SECONDS = 300.0


def wait_for_health_convergence(
    *,
    health_url: str,
    expected_sha: str,
    expected_digest: str,
    client: CoolifyClient | None = None,
    deployment_uuid: str = "",
    deployment_uuids: Sequence[str] = (),
    require_deployments_finished: bool = False,
    consecutive_matches: int = 1,
    timeout_seconds: float = 180.0,
    queue_grace_seconds: float = 0.0,
    poll_interval_seconds: float = 1.0,
    probe: Callable[[str], tuple[int, dict[str, Any] | None]] = probe_health,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> tuple[float, dict[str, Any]]:
    """Poll ``/health/ready`` at 1s intervals until ``source_sha`` and ``image_digest`` match.

    ``timeout_seconds`` is the execution budget. Coolify runs deployments through one
    serialized queue, so time every watched deployment spends in ``queued`` status is
    not charged against it, up to ``queue_grace_seconds``. The hard deadline is therefore
    ``start + timeout_seconds + queue_grace_seconds`` and never moves past it. With the
    default grace of 0 the behaviour is the plain fixed deadline.
    """

    start = monotonic()
    polls = 0
    queued_seconds = 0.0
    last_tick = start
    dep_status_by_uuid: dict[str, str] = {}
    streak = 0
    watched_uuids = tuple(deployment_uuids) or ((deployment_uuid,) if deployment_uuid else ())
    finished_uuids: set[str] = set()
    last_seen = "no probe"
    while True:
        now = monotonic()
        unfinished = [u for u in watched_uuids if u not in finished_uuids]
        if unfinished and all(dep_status_by_uuid.get(u) == "queued" for u in unfinished):
            queued_seconds += now - last_tick
        last_tick = now
        deadline = start + timeout_seconds + min(queued_seconds, max(0.0, queue_grace_seconds))
        if now >= deadline:
            break
        polls += 1
        if client is not None and watched_uuids and (polls == 1 or polls % 2 == 0):
            for watched in watched_uuids:
                if watched in finished_uuids:
                    continue
                try:
                    dep = client.request("GET", f"/api/v1/deployments/{watched}")
                except RuntimeError as exc:
                    if "HTTP 404" in str(exc):
                        continue
                    raise
                dep_status = str(dep.get("status") or "")
                dep_status_by_uuid[watched] = dep_status
                if dep_status in ("failed", "cancelled", "cancelled-by-user"):
                    raise RuntimeError(
                        f"Coolify deployment {watched} ended with status={dep_status!r}"
                    )
                if dep_status == "finished":
                    finished_uuids.add(watched)
            if monotonic() >= deadline:
                # A blocking Coolify status request may itself cross the hard cap;
                # never start a readiness probe past it.
                break

        all_deployments_done = (
            not require_deployments_finished
            or client is None
            or not watched_uuids
            or len(finished_uuids) == len(watched_uuids)
        )
        status, payload = probe(health_url)
        last_seen = f"http={status}"
        if monotonic() > deadline:
            # The Coolify calls and the probe block; a readiness answer that arrives
            # after the deadline is not accepted, so the cap is real, not advisory.
            break
        if status == 200 and isinstance(payload, dict):
            last_seen += (
                f" sha={str(payload.get('source_sha') or '')[:12]}"
                f" digest={str(payload.get('image_digest') or '')[:19]}"
            )
            served_sha = str(payload.get("source_sha") or "")
            served_digest = str(payload.get("image_digest") or "")
            if served_sha == expected_sha and (
                not expected_digest or served_digest == expected_digest
            ):
                if all_deployments_done:
                    streak += 1
                    if streak >= max(1, consecutive_matches):
                        return round(monotonic() - start, 2), payload
                    sleep(0.25)
                    continue

        streak = 0
        sleep(poll_interval_seconds)

    credit = round(min(queued_seconds, max(0.0, queue_grace_seconds)), 1)
    raise TimeoutError(
        f"{health_url} did not converge to sha={expected_sha[:12]} digest={expected_digest[:19]} "
        f"within {timeout_seconds}s + {credit}s queue credit "
        f"(last served {last_seen}; unfinished Coolify deployments: "
        f"{sorted(set(watched_uuids) - finished_uuids) if require_deployments_finished else []})"
    )


def deploy_dev(
    client: CoolifyClient,
    *,
    version: str,
    source_sha: str,
    image_digest: str,
    compose_path: Path | None = None,
    pin_version: str = "",
    allow_older: bool = False,
    health_url: str = DEV_HEALTH_URL,
    # On 2026-12-15 three staging releases reached the expected digest
    # after the 600 s deadline. Allow for slow image pulls and web startup.
    timeout_seconds: float = 1200.0,
    queue_grace_seconds: float = DEV_QUEUE_GRACE_SECONDS,
    probe: Callable[[str], tuple[int, dict[str, Any] | None]] = probe_health,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    if pin_version.strip():
        return {"status": "pinned", "pin_version": pin_version.strip()}
    if not VERSION_RE.fullmatch(version) or not SHA_RE.fullmatch(source_sha):
        raise ValueError(f"Invalid version={version!r} or source_sha={source_sha!r}")
    if not DIGEST_RE.fullmatch(image_digest):
        raise ValueError(f"Invalid image_digest={image_digest!r}")

    if not allow_older:
        http_code, current = probe(health_url)
        if http_code == 200 and isinstance(current, dict):
            served_sha = str(current.get("source_sha") or "")
            if served_sha == source_sha and str(current.get("image_digest") or "") == image_digest:
                return {
                    "status": "already_serving",
                    "version": version,
                    "source_sha": source_sha,
                    "image_digest": image_digest,
                    "converged_seconds": 0.0,
                }
            if is_strictly_older_than_served(source_sha, served_sha):
                return {
                    "status": "superseded_on_dev",
                    "served_sha": served_sha,
                    "skipped_sha": source_sha,
                }

    client.request(
        "PATCH",
        f"/api/v1/applications/{STAGING_UUID}/envs/bulk",
        {
            "data": [
                {
                    "key": key,
                    "value": val,
                    "is_literal": True,
                    "is_runtime": True,
                    "is_buildtime": key in ("VERSION", "SOURCE_SHA", "IMAGE_DIGEST"),
                }
                for key, val in (
                    ("VERSION", version),
                    ("SOURCE_SHA", source_sha),
                    ("IMAGE_DIGEST", image_digest),
                    ("DEPLOY_EXPECTED_DATABASE", "website_dev"),
                    ("DEPLOY_EXPECTED_ROLE", "website_dev"),
                )
            ]
        },
    )
    client.request(
        "PATCH",
        f"/api/v1/applications/{STAGING_UUID}",
        {"git_commit_sha": source_sha},
    )

    resp = client.request("POST", f"/api/v1/deploy?uuid={STAGING_UUID}")
    deployments = resp.get("deployments") or []
    dep_uuid = next(
        (
            str(d["deployment_uuid"])
            for d in deployments
            if d.get("resource_uuid") == STAGING_UUID and d.get("deployment_uuid")
        ),
        "",
    )
    elapsed, health_payload = wait_for_health_convergence(
        health_url=health_url,
        expected_sha=source_sha,
        expected_digest=image_digest,
        client=client,
        deployment_uuid=dep_uuid,
        timeout_seconds=timeout_seconds,
        queue_grace_seconds=queue_grace_seconds,
        probe=probe,
        sleep=sleep,
        monotonic=monotonic,
    )
    return {
        "status": "deployed",
        "deployment_uuid": dep_uuid,
        "version": version,
        "source_sha": source_sha,
        "image_digest": str(health_payload.get("image_digest") or image_digest),
        "converged_seconds": elapsed,
    }


REQUIRED_CORE_GATE_JOB_NAMES = (
    "Core Static & Contract Checks",
    "Core Backend & Integration (shard 1/2)",
    "Core Backend & Integration (shard 2/2)",
    "Core PostgreSQL 16 Gate",
    "Core Playwright User Journeys",
)
DEPLOY_JOB_NAME = "Build & Deploy Dev (<=1m)"
_BUILT_PUSHED_RE = re.compile(
    r"Built & pushed [^\s:]+:(\d{8}-\d{6}-[0-9a-f]{7}) \((sha256:[0-9a-f]{64})\)"
)
_IMAGE_TAG_LINE_RE = re.compile(r"\bIMAGE_TAG:\s*(\d{8}-\d{6}-[0-9a-f]{7})\b")
_IMAGE_DIGEST_LINE_RE = re.compile(r"\bIMAGE_DIGEST:\s*(sha256:[0-9a-f]{64})\b")


def _extract_release_from_job_log(
    log_text: str,
    *,
    head_sha: str,
    run_id: str,
    certified_at: str,
) -> CertifiedRelease | None:
    """Parse (version, image_digest) from a build/deploy job log when artifact is absent."""
    version = ""
    digest = ""
    m = _BUILT_PUSHED_RE.search(log_text)
    if m:
        version, digest = m.group(1), m.group(2)
    else:
        tag_m = _IMAGE_TAG_LINE_RE.search(log_text)
        dig_m = _IMAGE_DIGEST_LINE_RE.search(log_text)
        if tag_m and dig_m:
            version, digest = tag_m.group(1), dig_m.group(1)
    if not version or not digest or not version.endswith(f"-{head_sha[:7]}"):
        return None
    rel = CertifiedRelease(
        version=version,
        source_sha=head_sha,
        image_digest=digest,
        image=f"{IMAGE_REPO}@{digest}",
        dev_run_id=run_id,
        certified_at=certified_at,
    )
    try:
        rel.validate()
    except ValueError:
        return None
    return rel


def _synthesize_green_release_from_run(
    *,
    repository: str,
    run: dict[str, Any],
    gh_runner: Callable[[list[str]], str],
) -> CertifiedRelease | None:
    """Derive a CertifiedRelease from a green main run when certified-release artifact is absent."""
    run_id = str(run.get("id") or "")
    head_sha = str(run.get("head_sha") or "")
    conclusion = str(run.get("conclusion") or "")
    if not run_id or not SHA_RE.fullmatch(head_sha) or conclusion not in ("success", "failure"):
        return None

    try:
        jobs_raw = gh_runner(["api", f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=100"])
    except (subprocess.CalledProcessError, RuntimeError):
        return None
    jobs = json.loads(jobs_raw or "{}").get("jobs") or []
    if not jobs:
        return None

    by_name = {str(j.get("name") or ""): j for j in jobs}
    if conclusion == "failure":
        # Only count a failed workflow run if every required core gate passed
        # (i.e. failure was only in dev-deploy / certify infra).
        if not all(
            (job := by_name.get(gate_name)) is not None and job.get("conclusion") == "success"
            for gate_name in REQUIRED_CORE_GATE_JOB_NAMES
        ):
            return None

    certified_at = str(
        run.get("updated_at")
        or run.get("created_at")
        or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    for candidate_name in ("Build & Deploy Dev (<=1m)", "deploy", "build-and-push"):
        job = by_name.get(candidate_name)
        if not job or not job.get("id"):
            continue
        try:
            log_text = gh_runner(["api", f"repos/{repository}/actions/jobs/{job['id']}/logs"])
        except (subprocess.CalledProcessError, RuntimeError):
            continue
        rel = _extract_release_from_job_log(
            log_text, head_sha=head_sha, run_id=run_id, certified_at=certified_at
        )
        if rel is not None:
            return rel
    return None


def fetch_certified_releases(
    repository: str,
    *,
    workflow_file: str = "deploy-coolify.yml",
    limit: int = 50,
    max_results: int | None = None,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> list[CertifiedRelease]:
    """Download ``certified-release`` records from recent green main runs."""

    def _gh(args: list[str]) -> str:
        if gh_runner is not None:
            return gh_runner(args)
        return subprocess.run(
            ["gh", *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout

    raw = _gh(
        [
            "api",
            f"repos/{repository}/actions/workflows/{workflow_file}/runs?branch=main&status=completed&per_page={limit}",
        ]
    )
    runs = json.loads(raw or "{}").get("workflow_runs") or []
    certified: list[CertifiedRelease] = []
    for run in runs:
        conclusion = str(run.get("conclusion") or "")
        if conclusion not in ("success", "failure"):
            continue
        run_id = str(run.get("id") or "")
        head_sha = str(run.get("head_sha") or "")
        if not run_id:
            continue
        if conclusion == "success":
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    _gh(
                        [
                            "run",
                            "download",
                            run_id,
                            "--repo",
                            repository,
                            "-n",
                            CERTIFIED_ARTIFACT_NAME,
                            "-D",
                            tmp,
                        ]
                    )
                except (subprocess.CalledProcessError, RuntimeError):
                    pass
                else:
                    record_file = Path(tmp) / "certified-release.json"
                    if record_file.is_file():
                        try:
                            rel = CertifiedRelease.from_dict(
                                json.loads(record_file.read_text(encoding="utf-8"))
                            )
                        except (ValueError, KeyError):
                            pass
                        else:
                            if rel.source_sha == head_sha and rel.dev_run_id == run_id:
                                certified.append(rel)
                                if max_results is not None and len(certified) >= max_results:
                                    break
                                continue

        synthesized = _synthesize_green_release_from_run(
            repository=repository, run=run, gh_runner=_gh
        )
        if synthesized is not None:
            certified.append(synthesized)
            if max_results is not None and len(certified) >= max_results:
                break
    return certified


def select_release_for_promotion(
    certified: Sequence[CertifiedRelease],
    *,
    target_version: str = "",
) -> CertifiedRelease:
    if not certified:
        raise RuntimeError("No certified green release found on main to promote")
    wanted = target_version.strip()
    if not wanted:
        return certified[0]
    for rel in certified:
        if rel.version == wanted or rel.source_sha == wanted or rel.source_sha.startswith(wanted):
            return rel
    raise RuntimeError(f"Requested release {wanted!r} is not among certified green main releases")


def verify_tag_digest_locally_if_available(version: str, expected_digest: str) -> None:
    """When running on the Contabo builder host, verify tag->digest cryptographically."""

    image_ref = f"{IMAGE_REPO}:{version}"
    proc = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_ref],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    try:
        digests = json.loads(proc.stdout)
    except ValueError:
        return
    if isinstance(digests, list) and digests:
        expected_entry = f"{IMAGE_REPO}@{expected_digest}"
        if expected_entry not in digests:
            raise RuntimeError(
                f"Tag {image_ref} RepoDigests {digests!r} do not match certified {expected_entry!r}"
            )


COOLIFY_SKIPPED_DEPLOY_MESSAGE = "already queued"


def resolve_triggered_deployments(
    client: CoolifyClient, app_uuid: str, deploy_response: dict[str, Any]
) -> list[str]:
    """Return the Coolify deployment uuid(s) that will actually roll ``app_uuid``.

    Coolify 4.4.7 deduplicates ``POST /api/v1/deploy`` while a deployment of the
    same application/commit is queued or in progress (for example one started a
    moment earlier by the Hetzner ``coolify-rolling-web`` follower). It then
    answers ``Deployment already queued for this commit.`` but still returns the
    freshly generated uuid it never stored, so polling that uuid 404s forever.
    Watch the in-flight deployment(s) for the application instead.
    """

    entries = [
        d for d in (deploy_response.get("deployments") or []) if d.get("resource_uuid") == app_uuid
    ]
    skipped = any(
        COOLIFY_SKIPPED_DEPLOY_MESSAGE in str(d.get("message") or "").lower() for d in entries
    )
    if not skipped:
        return [str(d["deployment_uuid"]) for d in entries if d.get("deployment_uuid")][:1]
    listing = client.request("GET", f"/api/v1/deployments/applications/{app_uuid}")
    rows = listing.get("deployments", []) if isinstance(listing, dict) else listing
    return [
        str(row["deployment_uuid"])
        for row in rows or []
        if row.get("status") in ("queued", "in_progress") and row.get("deployment_uuid")
    ]


def _restart_worker(
    client: CoolifyClient, release: CertifiedRelease, worker_service_uuid: str
) -> None:
    """Keep the production background worker on the exact same immutable GHCR release digest."""

    if not worker_service_uuid:
        return
    svc = client.request("GET", f"/api/v1/services/{worker_service_uuid}")
    raw_compose = str(svc.get("docker_compose_raw") or "")
    if not raw_compose:
        return
    pinned_worker_image = f"{IMAGE_REPO}:{release.version}@{release.image_digest}"
    updated_compose = re.sub(
        r"(^\s*image:\s*)\S+",
        rf"\1{pinned_worker_image}",
        raw_compose,
        count=1,
        flags=re.MULTILINE,
    )
    updated_compose = re.sub(
        r"(^\s*pull_policy:\s*)never\b",
        r"\1if_not_present",
        updated_compose,
        flags=re.MULTILINE,
    )
    if updated_compose != raw_compose:
        encoded = base64.b64encode(updated_compose.encode("utf-8")).decode("ascii")
        client.request(
            "PATCH",
            f"/api/v1/services/{worker_service_uuid}",
            {"docker_compose_raw": encoded},
        )
        client.request("POST", f"/api/v1/services/{worker_service_uuid}/restart")


def promote_prod(
    client: CoolifyClient,
    release: CertifiedRelease,
    *,
    pin_version: str = "",
    ignore_pin: bool = False,
    allow_older: bool = False,
    verify_local_digest: bool = False,
    prod_uuids: Sequence[str] = PROD_APP_UUIDS,
    worker_service_uuid: str = PROD_WORKER_SERVICE_UUID,
    health_url: str = PROD_HEALTH_URL,
    # Coolify recorded 328 s and 576 s to finish the migrating replica in
    # runs 48977260530 and 48977841937. Public readiness can match earlier
    # while Coolify is still checking the new container or draining the old one.
    timeout_seconds: float = 900.0,
    probe: Callable[[str], tuple[int, dict[str, Any] | None]] = probe_health,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    release.validate()
    if pin_version.strip() and not ignore_pin and pin_version.strip() != release.version:
        return {
            "status": "pinned",
            "pin_version": pin_version.strip(),
            "skipped_version": release.version,
        }

    if verify_local_digest:
        verify_tag_digest_locally_if_available(release.version, release.image_digest)

    if not allow_older:
        code, current = probe(health_url)
        if code == 200 and isinstance(current, dict):
            current_sha = str(current.get("source_sha") or "")
            current_digest = str(current.get("image_digest") or "")
            if current_sha == release.source_sha and current_digest == release.image_digest:
                # Confirm across 3 more samples so both load-balanced replicas agree.
                if all(
                    (res := probe(health_url))[0] == 200
                    and isinstance(res[1], dict)
                    and res[1].get("source_sha") == release.source_sha
                    and res[1].get("image_digest") == release.image_digest
                    for _ in range(3)
                ):
                    return {
                        "status": "already_serving",
                        "version": release.version,
                        "source_sha": release.source_sha,
                        "dev_image_digest": release.image_digest,
                        "prod_image_digest": release.image_digest,
                        "digest_equal": True,
                        "deployment_uuids": [],
                        "promote_seconds": 0.0,
                    }
            elif is_strictly_older_than_served(release.source_sha, current_sha):
                return {
                    "status": "superseded_on_prod",
                    "served_sha": current_sha,
                    "skipped_sha": release.source_sha,
                }

    t0 = monotonic()
    # Check every application before the first write, so a guard failure on B
    # never leaves A half-promoted.
    for app_uuid in prod_uuids:
        verify_rolling_guard(client.request("GET", f"/api/v1/applications/{app_uuid}"))

    def _roll(idx: int, app_uuid: str) -> list[str]:
        rolling_cmd = '["web-migrate"]' if idx == 0 else '["web"]'
        client.request(
            "PATCH",
            f"/api/v1/applications/{app_uuid}/envs/bulk",
            {
                "data": [
                    {
                        "key": key,
                        "value": val,
                        "is_literal": True,
                        "is_runtime": True,
                        "is_buildtime": False,
                    }
                    for key, val in (
                        ("VERSION", release.version),
                        ("SOURCE_SHA", release.source_sha),
                        ("IMAGE_DIGEST", release.image_digest),
                        ("ROLLING_ORIGINAL_COMMAND", rolling_cmd),
                    )
                ]
            },
        )
        patch_payload: dict[str, Any] = {
            "docker_registry_image_name": IMAGE_REPO,
            "docker_registry_image_tag": release.version,
        }
        client.request("PATCH", f"/api/v1/applications/{app_uuid}", patch_payload)
        resp = client.request("POST", f"/api/v1/deploy?uuid={app_uuid}")
        triggered = resolve_triggered_deployments(client, app_uuid, resp)
        if not triggered:
            raise RuntimeError(f"Coolify returned no trackable deployment for {app_uuid}")
        return triggered

    # The first application runs web-migrate (web_bootstrap + migrations); the
    # others run plain web and stay not-ready until the release's migrations
    # are applied.  Roll the migrating replica alone and wait until its
    # rollout finished (Coolify finishes it once the new container passed its
    # health check) and production served the release from it, then roll the
    # rest.  Started together, a B container booted before A migrated and
    # answered 503 on /health/ready for up to 22 minutes (9 Dec 2026, intake
    # 0f5c8c4d).
    deployment_uuids: list[str] = []
    migrating_ready_seconds = 0.0
    for idx, app_uuid in enumerate(prod_uuids):
        triggered = _roll(idx, app_uuid)
        deployment_uuids.extend(triggered)
        if idx == 0 and len(prod_uuids) > 1:
            migrating_ready_seconds, _payload = wait_for_health_convergence(
                health_url=health_url,
                expected_sha=release.source_sha,
                expected_digest=release.image_digest,
                client=client,
                deployment_uuids=triggered,
                require_deployments_finished=True,
                consecutive_matches=1,
                timeout_seconds=timeout_seconds,
                probe=probe,
                sleep=sleep,
                monotonic=monotonic,
            )
            _restart_worker(client, release, worker_service_uuid)

    if len(prod_uuids) <= 1:
        _restart_worker(client, release, worker_service_uuid)

    _wait_s, prod_health = wait_for_health_convergence(
        health_url=health_url,
        expected_sha=release.source_sha,
        expected_digest=release.image_digest,
        client=client,
        deployment_uuids=deployment_uuids,
        require_deployments_finished=True,
        consecutive_matches=4,
        timeout_seconds=timeout_seconds,
        probe=probe,
        sleep=sleep,
        monotonic=monotonic,
    )
    total_s = round(monotonic() - t0, 2)
    prod_digest = str(prod_health.get("image_digest") or "")
    if prod_digest != release.image_digest:
        raise RuntimeError(
            f"Digest mismatch after promote: expected {release.image_digest}, got {prod_digest}"
        )
    return {
        "status": "promoted",
        "version": release.version,
        "source_sha": release.source_sha,
        "dev_image_digest": release.image_digest,
        "prod_image_digest": prod_digest,
        "digest_equal": prod_digest == release.image_digest,
        "deployment_uuids": deployment_uuids,
        "migrating_ready_seconds": migrating_ready_seconds,
        "promote_seconds": total_s,
    }


def main_head_supersedes(source_sha: str, *, main_head: str, head_has_deploy_run: bool) -> bool:
    """True when a staging deploy run for ``source_sha`` should end without building.

    A newer commit is the head of ``main`` and has its own deploy run, which
    will build, deploy and certify it.  Without that run (for example a head
    commit that only touched paths the deploy workflow ignores) the older
    commit still deploys, so staging and certification never stall.
    """

    return bool(
        SHA_RE.fullmatch(main_head or "") and main_head != source_sha and head_has_deploy_run
    )


def _main_head_from_origin(cwd: Path | None = None) -> str:
    proc = subprocess.run(
        ["git", "ls-remote", "origin", "refs/heads/main"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    head = proc.stdout.split("\t", 1)[0].strip() if proc.returncode == 0 else ""
    return head if SHA_RE.fullmatch(head) else ""


def _sha_has_deploy_run(
    repository: str,
    sha: str,
    *,
    workflow_file: str = "deploy-coolify.yml",
    gh_runner: Callable[[list[str]], str] | None = None,
) -> bool:
    args = [
        "api",
        f"repos/{repository}/actions/workflows/{workflow_file}/runs?head_sha={sha}&per_page=1",
    ]
    try:
        if gh_runner is not None:
            raw = gh_runner(args)
        else:
            raw = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
        return int(json.loads(raw or "{}").get("total_count") or 0) > 0
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, OSError):
        # Unknown: deploy rather than risk a commit nobody builds.
        return False


def _head_runs(
    repository: str,
    sha: str,
    *,
    workflow_file: str = "deploy-coolify.yml",
    completed_only: bool = False,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> list[dict[str, Any]]:
    """Newest-first workflow runs for one head SHA (empty on any API error)."""
    status = "&status=completed" if completed_only else ""
    args = [
        "api",
        f"repos/{repository}/actions/workflows/{workflow_file}/runs"
        f"?head_sha={sha}{status}&per_page=10",
    ]
    try:
        if gh_runner is not None:
            raw = gh_runner(args)
        else:
            raw = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
        runs = json.loads(raw or "{}").get("workflow_runs") or []
        return [r for r in runs if isinstance(r, dict)]
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return []


def _live_head_run_exists(
    repository: str,
    sha: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> bool:
    """True when a queued/in-progress run for ``sha`` will still handle the head.

    A skip based on a merely *completed* head run starves certification under
    a push storm (09:11-11:00 UTC 2026-12-12): every queued run skips because
    the head "has a run", the live ones get cancelled, and nobody ever builds
    the head. Only a live run justifies skipping.
    """
    return any(
        str(r.get("status") or "") in ("queued", "in_progress", "waiting", "pending")
        for r in _head_runs(repository, sha, gh_runner=gh_runner)
    )


def _run_has_certified_artifact(
    repository: str,
    run_id: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> bool:
    args = ["api", f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=30"]
    try:
        if gh_runner is not None:
            raw = gh_runner(args)
        else:
            raw = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
        artifacts = json.loads(raw or "{}").get("artifacts") or []
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return False
    return any(
        isinstance(a, dict)
        and not a.get("expired", False)
        and a.get("name") == CERTIFIED_ARTIFACT_NAME
        for a in artifacts
    )


def _head_is_certified(
    repository: str,
    sha: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> bool:
    """True when the head's newest completed run provably certified (artifact present)."""
    for run in _head_runs(repository, sha, completed_only=True, gh_runner=gh_runner):
        if str(run.get("conclusion") or "") != "success":
            continue
        run_id = str(run.get("id") or "")
        if run_id and _run_has_certified_artifact(repository, run_id, gh_runner=gh_runner):
            return True
        # Newest completed run did not certify; older ones are moot.
        return False
    return False


def _run_jobs_by_name(
    repository: str,
    run_id: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, dict[str, Any]]:
    args = ["api", f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=30"]
    try:
        if gh_runner is not None:
            raw = gh_runner(args)
        else:
            raw = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
        jobs = json.loads(raw or "{}").get("jobs") or []
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return {}
    return {str(j.get("name") or ""): j for j in jobs if isinstance(j, dict)}


def _run_build_release(
    repository: str,
    run: dict[str, Any],
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> CertifiedRelease | None:
    """Rebuild the (version, sha, digest) record from a run's build log, if it built."""
    run_id = str(run.get("id") or "")
    head_sha = str(run.get("head_sha") or "")
    if not run_id or not SHA_RE.fullmatch(head_sha):
        return None
    jobs = _run_jobs_by_name(repository, run_id, gh_runner=gh_runner)
    job = jobs.get(DEPLOY_JOB_NAME)
    if not isinstance(job, dict) or not job.get("id"):
        return None
    args = ["api", f"repos/{repository}/actions/jobs/{job['id']}/logs"]
    try:
        if gh_runner is not None:
            log_text = gh_runner(args)
        else:
            log_text = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return None
    return _extract_release_from_job_log(
        log_text,
        head_sha=head_sha,
        run_id=run_id,
        certified_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


def _candidate_ahead_of_certified(
    candidate_sha: str,
    candidate_created_at: str,
    newest_green: CertifiedRelease | None,
) -> bool:
    """True when adopting ``candidate_sha`` cannot regress the certified line."""
    if newest_green is None:
        return True
    if candidate_sha == newest_green.source_sha:
        return False
    if is_strictly_older_than_served(newest_green.source_sha, candidate_sha):
        return True
    # Ancestry unknown (shallow checkout): fall back to build timestamps so an
    # old orphan can never leapfrog a newer certification.
    try:
        built = datetime.fromisoformat(candidate_created_at.replace("Z", "+00:00"))
        certified_dt = datetime.fromisoformat(newest_green.certified_at.replace("Z", "+00:00"))
    except ValueError:
        return False
    return built > certified_dt and not is_strictly_older_than_served(
        candidate_sha, newest_green.source_sha
    )


def adopt_newest_built_head(
    repository: str,
    *,
    max_candidates: int = 10,
    out_path: str = "",
    gh_runner: Callable[[list[str]], str] | None = None,
    probe: Callable[[str], tuple[int, dict[str, Any] | None]] = probe_health,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Certify the newest built+gate-green+dev-serving head when this run built nothing.

    Under a push storm with cancellations, the head's own run can build and
    even roll dev, then die before certifying (cancelled certify job): dev
    serves a release nobody certified and prod starves. The next run's
    certify-release adopts that orphan instead of certifying nothing: the
    candidate must have all core gates green, its image must be served by dev
    *right now* (exact sha+digest), and it must not regress the certified
    line. Never fails: returns ``adopted: False`` when nothing qualifies.
    """
    try:
        certified = fetch_certified_releases(repository, max_results=1, gh_runner=gh_runner)
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return {"adopted": False, "reason": "runs_unavailable"}
    newest_green = certified[0] if certified else None
    current_time = now or datetime.now(UTC)

    args = [
        "api",
        f"repos/{repository}/actions/workflows/deploy-coolify.yml/runs"
        "?branch=main&status=completed&per_page=20",
    ]
    try:
        if gh_runner is not None:
            raw = gh_runner(args)
        else:
            raw = subprocess.run(
                ["gh", *args], check=True, capture_output=True, text=True, timeout=30
            ).stdout
        runs = json.loads(raw or "{}").get("workflow_runs") or []
    except (
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        ValueError,
        OSError,
        RuntimeError,
    ):
        return {"adopted": False, "reason": "runs_unavailable"}

    for run in [r for r in runs if isinstance(r, dict)][:max_candidates]:
        head_sha = str(run.get("head_sha") or "")
        run_id = str(run.get("id") or "")
        if not SHA_RE.fullmatch(head_sha) or not run_id:
            continue
        if newest_green is not None and head_sha == newest_green.source_sha:
            continue
        jobs = _run_jobs_by_name(repository, run_id, gh_runner=gh_runner)
        gate_names = (
            DEPLOY_JOB_NAME,
            *REQUIRED_CORE_GATE_JOB_NAMES,
        )
        gate = {name: jobs.get(name) for name in gate_names}
        # The deploy job may read success-after-timeout or even failure: the
        # ground truth is dev serving the digest now, not the job conclusion.
        # Core gates must all be green; the certify job itself is what died.
        if any(
            not isinstance(job, dict) or job.get("conclusion") != "success"
            for name, job in gate.items()
            if name != DEPLOY_JOB_NAME
        ):
            continue
        deploy_job = gate[DEPLOY_JOB_NAME]
        if not isinstance(deploy_job, dict) or deploy_job.get("conclusion") not in (
            "success",
            "failure",
        ):
            continue
        rel = _run_build_release(repository, run, gh_runner=gh_runner)
        if rel is None:
            continue
        if newest_green is not None and rel.image_digest == newest_green.image_digest:
            continue
        code, payload = probe(DEV_HEALTH_URL)
        if (
            code != 200
            or not isinstance(payload, dict)
            or str(payload.get("source_sha") or "") != head_sha
            or str(payload.get("image_digest") or "") != rel.image_digest
        ):
            continue
        if not _candidate_ahead_of_certified(
            head_sha, str(run.get("created_at") or ""), newest_green
        ):
            continue
        adopted = CertifiedRelease(
            version=rel.version,
            source_sha=head_sha,
            image_digest=rel.image_digest,
            image=f"{IMAGE_REPO}@{rel.image_digest}",
            dev_run_id=run_id,
            certified_at=current_time.strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        if out_path:
            dest = Path(out_path)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps(adopted.to_dict(), indent=2) + "\n", encoding="utf-8")
        result: dict[str, Any] = adopted.to_dict()
        result["adopted"] = True
        return result
    return {"adopted": False, "reason": "no_qualifying_build"}


def parse_peak_hours(spec: str | None) -> frozenset[int]:
    """Parse a peak-hour spec such as ``18,19,1,2,3`` or ``18-19,1-3`` (UTC hours).

    ``None`` (variable unset) means the default; ``""``/``none``/``off`` disable
    the hold. A range may wrap past midnight (``22-2``). Every hour of the day
    being peak is refused, since scheduled promotion would then never run.
    """

    if spec is None:
        spec = DEFAULT_PEAK_UTC_HOURS
    text = spec.strip().lower()
    if text in _PEAK_DISABLED_VALUES:
        return frozenset()
    hours: set[int] = set()
    for raw in text.replace(" ", ",").split(","):
        part = raw.strip()
        if not part:
            continue
        start_text, sep, end_text = part.partition("-")
        try:
            start = int(start_text)
            end = int(end_text) if sep else start
        except ValueError as exc:
            raise ValueError(f"{PEAK_HOURS_ENV}: invalid hour or range {part!r}") from exc
        if not (0 <= start <= 23 and 0 <= end <= 23):
            raise ValueError(f"{PEAK_HOURS_ENV}: hours must be 0-23, got {part!r}")
        hour = start
        hours.add(hour)
        while hour != end:
            hour = (hour + 1) % 24
            hours.add(hour)
    if len(hours) == 24:
        raise ValueError(f"{PEAK_HOURS_ENV}: all 24 hours are peak; promotion would never run")
    return frozenset(hours)


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def next_off_peak(now: datetime, peak_hours: frozenset[int]) -> datetime:
    """The first moment at or after ``now`` outside the peak hours."""

    moment = _as_utc(now)
    if moment.hour not in peak_hours:
        return moment
    moment = moment.replace(minute=0, second=0, microsecond=0)
    while moment.hour in peak_hours:
        moment += timedelta(hours=1)
    return moment


def peak_deferral(
    *, scheduled: bool, now: datetime, peak_hours: frozenset[int]
) -> dict[str, Any] | None:
    """Return a deferral verdict when a scheduled promotion falls in a peak hour.

    A manual release (``scheduled=False``) is never deferred.
    """

    if not scheduled or not peak_hours:
        return None
    moment = _as_utc(now)
    if moment.hour not in peak_hours:
        return None
    return {
        "status": "deferred_peak_hours",
        "now": moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "peak_utc_hours": sorted(peak_hours),
        "next_off_peak_at": next_off_peak(moment, peak_hours).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def peak_overlap_seconds(start: datetime, end: datetime, peak_hours: frozenset[int]) -> float:
    """Seconds of ``[start, end)`` that fall inside the peak UTC hours."""

    cursor, stop = _as_utc(start), _as_utc(end)
    if not peak_hours or cursor >= stop:
        return 0.0
    total = 0.0
    while cursor < stop:
        hour_end = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        segment_end = min(hour_end, stop)
        if cursor.hour in peak_hours:
            total += (segment_end - cursor).total_seconds()
        cursor = segment_end
    return total


def check_prod_lag(
    *,
    newest_green: CertifiedRelease,
    prod_health_payload: dict[str, Any] | None,
    pin_version: str = "",
    max_lag_minutes: float = DEFAULT_MAX_LAG_MINUTES,
    now: datetime | None = None,
    peak_hours: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Evaluate whether unpinned prod lags the newest certified green release > N minutes.

    Minutes inside ``peak_hours`` do not count: scheduled promotion holds then
    on purpose, so a release certified before or during a peak waits for the
    first off-peak tick without an alert. Production still stuck after that
    tick (or lagging already before the peak) alerts as before.
    """

    if pin_version.strip():
        return {"lagging": False, "reason": "pinned", "pin_version": pin_version.strip()}
    served_sha = str((prod_health_payload or {}).get("source_sha") or "")
    served_digest = str((prod_health_payload or {}).get("image_digest") or "")
    if served_sha == newest_green.source_sha and served_digest == newest_green.image_digest:
        return {"lagging": False, "reason": "in_sync", "source_sha": served_sha}

    current_time = now or datetime.now(UTC)
    certified_dt = datetime.fromisoformat(newest_green.certified_at.replace("Z", "+00:00"))
    lag_seconds = (current_time - certified_dt).total_seconds()
    lag_minutes = round(lag_seconds / 60.0, 2)
    peak_seconds = peak_overlap_seconds(certified_dt, current_time, peak_hours)
    effective_lag_minutes = round((lag_seconds - peak_seconds) / 60.0, 2)
    lagging = effective_lag_minutes > max_lag_minutes
    peak_fields: dict[str, Any] = {}
    if peak_hours:
        peak_fields["peak_utc_hours"] = sorted(peak_hours)
        peak_fields["next_off_peak_at"] = next_off_peak(current_time, peak_hours).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        if not lagging and lag_minutes > max_lag_minutes:
            peak_fields["reason"] = "peak_hour_deferral"
    return {
        "lagging": lagging,
        "lag_minutes": lag_minutes,
        "effective_lag_minutes": effective_lag_minutes,
        "peak_deferred_minutes": round(peak_seconds / 60.0, 2),
        "max_lag_minutes": max_lag_minutes,
        "newest_green_version": newest_green.version,
        "newest_green_sha": newest_green.source_sha,
        "prod_served_sha": served_sha,
        **peak_fields,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_dev = sub.add_parser("deploy-dev")
    p_dev.add_argument("--version", required=True)
    p_dev.add_argument("--sha", required=True)
    p_dev.add_argument("--digest", required=True)
    p_dev.add_argument("--compose-file", default="docker-compose.coolify.yaml")
    p_dev.add_argument("--allow-older", action="store_true")

    p_cert = sub.add_parser("certify")
    p_cert.add_argument("--version", required=True)
    p_cert.add_argument("--sha", required=True)
    p_cert.add_argument("--digest", required=True)
    p_cert.add_argument("--run-id", required=True)
    p_cert.add_argument("--output", required=True)

    p_rec = sub.add_parser("reconcile-dev")
    p_rec.add_argument("--failed-sha", required=True)
    p_rec.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )

    p_prom = sub.add_parser("promote-prod")
    p_prom.add_argument("--release-file", default="")
    p_prom.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    p_prom.add_argument("--target-version", default="")
    p_prom.add_argument("--ignore-pin", action="store_true")
    p_prom.add_argument(
        "--selected-output",
        default="",
        help="Write the selected release here before promoting (read even if promotion fails).",
    )
    p_prom.add_argument(
        "--scheduled",
        action="store_true",
        help=(
            "Scheduled (timer/cron) promotion: hold during the peak UTC hours. "
            "Without it (manual dispatch) the release always promotes at once."
        ),
    )
    p_prom.add_argument(
        "--peak-utc-hours",
        default=os.environ.get(PEAK_HOURS_ENV),
        help=f"Peak UTC hours, e.g. 18-19,1-3 (default {DEFAULT_PEAK_UTC_HOURS}; none disables).",
    )

    p_sup = sub.add_parser(
        "superseded-check",
        help="superseded=true when main moved past --sha and the head has its own deploy run.",
    )
    p_sup.add_argument("--sha", required=True)
    p_sup.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )

    p_adopt = sub.add_parser(
        "adopt-built",
        help="certify the newest built+gate-green+dev-serving head when this run built nothing.",
    )
    p_adopt.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    p_adopt.add_argument("--output", required=True)

    p_lag = sub.add_parser("check-lag")
    p_lag.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    p_lag.add_argument("--max-lag-minutes", type=float, default=DEFAULT_MAX_LAG_MINUTES)
    p_lag.add_argument(
        "--peak-utc-hours",
        default=os.environ.get(PEAK_HOURS_ENV),
        help="Minutes inside these UTC hours do not count towards the lag.",
    )

    args = parser.parse_args(argv)

    if args.cmd == "superseded-check":
        head = _main_head_from_origin()
        live_newer = (
            bool(head) and head != args.sha and _live_head_run_exists(args.repository, head)
        )
        head_certified = (
            (not live_newer)
            and bool(head)
            and head != args.sha
            and _head_is_certified(args.repository, head)
        )
        superseded = main_head_supersedes(
            args.sha,
            main_head=head,
            head_has_deploy_run=live_newer or head_certified,
        )
        if live_newer:
            reason = "live_newer_run"
        elif head_certified:
            reason = "head_certified"
        else:
            reason = "none"
        print(
            json.dumps(
                {"superseded": superseded, "reason": reason, "sha": args.sha, "main_head": head}
            )
        )
        return 0

    if args.cmd == "adopt-built":
        res = adopt_newest_built_head(args.repository, out_path=args.output)
        print(json.dumps(res))
        return 0

    if args.cmd == "certify":
        rel = CertifiedRelease(
            version=args.version,
            source_sha=args.sha,
            image_digest=args.digest,
            image=f"{IMAGE_REPO}@{args.digest}",
            dev_run_id=str(args.run_id),
            certified_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(rel.to_dict(), indent=2) + "\n", encoding="utf-8")
        print(json.dumps(rel.to_dict()))
        return 0

    if args.cmd == "deploy-dev":
        client = CoolifyClient(os.environ["COOLIFY_URL"], os.environ["COOLIFY_TOKEN"])
        res = deploy_dev(
            client,
            version=args.version,
            source_sha=args.sha,
            image_digest=args.digest,
            compose_path=Path(args.compose_file) if args.compose_file else None,
            pin_version=os.environ.get("DEV_PIN_VERSION", ""),
            allow_older=args.allow_older,
        )
        print(json.dumps(res))
        return 0

    if args.cmd == "reconcile-dev":
        main_head = subprocess.run(
            ["git", "rev-parse", "refs/remotes/origin/main"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        if (
            main_head
            and main_head != args.failed_sha
            and is_strictly_older_than_served(args.failed_sha, main_head)
        ):
            print(
                json.dumps(
                    {
                        "status": "noop_main_already_superseded",
                        "origin_main": main_head,
                        "failed_sha": args.failed_sha,
                    }
                )
            )
            return 0
        _code, current = probe_health(DEV_HEALTH_URL)
        served_sha = str((current or {}).get("source_sha") or "")
        if served_sha != args.failed_sha:
            print(
                json.dumps(
                    {
                        "status": "noop_dev_moved_on",
                        "served_sha": served_sha,
                        "failed_sha": args.failed_sha,
                    }
                )
            )
            return 0
        certified_list = fetch_certified_releases(args.repository, max_results=1)
        if not certified_list:
            print(json.dumps({"status": "noop_no_prior_green"}))
            return 0
        target = certified_list[0]
        client = CoolifyClient(os.environ["COOLIFY_URL"], os.environ["COOLIFY_TOKEN"])
        res = deploy_dev(
            client,
            version=target.version,
            source_sha=target.source_sha,
            image_digest=target.image_digest,
            allow_older=True,
        )
        print(
            json.dumps(
                {
                    "status": "rolled_back_dev_to_newest_green",
                    "target": target.version,
                    "deploy": res,
                }
            )
        )
        return 0

    if args.cmd == "promote-prod":
        explicit_target = bool(args.target_version.strip())
        # Only a scheduled promotion reads the peak hours, so a malformed
        # variable can never block a manual hotfix or rollback.
        if args.scheduled and not explicit_target:
            deferral = peak_deferral(
                scheduled=True,
                now=datetime.now(UTC),
                peak_hours=parse_peak_hours(args.peak_utc_hours),
            )
            if deferral is not None:
                print(json.dumps(deferral))
                return 0
        if args.release_file:
            release = CertifiedRelease.from_dict(
                json.loads(Path(args.release_file).read_text(encoding="utf-8"))
            )
        else:
            certified_list = fetch_certified_releases(
                args.repository,
                max_results=None if explicit_target else 1,
            )
            release = select_release_for_promotion(
                certified_list, target_version=args.target_version
            )
        if args.selected_output:
            Path(args.selected_output).write_text(
                json.dumps(release.to_dict()) + "\n", encoding="utf-8"
            )
        client = CoolifyClient(os.environ["COOLIFY_URL"], os.environ["COOLIFY_TOKEN"])
        res = promote_prod(
            client,
            release,
            pin_version=os.environ.get("PROD_PIN_VERSION", ""),
            ignore_pin=args.ignore_pin or explicit_target,
            allow_older=explicit_target,
            verify_local_digest=True,
        )
        print(json.dumps(res))
        return 0

    if args.cmd == "check-lag":
        from ci.heavy_failure_alert import deliver_ops_email, sync_tracking_issue

        certified_list = fetch_certified_releases(args.repository, max_results=1)
        if not certified_list:
            print(json.dumps({"lagging": False, "reason": "no_certified_releases_yet"}))
            return 0
        newest = certified_list[0]
        _code, prod_payload = probe_health(PROD_HEALTH_URL)
        verdict = check_prod_lag(
            newest_green=newest,
            prod_health_payload=prod_payload,
            pin_version=os.environ.get("PROD_PIN_VERSION", ""),
            max_lag_minutes=args.max_lag_minutes,
            peak_hours=parse_peak_hours(args.peak_utc_hours),
        )
        run_id = os.environ.get("GITHUB_RUN_ID", "0")
        run_url = f"https://github.com/{args.repository}/actions/runs/{run_id}"
        if verdict.get("lagging"):
            issue_action = sync_tracking_issue(
                repository=args.repository,
                failed=True,
                sha=newest.source_sha,
                run_url=run_url,
                failed_jobs=[f"prod-lag-{verdict['lag_minutes']}m"],
                issue_title=LAG_ISSUE_TITLE,
            )
            summary = (
                f"Production lags newest certified green main release by "
                f"{verdict['lag_minutes']} min, {verdict['effective_lag_minutes']} min "
                f"outside the peak hours (threshold {args.max_lag_minutes} min).\n"
                f"Newest green: {verdict['newest_green_version']} ({verdict['newest_green_sha']})\n"
                f"Prod serving: {verdict['prod_served_sha']}\n"
                f"Tracking issue: {issue_action}"
            )
            alert = deliver_ops_email(
                alert_kind="prod_deploy_lag",
                subject=f"[DTC website] prod lags newest green by {verdict['lag_minutes']}m",
                summary=summary,
                idempotency_key=f"prod-lag:{verdict['newest_green_version']}",
            )
            verdict["issue"] = issue_action
            verdict["alert_sent"] = alert.delivered
            verdict["alert_transport"] = alert.transport
            print(json.dumps(verdict))
            return 1
        verdict["issue"] = sync_tracking_issue(
            repository=args.repository,
            failed=False,
            sha=newest.source_sha,
            run_url=run_url,
            failed_jobs=[],
            issue_title=LAG_ISSUE_TITLE,
        )
        print(json.dumps(verdict))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
