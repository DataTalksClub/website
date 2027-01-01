"""Tests for digest-bound dev deploy, certification, prod promote, pin, rollback & lag."""

from __future__ import annotations

import base64
import json
import urllib.error
from datetime import datetime, timedelta
from email.message import Message
from typing import Any

import pytest

from deploy.coolify_promote import (
    IMAGE_REPO,
    PROD_APP_UUIDS,
    PROD_WORKER_SERVICE_UUID,
    REQUIRED_CORE_GATE_JOB_NAMES,
    STAGING_UUID,
    CertifiedRelease,
    check_prod_lag,
    deploy_dev,
    fetch_certified_releases,
    probe_health,
    promote_prod,
    select_release_for_promotion,
    wait_for_health_convergence,
)

SHA_A = "a" * 40
SHA_B = "b" * 40
DIGEST_A = "sha256:" + "1" * 64
DIGEST_B = "sha256:" + "2" * 64
VER_A = f"20261207-140000-{SHA_A[:7]}"
VER_B = f"20261207-141000-{SHA_B[:7]}"


def _valid_rolling_app(uuid: str) -> dict[str, Any]:
    labels = "\n".join(
        [
            f"dtc.rolling-web.application={uuid}",
            f"traefik.http.services.{uuid}.loadbalancer.healthcheck.path=/ready",
            f"traefik.http.services.{uuid}.loadbalancer.healthcheck.port=8099",
        ]
    )
    return {
        "uuid": uuid,
        "build_pack": "dockerimage",
        "ports_mappings": None,
        "settings": {
            "is_consistent_container_name_enabled": False,
            "custom_internal_name": None,
        },
        "health_check_enabled": True,
        "health_check_command": "python /opt/coolify-healthcheck.py",
        "custom_docker_run_options": '--entrypoint "python /opt/rolling-launch.py"',
        "custom_labels": base64.b64encode(labels.encode("utf-8")).decode("ascii"),
    }


class _FakeCoolify:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        self.calls.append((method, path, payload))
        if method == "GET" and path.startswith("/api/v1/applications/"):
            uuid = path.rsplit("/", 1)[1]
            return _valid_rolling_app(uuid)
        if method == "GET" and path.startswith("/api/v1/services/"):
            raw = "services:\n  worker:\n    image: old:1\n    pull_policy: never\n"
            return {"docker_compose_raw": raw}
        if method == "POST" and path.startswith("/api/v1/deploy?uuid="):
            uuid = path.split("uuid=", 1)[1]
            return {"deployments": [{"resource_uuid": uuid, "deployment_uuid": f"dep-{uuid[:6]}"}]}
        if method == "GET" and path.startswith("/api/v1/deployments/"):
            return {"status": "finished"}
        return {}


def _make_release(
    version: str = VER_B, sha: str = SHA_B, digest: str = DIGEST_B
) -> CertifiedRelease:
    return CertifiedRelease(
        version=version,
        source_sha=sha,
        image_digest=digest,
        image=f"{IMAGE_REPO}@{digest}",
        dev_run_id="47900001",
        certified_at="2026-12-07T14:10:00Z",
    )


def test_certified_release_rejects_mismatched_short_sha_or_bad_digest() -> None:
    rel = _make_release()
    rel.validate()
    with pytest.raises(ValueError):
        CertifiedRelease(
            version="20261207-141000-deadbee",
            source_sha=SHA_B,
            image_digest=DIGEST_B,
            image=f"{IMAGE_REPO}@{DIGEST_B}",
            dev_run_id="1",
            certified_at="2026-12-07T14:10:00Z",
        ).validate()


def test_deploy_dev_survives_slow_rollout_within_expanded_timeout() -> None:
    fake = _FakeCoolify()
    clock = [0.0]

    def slow_probe(_url: str) -> tuple[int, dict[str, Any] | None]:
        if clock[0] < 900.0:
            return 200, {"source_sha": SHA_A, "image_digest": DIGEST_A}
        return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}

    res = deploy_dev(
        fake,  # type: ignore[arg-type]
        version=VER_B,
        source_sha=SHA_B,
        image_digest=DIGEST_B,
        allow_older=True,
        probe=slow_probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert res["status"] == "deployed"
    assert res["image_digest"] == DIGEST_B
    assert clock[0] >= 900.0


def test_deploy_dev_updates_staging_without_force_no_cache_and_verifies_digest() -> None:
    fake = _FakeCoolify()
    probes = [
        (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
        (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
        (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
    ]
    clock = [0.0]

    def fake_probe(_url: str) -> tuple[int, dict[str, Any] | None]:
        return probes.pop(0) if len(probes) > 1 else probes[0]

    res = deploy_dev(
        fake,  # type: ignore[arg-type]
        version=VER_B,
        source_sha=SHA_B,
        image_digest=DIGEST_B,
        allow_older=True,
        probe=fake_probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert res["status"] == "deployed"
    assert res["image_digest"] == DIGEST_B
    # Never pass force=true (--no-cache) or forbidden docker_compose_raw on staging PATCH.
    post_paths = [p for m, p, _ in fake.calls if m == "POST"]
    assert post_paths == [f"/api/v1/deploy?uuid={STAGING_UUID}"]
    stg_patches = [
        payload
        for m, p, payload in fake.calls
        if m == "PATCH" and p == f"/api/v1/applications/{STAGING_UUID}"
    ]
    assert stg_patches == [{"git_commit_sha": SHA_B}]
    env_patches = [
        payload
        for m, p, payload in fake.calls
        if m == "PATCH" and p == f"/api/v1/applications/{STAGING_UUID}/envs/bulk"
    ]
    by_key = {item["key"]: item for item in env_patches[0]["data"]}
    assert by_key["VERSION"]["is_buildtime"] is True
    assert by_key["IMAGE_DIGEST"]["is_buildtime"] is True


def test_promote_prod_promotes_exact_same_digest_via_dockerimage_and_honors_pin() -> None:
    fake = _FakeCoolify()
    rel = _make_release()

    pinned = promote_prod(fake, rel, pin_version=VER_A)  # type: ignore[arg-type]
    assert pinned["status"] == "pinned"
    assert fake.calls == []

    clock = [0.0]
    prod_probes = [
        (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
        (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
    ]

    def next_prod_probe(_u: str) -> tuple[int, dict[str, Any] | None]:
        return prod_probes.pop(0) if len(prod_probes) > 1 else prod_probes[0]

    res = promote_prod(
        fake,  # type: ignore[arg-type]
        rel,
        probe=next_prod_probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert res["status"] == "promoted"
    assert res["digest_equal"] is True
    assert res["dev_image_digest"] == DIGEST_B
    assert res["prod_image_digest"] == DIGEST_B

    # Repeated promote on an already-converged release is an instant noop.
    noop = promote_prod(
        fake,  # type: ignore[arg-type]
        rel,
        probe=lambda _u: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
        sleep=lambda s: None,
        monotonic=lambda: 0.0,
    )
    assert noop["status"] == "already_serving"

    app_patches = [
        payload
        for method, path, payload in fake.calls
        if method == "PATCH" and any(path == f"/api/v1/applications/{u}" for u in PROD_APP_UUIDS)
    ]
    assert len(app_patches) == len(PROD_APP_UUIDS)
    for patch in app_patches:
        assert patch == {
            "docker_registry_image_name": IMAGE_REPO,
            "docker_registry_image_tag": VER_B,
        }


def test_cancelled_runs_never_enter_certified_selection_and_rollback_picks_exact_release() -> None:
    newer = _make_release(VER_B, SHA_B, DIGEST_B)
    older = _make_release(VER_A, SHA_A, DIGEST_A)
    # Default promote picks newest certified green; superseded/cancelled runs have no artifact.
    assert select_release_for_promotion([newer, older]) == newer
    # Explicit rollback picks exact earlier certified release, refusing uncertified tags.
    assert select_release_for_promotion([newer, older], target_version=VER_A) == older
    with pytest.raises(RuntimeError):
        select_release_for_promotion([newer, older], target_version="20261207-999999-uncert1")


def test_check_prod_lag_alerts_only_when_unpinned_and_older_than_threshold() -> None:
    rel = _make_release()
    t_cert = datetime.fromisoformat(rel.certified_at.replace("Z", "+00:00"))

    # Within 15m window -> not lagging yet.
    early = check_prod_lag(
        newest_green=rel,
        prod_health_payload={"source_sha": SHA_A, "image_digest": DIGEST_A},
        max_lag_minutes=15.0,
        now=t_cert + timedelta(minutes=10),
    )
    assert early["lagging"] is False

    # Past 15m window -> lagging!
    late = check_prod_lag(
        newest_green=rel,
        prod_health_payload={"source_sha": SHA_A, "image_digest": DIGEST_A},
        max_lag_minutes=15.0,
        now=t_cert + timedelta(minutes=20),
    )
    assert late["lagging"] is True
    assert late["lag_minutes"] == 20.0

    # Pinned -> never alerts as lagging.
    pinned = check_prod_lag(
        newest_green=rel,
        prod_health_payload={"source_sha": SHA_A, "image_digest": DIGEST_A},
        pin_version=VER_A,
        max_lag_minutes=15.0,
        now=t_cert + timedelta(minutes=120),
    )
    assert pinned["lagging"] is False
    assert pinned["reason"] == "pinned"


def test_fetch_certified_releases_accepts_green_main_without_artifact() -> None:
    import json
    import subprocess

    runs_payload = {
        "workflow_runs": [
            # 1) Core gate failed -> MUST be rejected even if image was pushed.
            {
                "id": 3003,
                "head_sha": "c" * 40,
                "conclusion": "failure",
                "updated_at": "2026-12-07T16:10:00Z",
            },
            # 2) Dev deploy failed, but all 5 required core gates passed -> MUST be accepted.
            {
                "id": 3002,
                "head_sha": SHA_B,
                "conclusion": "failure",
                "updated_at": "2026-12-07T16:00:00Z",
            },
            # 3) Previous workflow success without artifact (like 4404bdfc) -> MUST be accepted.
            {
                "id": 3001,
                "head_sha": SHA_A,
                "conclusion": "success",
                "updated_at": "2026-12-07T15:38:00Z",
            },
        ]
    }

    def fake_gh(args: list[str]) -> str:
        if args[0] == "run" and args[1] == "download":
            raise subprocess.CalledProcessError(1, args, stderr="artifact not found")
        path = args[1]
        if "/actions/workflows/" in path:
            return json.dumps(runs_payload)
        if path.endswith("/runs/3003/jobs?per_page=100"):
            jobs = [
                {"id": 91, "name": "Build & Deploy Dev (<=1m)", "conclusion": "success"},
                *[
                    {"id": 100 + i, "name": name, "conclusion": "failure" if i == 0 else "success"}
                    for i, name in enumerate(REQUIRED_CORE_GATE_JOB_NAMES)
                ],
            ]
            return json.dumps({"jobs": jobs})
        if path.endswith("/runs/3002/jobs?per_page=100"):
            jobs = [
                {"id": 92, "name": "Build & Deploy Dev (<=1m)", "conclusion": "failure"},
                *[
                    {"id": 200 + i, "name": name, "conclusion": "success"}
                    for i, name in enumerate(REQUIRED_CORE_GATE_JOB_NAMES)
                ],
            ]
            return json.dumps({"jobs": jobs})
        if path.endswith("/runs/3001/jobs?per_page=100"):
            return json.dumps(
                {
                    "jobs": [
                        {"id": 93, "name": "deploy", "conclusion": "success"},
                        {"id": 94, "name": "ci-verdict", "conclusion": "success"},
                    ]
                }
            )
        if path.endswith("/jobs/91/logs"):
            return f"Built & pushed {IMAGE_REPO}:20261207-161000-ccccccc ({DIGEST_B})"
        if path.endswith("/jobs/92/logs"):
            return f"Built & pushed {IMAGE_REPO}:{VER_B} ({DIGEST_B})"
        if path.endswith("/jobs/93/logs"):
            return f"  IMAGE_TAG: {VER_A}\n  IMAGE_DIGEST: {DIGEST_A}\n"
        raise AssertionError(f"Unexpected gh call: {args}")

    found = fetch_certified_releases("DataTalksClub/website", gh_runner=fake_gh)
    assert [(r.version, r.source_sha, r.image_digest, r.dev_run_id) for r in found] == [
        (VER_B, SHA_B, DIGEST_B, "3002"),
        (VER_A, SHA_A, DIGEST_A, "3001"),
    ]
    assert select_release_for_promotion(found).version == VER_B
    assert select_release_for_promotion(found, target_version=VER_A).version == VER_A


def test_wait_for_health_convergence_tolerates_transient_deployment_404() -> None:
    from deploy.coolify_promote import wait_for_health_convergence

    calls = [0]

    class _FlakyDeploymentCoolify:
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            calls[0] += 1
            if calls[0] == 1:
                raise RuntimeError(
                    f"Coolify {method} {path} failed with HTTP 404: Deployment not found."
                )
            return {"status": "finished"}

    clock = [0.0]
    elapsed, payload = wait_for_health_convergence(
        health_url="https://datatalks.club/health/ready",
        expected_sha=SHA_B,
        expected_digest=DIGEST_B,
        client=_FlakyDeploymentCoolify(),  # type: ignore[arg-type]
        deployment_uuid="dep-404-then-ok",
        require_deployments_finished=True,
        consecutive_matches=1,
        probe=lambda _u: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert calls[0] == 2
    assert payload["source_sha"] == SHA_B
    assert elapsed >= 0.0


class _DedupingCoolify(_FakeCoolify):
    """Coolify 4.4.7 dedupe: a deploy for an app with an in-flight rollout is skipped.

    The API still returns a freshly generated uuid it never stores, so polling it
    404s forever (prod promotion runs 47943271285, 47958628383, 47968649509).
    """

    def __init__(self, busy_app: str) -> None:
        super().__init__()
        self.busy_app = busy_app
        self.inflight = "follower-inflight-dep"

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        if method == "POST" and path == f"/api/v1/deploy?uuid={self.busy_app}":
            self.calls.append((method, path, payload))
            return {
                "deployments": [
                    {
                        "message": "Deployment already queued for this commit.",
                        "resource_uuid": self.busy_app,
                        "deployment_uuid": "phantom-never-stored",
                    }
                ]
            }
        if method == "GET" and path == f"/api/v1/deployments/applications/{self.busy_app}":
            self.calls.append((method, path, payload))
            return {
                "count": 2,
                "deployments": [
                    {"deployment_uuid": self.inflight, "status": "in_progress"},
                    {"deployment_uuid": "older-finished", "status": "finished"},
                ],
            }
        if method == "GET" and path == "/api/v1/deployments/phantom-never-stored":
            self.calls.append((method, path, payload))
            raise RuntimeError(f"Coolify GET {path} failed with HTTP 404: Deployment not found.")
        return super().request(method, path, payload)


def test_promote_prod_watches_inflight_deployment_when_coolify_dedupes_deploy() -> None:
    busy = PROD_APP_UUIDS[0]
    fake = _DedupingCoolify(busy)
    rel = _make_release()
    clock = [0.0]
    probes = [(200, {"source_sha": SHA_A, "image_digest": DIGEST_A})] + [
        (200, {"source_sha": SHA_B, "image_digest": DIGEST_B})
    ]

    def next_probe(_u: str) -> tuple[int, dict[str, Any] | None]:
        return probes.pop(0) if len(probes) > 1 else probes[0]

    res = promote_prod(
        fake,  # type: ignore[arg-type]
        rel,
        probe=next_probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )
    assert res["status"] == "promoted"
    assert res["prod_image_digest"] == DIGEST_B
    assert res["deployment_uuids"] == [fake.inflight, f"dep-{PROD_APP_UUIDS[1][:6]}"]
    # Converges as soon as the real rollouts finish, far inside the 180s budget.
    assert res["promote_seconds"] < 10
    polled = [p for m, p, _ in fake.calls if m == "GET" and p.startswith("/api/v1/deployments/")]
    assert "/api/v1/deployments/phantom-never-stored" not in polled
    assert f"/api/v1/deployments/{fake.inflight}" in polled


def test_promote_prod_still_fails_when_prod_never_serves_certified_digest() -> None:
    fake = _DedupingCoolify(PROD_APP_UUIDS[0])
    clock = [0.0]
    with pytest.raises(TimeoutError, match="last served http=200 sha=aaaaaaaaaaaa"):
        promote_prod(
            fake,  # type: ignore[arg-type]
            _make_release(),
            probe=lambda _u: (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic=lambda: clock[0],
        )


class _SequencedRolloutCoolify(_FakeCoolify):
    """Each rollout stays in progress for a few polls; records the order of events."""

    def __init__(self, polls_until_finished: int = 3) -> None:
        super().__init__()
        self.polls_until_finished = polls_until_finished
        self.polls: dict[str, int] = {}
        self.events: list[str] = []
        self.serving_new: set[str] = set()

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        if method == "POST" and path.startswith("/api/v1/deploy?uuid="):
            self.events.append(f"deploy:{path.split('uuid=', 1)[1]}")
        if method == "POST" and path.endswith("/restart"):
            self.events.append("worker-restart")
        if method == "GET" and path.startswith("/api/v1/deployments/dep-"):
            dep = path.rsplit("/", 1)[1]
            self.calls.append((method, path, payload))
            self.polls[dep] = self.polls.get(dep, 0) + 1
            if self.polls[dep] < self.polls_until_finished:
                return {"status": "in_progress"}
            if dep not in self.serving_new:
                self.serving_new.add(dep)
                self.events.append(f"finished:{dep}")
            return {"status": "finished"}
        return super().request(method, path, payload)

    def probe(self, _url: str) -> tuple[int, dict[str, Any] | None]:
        # Production serves the release only from replicas whose rollout finished.
        if self.serving_new:
            return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}
        return 200, {"source_sha": SHA_A, "image_digest": DIGEST_A}


def test_promote_prod_rolls_the_migrating_replica_first_and_waits_until_it_is_ready() -> None:
    """Replica B (plain web) starts only after replica A (web-migrate) is ready (intake 0f5c8c4d).

    Started together, a B container booted on a release whose migration A had
    not applied yet and answered 503 on /health/ready for 22 minutes (9 Dec 2026).
    """

    migrating, other = PROD_APP_UUIDS
    fake = _SequencedRolloutCoolify()
    clock = [0.0]

    res = promote_prod(
        fake,  # type: ignore[arg-type]
        _make_release(),
        probe=fake.probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )

    assert res["status"] == "promoted"
    assert fake.events == [
        f"deploy:{migrating}",
        f"finished:dep-{migrating[:6]}",
        "worker-restart",
        f"deploy:{other}",
        f"finished:dep-{other[:6]}",
    ]
    commands = {
        path.split("/")[4]: {item["key"]: item["value"] for item in payload["data"]}[
            "ROLLING_ORIGINAL_COMMAND"
        ]
        for method, path, payload in fake.calls
        if method == "PATCH" and path.endswith("/envs/bulk")
    }
    assert commands == {migrating: '["web-migrate"]', other: '["web"]'}
    # B's image and environment stay untouched until A is ready.
    first_b_write = next(
        i
        for i, (method, path, _p) in enumerate(fake.calls)
        if method == "PATCH" and path.startswith(f"/api/v1/applications/{other}")
    )
    a_finished = next(
        i
        for i, (method, path, _p) in enumerate(fake.calls)
        if method == "GET"
        and path == f"/api/v1/deployments/dep-{migrating[:6]}"
        and fake.polls[f"dep-{migrating[:6]}"] >= fake.polls_until_finished
    )
    assert first_b_write > a_finished
    assert res["migrating_ready_seconds"] > 0


def test_promote_prod_waits_for_a_slow_rollout_after_exact_digest_is_served() -> None:
    migrating, other = PROD_APP_UUIDS
    migrating_deployment = f"/api/v1/deployments/dep-{migrating[:6]}"
    worker_restart = f"/api/v1/services/{PROD_WORKER_SERVICE_UUID}/restart"
    clock = [0.0]
    finishes_at = 576.0  # Coolify's completion time in run 48977841937.

    class _SlowMigratingCoolify(_FakeCoolify):
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            if method == "GET" and path == migrating_deployment:
                return {"status": "in_progress" if clock[0] < finishes_at else "finished"}
            if method == "POST" and path in (f"/api/v1/deploy?uuid={other}", worker_restart):
                assert clock[0] >= finishes_at
            return super().request(method, path, payload)

    def probe(_url: str) -> tuple[int, dict[str, Any] | None]:
        if clock[0] < 270.0:
            return 200, {"source_sha": SHA_A, "image_digest": DIGEST_A}
        return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}

    fake = _SlowMigratingCoolify()
    res = promote_prod(
        fake,  # type: ignore[arg-type]
        _make_release(),
        probe=probe,
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        monotonic=lambda: clock[0],
    )

    assert res["status"] == "promoted"
    assert res["migrating_ready_seconds"] >= finishes_at
    assert res["prod_image_digest"] == DIGEST_B
    assert ("POST", worker_restart, None) in fake.calls
    assert ("POST", f"/api/v1/deploy?uuid={other}", None) in fake.calls


@pytest.mark.parametrize("stale_sha,stale_digest", [(SHA_A, DIGEST_B), (SHA_B, DIGEST_A)])
def test_stale_success_response_breaks_the_readiness_streak(
    stale_sha: str, stale_digest: str
) -> None:
    matching = {"source_sha": SHA_B, "image_digest": DIGEST_B}
    stale = {"source_sha": stale_sha, "image_digest": stale_digest}
    responses = iter([matching, stale, matching, matching, matching, matching])
    clock = [0.0]

    wait_for_health_convergence(
        health_url="https://example.test/health/ready",
        expected_sha=SHA_B,
        expected_digest=DIGEST_B,
        consecutive_matches=4,
        probe=lambda _url: (200, next(responses)),
        sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        monotonic=lambda: clock[0],
    )

    assert next(responses, None) is None


def test_promote_prod_requires_a_trackable_migrating_deployment() -> None:
    migrating, other = PROD_APP_UUIDS

    class _MissingDeploymentCoolify(_FakeCoolify):
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            if method == "POST" and path == f"/api/v1/deploy?uuid={migrating}":
                return {"deployments": [{"resource_uuid": migrating}]}
            return super().request(method, path, payload)

    fake = _MissingDeploymentCoolify()
    with pytest.raises(RuntimeError, match="no trackable deployment"):
        promote_prod(
            fake,  # type: ignore[arg-type]
            _make_release(),
            allow_older=True,
            probe=lambda _url: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
        )
    assert all(method != "POST" for method, _path, _payload in fake.calls)
    assert not any(
        method == "PATCH" and path.startswith(f"/api/v1/applications/{other}")
        for method, path, _payload in fake.calls
    )


def test_promote_prod_never_starts_the_other_replica_when_the_migrating_one_fails() -> None:
    migrating, other = PROD_APP_UUIDS

    class _FailingMigrationCoolify(_SequencedRolloutCoolify):
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            if method == "GET" and path == f"/api/v1/deployments/dep-{migrating[:6]}":
                self.calls.append((method, path, payload))
                return {"status": "failed"}
            return super().request(method, path, payload)

    fake = _FailingMigrationCoolify()
    clock = [0.0]
    with pytest.raises(RuntimeError, match="status='failed'"):
        promote_prod(
            fake,  # type: ignore[arg-type]
            _make_release(),
            probe=fake.probe,
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic=lambda: clock[0],
        )
    assert f"deploy:{other}" not in fake.events
    assert not any(
        method == "PATCH" and path.startswith(f"/api/v1/applications/{other}")
        for method, path, _p in fake.calls
    )


def test_promote_prod_checks_every_rolling_guard_before_the_first_write() -> None:
    _migrating, other = PROD_APP_UUIDS

    class _BrokenGuardCoolify(_FakeCoolify):
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            if method == "GET" and path == f"/api/v1/applications/{other}":
                self.calls.append((method, path, payload))
                return {**_valid_rolling_app(other), "health_check_enabled": False}
            return super().request(method, path, payload)

    fake = _BrokenGuardCoolify()
    with pytest.raises(RuntimeError, match="rolling guard"):
        promote_prod(
            fake,  # type: ignore[arg-type]
            _make_release(),
            probe=lambda _u: (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
            sleep=lambda s: None,
            monotonic=lambda: 0.0,
        )
    assert [m for m, _p, _x in fake.calls if m != "GET"] == []


def test_a_run_is_superseded_only_when_the_head_of_main_has_its_own_deploy_run() -> None:
    from deploy.coolify_promote import main_head_supersedes

    assert main_head_supersedes(SHA_A, main_head=SHA_B, head_has_deploy_run=True)
    # The head is this commit: build and deploy it.
    assert not main_head_supersedes(SHA_A, main_head=SHA_A, head_has_deploy_run=True)
    # A head without a deploy run (it only touched ignored paths) builds nothing,
    # so the older commit must still deploy.
    assert not main_head_supersedes(SHA_A, main_head=SHA_B, head_has_deploy_run=False)
    # The head of main could not be read: deploy.
    assert not main_head_supersedes(SHA_A, main_head="", head_has_deploy_run=True)


def test_superseded_check_asks_github_for_the_head_commit_run() -> None:
    from deploy.coolify_promote import _sha_has_deploy_run

    asked: list[list[str]] = []

    def gh(args: list[str]) -> str:
        asked.append(args)
        return '{"total_count": 1, "workflow_runs": [{}]}'

    assert _sha_has_deploy_run("DataTalksClub/website", SHA_B, gh_runner=gh)
    assert asked == [
        [
            "api",
            "repos/DataTalksClub/website/actions/workflows/deploy-coolify.yml/runs"
            f"?head_sha={SHA_B}&per_page=1",
        ]
    ]
    assert not _sha_has_deploy_run(
        "DataTalksClub/website", SHA_B, gh_runner=lambda _a: '{"total_count": 0}'
    )
    assert not _sha_has_deploy_run("DataTalksClub/website", SHA_B, gh_runner=lambda _a: "not json")


def test_promote_prod_writes_the_selected_release_before_promoting(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edge refresh of a scheduled promotion needs the release even if the rollout times out."""

    import deploy.coolify_promote as promote_module

    rel = _make_release()
    monkeypatch.setattr(promote_module, "fetch_certified_releases", lambda *a, **k: [rel])
    monkeypatch.setenv("COOLIFY_URL", "https://coolify.invalid")
    monkeypatch.setenv("COOLIFY_TOKEN", "t")

    def failing_promote(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise TimeoutError("rollout outlived the wait")

    monkeypatch.setattr(promote_module, "promote_prod", failing_promote)
    out = tmp_path / "selected.json"
    with pytest.raises(TimeoutError):
        promote_module.main(["promote-prod", "--selected-output", str(out)])
    assert CertifiedRelease.from_dict(__import__("json").loads(out.read_text())) == rel


# --- Push-storm starvation: skip only for a live head run, adopt orphaned builds ---

SHA_C = "c" * 40
VER_C = f"20261212-100000-{SHA_C[:7]}"
DIGEST_C = "sha256:" + "3" * 64


def _gh_dispatch(routes: dict[str, Any]) -> Any:
    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        for key, value in routes.items():
            if key in joined or key in args[1]:
                if isinstance(value, Exception):
                    raise value
                return value if isinstance(value, str) else json.dumps(value)
        raise AssertionError(f"unexpected gh call: {args}")

    return gh


def _jobs_payload(
    deploy_conclusion: str, gate_conclusion: str = "success", deploy_id: int = 111
) -> dict[str, Any]:
    from deploy.coolify_promote import DEPLOY_JOB_NAME, REQUIRED_CORE_GATE_JOB_NAMES

    jobs = [{"id": deploy_id, "name": DEPLOY_JOB_NAME, "conclusion": deploy_conclusion}]
    jobs += [
        {"id": 200 + i, "name": name, "conclusion": gate_conclusion}
        for i, name in enumerate(REQUIRED_CORE_GATE_JOB_NAMES)
    ]
    return {"jobs": jobs}


def _run_row(run_id: int, sha: str, conclusion: str, age_min: float = 10.0) -> dict[str, Any]:
    created = (datetime.now() - timedelta(minutes=age_min)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "id": run_id,
        "head_sha": sha,
        "conclusion": conclusion,
        "status": "completed",
        "created_at": created,
        "updated_at": created,
        "html_url": f"https://github.com/o/r/actions/runs/{run_id}",
    }


def _built_log(version: str, digest: str) -> str:
    return f"Built & pushed ghcr.io/datatalksclub/website:{version} ({digest}) in 90s\n"


def test_skip_only_when_a_live_head_run_exists() -> None:
    from deploy.coolify_promote import _live_head_run_exists

    live = _gh_dispatch(
        {
            "runs?head_sha=": {
                "workflow_runs": [
                    {"status": "completed"},
                    {"status": "in_progress"},
                ]
            }
        }
    )
    assert _live_head_run_exists("o/r", SHA_B, gh_runner=live) is True
    quiet = _gh_dispatch({"runs?head_sha=": {"workflow_runs": [{"status": "completed"}]}})
    assert _live_head_run_exists("o/r", SHA_B, gh_runner=quiet) is False
    broken = _gh_dispatch({"runs?head_sha=": RuntimeError("api down")})
    assert _live_head_run_exists("o/r", SHA_B, gh_runner=broken) is False


def test_head_certified_requires_success_plus_artifact() -> None:
    from deploy.coolify_promote import _head_is_certified

    gh = _gh_dispatch(
        {
            "runs?head_sha=": {"workflow_runs": [_run_row(9, SHA_B, "success")]},
            "/actions/runs/9/artifacts": {
                "artifacts": [{"name": "certified-release", "expired": False}]
            },
        }
    )
    assert _head_is_certified("o/r", SHA_B, gh_runner=gh) is True

    no_artifact = _gh_dispatch(
        {
            "runs?head_sha=": {"workflow_runs": [_run_row(9, SHA_B, "success")]},
            "/actions/runs/9/artifacts": {"artifacts": []},
        }
    )
    assert _head_is_certified("o/r", SHA_B, gh_runner=no_artifact) is False

    failed = _gh_dispatch(
        {"runs?head_sha=": {"workflow_runs": [_run_row(9, SHA_B, "failure")]}},
    )
    assert _head_is_certified("o/r", SHA_B, gh_runner=failed) is False


def test_adopt_certifies_orphaned_head_build_serving_on_dev(tmp_path: Any) -> None:
    from deploy.coolify_promote import adopt_newest_built_head

    old = _run_row(1, SHA_A, "success", age_min=180.0)
    orphan = _run_row(2, SHA_B, "cancelled", age_min=10.0)
    gh = _gh_dispatch(
        {
            "runs?branch=main": {"workflow_runs": [orphan, old]},
            "/actions/runs/2/jobs": _jobs_payload("failure"),
            "/actions/runs/1/jobs": _jobs_payload("success", deploy_id=110),
            "/actions/jobs/111/logs": _built_log(VER_B, DIGEST_B),
            "/actions/jobs/110/logs": _built_log(VER_A, DIGEST_A),
            "run download": RuntimeError("no artifact"),
        }
    )
    out = tmp_path / "certified-release.json"
    res = adopt_newest_built_head(
        "o/r",
        out_path=str(out),
        gh_runner=gh,
        probe=lambda _url: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
    )
    assert res["adopted"] is True
    assert res["source_sha"] == SHA_B and res["image_digest"] == DIGEST_B
    assert res["dev_run_id"] == "2"
    assert json.loads(out.read_text(encoding="utf-8"))["source_sha"] == SHA_B


def test_adopt_skips_when_dev_serves_something_else(tmp_path: Any) -> None:
    from deploy.coolify_promote import adopt_newest_built_head

    old = _run_row(1, SHA_A, "success", age_min=180.0)
    orphan = _run_row(2, SHA_B, "cancelled", age_min=10.0)
    gh = _gh_dispatch(
        {
            "runs?branch=main": {"workflow_runs": [orphan, old]},
            "/actions/runs/2/jobs": _jobs_payload("failure"),
            "/actions/runs/1/jobs": _jobs_payload("success", deploy_id=110),
            "/actions/jobs/111/logs": _built_log(VER_B, DIGEST_B),
            "/actions/jobs/110/logs": _built_log(VER_A, DIGEST_A),
            "run download": RuntimeError("no artifact"),
        }
    )
    res = adopt_newest_built_head(
        "o/r",
        out_path=str(tmp_path / "certified-release.json"),
        gh_runner=gh,
        probe=lambda _url: (200, {"source_sha": SHA_A, "image_digest": DIGEST_A}),
    )
    assert res["adopted"] is False


def test_adopt_skips_red_gates_and_certified_regressions(tmp_path: Any) -> None:
    from deploy.coolify_promote import adopt_newest_built_head

    old = _run_row(1, SHA_A, "success", age_min=180.0)
    orphan = _run_row(2, SHA_B, "cancelled", age_min=10.0)
    gate_jobs = _jobs_payload("failure")
    gate_jobs["jobs"][1]["conclusion"] = "failure"
    gh = _gh_dispatch(
        {
            "runs?branch=main": {"workflow_runs": [orphan, old]},
            "/actions/runs/2/jobs": gate_jobs,
            "/actions/runs/1/jobs": _jobs_payload("success", deploy_id=110),
            "/actions/jobs/111/logs": _built_log(VER_B, DIGEST_B),
            "/actions/jobs/110/logs": _built_log(VER_A, DIGEST_A),
            "run download": RuntimeError("no artifact"),
        }
    )
    res = adopt_newest_built_head(
        "o/r",
        out_path=str(tmp_path / "certified-release.json"),
        gh_runner=gh,
        probe=lambda _url: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
    )
    assert res["adopted"] is False

    # An older orphan must never leapfrog a newer certification.
    stale_orphan = _run_row(2, SHA_B, "cancelled", age_min=300.0)
    gh2 = _gh_dispatch(
        {
            "runs?branch=main": {"workflow_runs": [stale_orphan, old]},
            "/actions/runs/2/jobs": _jobs_payload("failure"),
            "/actions/runs/1/jobs": _jobs_payload("success", deploy_id=110),
            "/actions/jobs/111/logs": _built_log(VER_B, DIGEST_B),
            "/actions/jobs/110/logs": _built_log(VER_A, DIGEST_A),
            "run download": RuntimeError("no artifact"),
        }
    )
    res2 = adopt_newest_built_head(
        "o/r",
        out_path=str(tmp_path / "c2.json"),
        gh_runner=gh2,
        probe=lambda _url: (200, {"source_sha": SHA_B, "image_digest": DIGEST_B}),
    )
    assert res2["adopted"] is False


def test_adopt_returns_false_when_runs_are_unavailable() -> None:
    from deploy.coolify_promote import adopt_newest_built_head

    gh = _gh_dispatch({"runs?branch=main": RuntimeError("api down")})
    res = adopt_newest_built_head("o/r", gh_runner=gh, probe=lambda _u: (0, None))
    assert res == {"adopted": False, "reason": "runs_unavailable"}


def test_candidate_ahead_guard_needs_newer_build_when_ancestry_unknown() -> None:
    from deploy.coolify_promote import _candidate_ahead_of_certified

    assert _candidate_ahead_of_certified(SHA_B, "2026-12-12T00:00:00Z", None) is True
    current = _make_release()
    assert _candidate_ahead_of_certified(SHA_B, "2026-12-12T00:00:00Z", current) is False
    assert (
        _candidate_ahead_of_certified(current.source_sha, "2026-12-12T00:00:00Z", current) is False
    )
    assert _candidate_ahead_of_certified(SHA_B, "not-a-date", current) is False


def test_superseded_check_reports_why_it_skipped(
    monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import deploy.coolify_promote as cp

    monkeypatch.setattr(cp, "_main_head_from_origin", lambda: SHA_B)
    monkeypatch.setattr(cp, "_live_head_run_exists", lambda _r, _s: True)

    def _must_not_run(_r: str, _s: str) -> bool:
        raise AssertionError("must short-circuit")

    monkeypatch.setattr(cp, "_head_is_certified", _must_not_run)
    assert cp.main(["superseded-check", "--sha", SHA_A, "--repository", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"superseded": True, "reason": "live_newer_run", "sha": SHA_A, "main_head": SHA_B}

    monkeypatch.setattr(cp, "_live_head_run_exists", lambda _r, _s: False)
    monkeypatch.setattr(cp, "_head_is_certified", lambda _r, _s: True)
    assert cp.main(["superseded-check", "--sha", SHA_A, "--repository", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["superseded"] is True and out["reason"] == "head_certified"

    monkeypatch.setattr(cp, "_head_is_certified", lambda _r, _s: False)
    assert cp.main(["superseded-check", "--sha", SHA_A, "--repository", "o/r"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"superseded": False, "reason": "none", "sha": SHA_A, "main_head": SHA_B}


def test_adopt_built_subcommand_never_fails_the_run(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    import deploy.coolify_promote as cp

    monkeypatch.setattr(
        cp, "adopt_newest_built_head", lambda *a, **k: {"adopted": True, "source_sha": SHA_B}
    )
    out = tmp_path / "c.json"
    assert cp.main(["adopt-built", "--repository", "o/r", "--output", str(out)]) == 0
    assert json.loads(capsys.readouterr().out)["adopted"] is True


class _TimelineCoolify:
    """Coolify whose deployment status follows the fake clock."""

    def __init__(self, clock: list[float], phases: list[tuple[float, str]]) -> None:
        self.clock = clock
        self.phases = phases

    def request(self, method: str, path: str, payload: Any = None) -> Any:
        status = "queued"
        for at, name in self.phases:
            if self.clock[0] >= at:
                status = name
        return {"status": status}


def _converge(
    clock: list[float],
    coolify: Any,
    serves_new_at: float,
    *,
    timeout: float = 240.0,
    grace: float = 300.0,
) -> tuple[float, dict[str, Any]]:
    def probe(_u: str) -> tuple[int, dict[str, Any] | None]:
        if clock[0] >= serves_new_at:
            return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}
        return 200, {"source_sha": SHA_A, "image_digest": DIGEST_A}

    return wait_for_health_convergence(
        health_url="https://dev.example/health/ready",
        expected_sha=SHA_B,
        expected_digest=DIGEST_B,
        client=coolify,
        deployment_uuid="dep-1",
        timeout_seconds=timeout,
        queue_grace_seconds=grace,
        probe=probe,
        sleep=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic=lambda: clock[0],
    )


def test_queued_time_is_not_charged_against_the_execution_budget() -> None:
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [(100.0, "in_progress")])
    elapsed, payload = _converge(clock, coolify, serves_new_at=100.0 + 200.0)
    assert payload["source_sha"] == SHA_B
    assert elapsed > 240.0  # would have timed out under the old fixed 240s deadline


def test_queue_credit_is_capped_and_hard_deadline_holds() -> None:
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [])  # stays queued forever
    with pytest.raises(TimeoutError):
        _converge(clock, coolify, serves_new_at=10**9)
    assert 539.0 <= clock[0] <= 542.0  # 240 + 300 grace, never beyond


def test_execution_time_after_queue_still_bounded_by_240s() -> None:
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [(100.0, "in_progress")])
    with pytest.raises(TimeoutError):
        _converge(clock, coolify, serves_new_at=100.0 + 260.0)
    assert 340.0 <= clock[0] <= 345.0


def test_no_queue_credit_without_grace_or_when_not_queued() -> None:
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [(0.0, "in_progress")])
    with pytest.raises(TimeoutError):
        _converge(clock, coolify, serves_new_at=250.0)
    assert 240.0 <= clock[0] <= 242.0
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [])
    with pytest.raises(TimeoutError):
        _converge(clock, coolify, serves_new_at=10**9, grace=0.0)
    assert 240.0 <= clock[0] <= 242.0


def test_terminal_failure_while_queued_fails_fast() -> None:
    clock = [0.0]
    coolify = _TimelineCoolify(clock, [(30.0, "failed")])
    with pytest.raises(RuntimeError, match="failed"):
        _converge(clock, coolify, serves_new_at=10**9)
    assert clock[0] < 35.0


def test_readiness_arriving_after_the_hard_deadline_is_rejected() -> None:
    """A blocking probe that starts inside the budget but returns after it must not pass."""
    clock = [0.0]

    def slow_probe(_u: str) -> tuple[int, dict[str, Any] | None]:
        if clock[0] >= 535.0:
            clock[0] += 10.0  # the HTTP call itself blocks past the 540s cap
            return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}
        return 200, {"source_sha": SHA_A, "image_digest": DIGEST_A}

    coolify = _TimelineCoolify(clock, [])  # queued forever: credit reaches the 300s cap
    with pytest.raises(TimeoutError):
        wait_for_health_convergence(
            health_url="https://dev.example/health/ready",
            expected_sha=SHA_B,
            expected_digest=DIGEST_B,
            client=coolify,  # type: ignore[arg-type]
            deployment_uuid="dep-1",
            timeout_seconds=240.0,
            queue_grace_seconds=300.0,
            probe=slow_probe,
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic=lambda: clock[0],
        )
    assert clock[0] > 540.0


def test_slow_coolify_status_request_cannot_push_probe_past_the_hard_deadline() -> None:
    """A status request that blocks across the 540s cap must stop before any probe."""
    clock = [0.0]
    probe_starts: list[float] = []

    class _SlowStatusCoolify(_TimelineCoolify):
        def request(self, method: str, path: str, payload: Any = None) -> Any:
            if clock[0] >= 535.0:
                clock[0] += 30.0  # the status call blocks past the cap
            return super().request(method, path, payload)

    def probe(_u: str) -> tuple[int, dict[str, Any] | None]:
        probe_starts.append(clock[0])
        return 200, {"source_sha": SHA_B, "image_digest": DIGEST_B}

    coolify = _SlowStatusCoolify(clock, [])  # queued forever: credit reaches the 300s cap
    with pytest.raises(TimeoutError):
        wait_for_health_convergence(
            health_url="https://dev.example/health/ready",
            expected_sha=SHA_B,
            expected_digest=DIGEST_B,
            client=coolify,  # type: ignore[arg-type]
            deployment_uuid="dep-1",
            timeout_seconds=240.0,
            queue_grace_seconds=300.0,
            probe=lambda u: (
                (200, {"source_sha": SHA_A, "image_digest": DIGEST_A})
                if clock[0] < 535.0
                else probe(u)
            ),
            sleep=lambda s: clock.__setitem__(0, clock[0] + s),
            monotonic=lambda: clock[0],
        )
    assert probe_starts == []


def test_health_probe_identifies_itself_instead_of_the_banned_urllib_agent() -> None:
    sent: list[Any] = []

    def urlopen(request: Any, timeout: float) -> Any:
        sent.append(request)
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), None)

    assert probe_health("https://datatalks.club/health/ready", urlopen=urlopen) == (403, None)
    assert sent[0].get_header("User-agent").startswith("dtc-coolify-promote/")
