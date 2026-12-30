"""The website PgBouncer Coolify service renders from start.sh (intake 2c77c9e3)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml

from deploy.pgbouncer.coolify_service import IMAGE, START_SCRIPT, render_compose


def test_compose_embeds_start_script_with_health_check_and_limits() -> None:
    compose = yaml.safe_load(render_compose("website-pgbouncer-dev"))
    service = compose["services"]["website-pgbouncer-dev"]

    assert service["image"] == IMAGE
    assert "@sha256:" in service["image"]
    assert service["volumes"][0]["content"].rstrip() == START_SCRIPT.read_text().rstrip()
    assert service["healthcheck"]["test"][-1] == "SHOW VERSION"
    assert service["mem_limit"] == "256m"
    assert service["cpus"] == 1
    assert service["networks"] == ["coolify"]
    assert compose["networks"]["coolify"]["external"] is True


@pytest.mark.parametrize(
    ("name", "interval"),
    [("website-pgbouncer-dev", "20s"), ("website-pgbouncer-prod", "10s")],
)
def test_only_dev_gets_the_slower_healthcheck_interval(name: str, interval: str) -> None:
    compose = yaml.safe_load(render_compose(name))

    assert compose["services"][name]["healthcheck"]["interval"] == interval


def test_start_script_is_posix_sh_without_braced_variables() -> None:
    script = START_SCRIPT.read_text()

    assert "${" not in script
    subprocess.run(["sh", "-n", str(START_SCRIPT)], check=True)


@pytest.mark.parametrize("name", ["pgbouncer", "website-pgbouncer-", "website-pgbouncer-X"])
def test_service_name_is_a_unique_coolify_dns_name(name: str) -> None:
    with pytest.raises(SystemExit):
        render_compose(name)


def test_start_script_is_executable() -> None:
    assert Path(START_SCRIPT).stat().st_mode & 0o111


_BASE_ENV = {
    "PGB_UPSTREAM_HOST": "pg-primary-old",
    "PGB_UPSTREAM_PORT": "5432",
    "PGB_DB_NAME": "website",
    "PGB_DB_USER": "website_app",
    "PGB_DB_PASSWORD": "not-a-secret",
    "PGB_POOL_SIZE": "16",
    "PGB_RESERVE_POOL_SIZE": "4",
    "PGB_MAX_DB_CONNECTIONS": "24",
    "PGB_MAX_CLIENT_CONN": "400",
}


def _render(tmp_path: Path, **extra: str) -> subprocess.CompletedProcess[str]:
    """Run start.sh with a stub ``pgbouncer`` that prints the rendered files."""

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "pgbouncer"
    stub.write_text('#!/bin/sh\ncat "$1"\necho ---hba---\ncat "$(dirname "$1")/hba.conf"\n')
    stub.chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "PGB_CONF_DIR": str(tmp_path / "conf")}
    return subprocess.run(
        ["sh", str(START_SCRIPT)],
        env={**env, **_BASE_ENV, **extra},
        capture_output=True,
        text=True,
    )


def test_without_read_host_no_read_alias_is_served(tmp_path: Path) -> None:
    result = _render(tmp_path)

    assert result.returncode == 0, result.stderr
    assert "website_replica" not in result.stdout
    assert "host website,website_session all 0.0.0.0/0 scram-sha-256" in result.stdout


def test_read_alias_serves_the_standby_with_the_same_database_name(tmp_path: Path) -> None:
    result = _render(tmp_path, PGB_READ_HOST="pg-website", PGB_READ_PORT="5432")

    assert result.returncode == 0, result.stderr
    ini, hba = result.stdout.split("---hba---")
    databases = ini.split("[pgbouncer]")[0]
    assert (
        "website_replica = dbname=website host=pg-website port=5432 pool_size=16 "
        "min_pool_size=0 reserve_pool_size=4"
    ) in databases
    assert "host website,website_session,website_replica all 0.0.0.0/0 scram-sha-256" in hba


def test_cutover_and_rollback_rewrites_never_touch_the_read_alias(tmp_path: Path) -> None:
    """machine-management cutover.sh/rollback.sh sed "host=H port=P dbname=D "."""

    result = _render(tmp_path, PGB_READ_HOST="pg-website", PGB_READ_PORT="5432")
    lines = result.stdout.split("[pgbouncer]")[0].splitlines()

    cutover = [line for line in lines if "host=pg-primary-old port=5432 dbname=website " in line]
    rollback = [line for line in lines if "host=pg-website port=5432 dbname=website " in line]
    assert [line.split(" = ")[0] for line in cutover] == ["website", "website_session"]
    assert rollback == []


@pytest.mark.parametrize(
    "extra",
    [
        {"PGB_READ_HOST": "pg-website"},
        {"PGB_READ_PORT": "5432"},
        {"PGB_READ_HOST": "pg website", "PGB_READ_PORT": "5432"},
        {"PGB_READ_HOST": "pg-website", "PGB_READ_PORT": "54x"},
    ],
)
def test_incomplete_or_unsafe_read_settings_refuse_to_start(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    result = _render(tmp_path, **extra)

    assert result.returncode == 64
    assert "PGB_READ_" in result.stderr


@pytest.mark.parametrize(
    "extra",
    [
        {"PGB_UPSTREAM_HOST": "10.100.0.2"},
        {"PGB_READ_HOST": "10.100.0.2", "PGB_READ_PORT": "5432"},
    ],
)
def test_production_database_is_never_served_from_the_retired_primary(
    tmp_path: Path, extra: dict[str, str]
) -> None:
    """15 Dec 2026: a recreate with this stale upstream wrote to the old database."""

    result = _render(tmp_path, **extra)

    assert result.returncode == 64
    assert "retired website primary" in result.stderr
    assert result.stdout == ""


def test_staging_database_may_still_live_on_the_shared_instance(tmp_path: Path) -> None:
    result = _render(tmp_path, PGB_DB_NAME="website_dev", PGB_UPSTREAM_HOST="10.100.0.2")

    assert result.returncode == 0, result.stderr
    assert "website_dev = host=10.100.0.2 port=5432 dbname=website_dev " in result.stdout


def test_stale_pidfile_is_removed_before_exec(tmp_path: Path) -> None:
    """Unclean container restarts leave pgbouncer.pid behind and must not crash-loop."""

    conf = tmp_path / "conf"
    conf.mkdir()
    pidfile = conf / "pgbouncer.pid"
    pidfile.write_text("1\n")

    result = _render(tmp_path)

    assert result.returncode == 0, result.stderr
    assert not pidfile.exists()


class _FakeCoolify:
    def __init__(self) -> None:
        self.env = {
            ("applications", "app1"): {
                "DATABASE_URL": "postgresql://website_app:pw@website-pgbouncer-prod:6432/website",
                "READ_DATABASE_URL": "postgresql://website_app:pw@pg-standby-shared:5432/website",
            },
            ("services", "svc1"): {"PGB_DB_NAME": "website"},
        }

    def __call__(self, method: str, path: str, payload: object = None) -> object:
        if path == "/applications/app1":
            return {}
        if path == "/services":
            return [{"name": "website-pgbouncer-prod", "uuid": "svc1"}]
        raise AssertionError(path)

    def envs(self, kind: str, uuid: str) -> dict[str, str]:
        return dict(self.env[(kind, uuid)])

    def set_envs(self, kind: str, uuid: str, values: dict[str, str]) -> None:
        self.env[(kind, uuid)].update(values)


def _point_read(api: _FakeCoolify, *argv: str) -> None:
    import argparse

    from deploy.pgbouncer.coolify_service import point_read

    parser = argparse.ArgumentParser()
    parser.add_argument("--read-host")
    parser.add_argument("--read-port", type=int, default=5432)
    parser.add_argument("--direct", action="store_true")
    args = parser.parse_args(list(argv))
    args.app, args.service_host = "app1", "website-pgbouncer-prod"
    point_read(args, api)  # type: ignore[arg-type]


def test_point_read_moves_reads_to_the_alias_and_back(capsys: pytest.CaptureFixture[str]) -> None:
    api = _FakeCoolify()

    _point_read(api, "--read-host", "pg-website")

    app = api.env[("applications", "app1")]
    assert api.env[("services", "svc1")]["PGB_READ_HOST"] == "pg-website"
    assert api.env[("services", "svc1")]["PGB_READ_PORT"] == "5432"
    assert app["READ_DATABASE_URL"] == (
        "postgresql://website_app:pw@website-pgbouncer-prod:6432/website_replica"
    )
    assert app["READ_DATABASE_POOL_MODE"] == "transaction"

    _point_read(api, "--direct")

    assert app["READ_DATABASE_URL"] == "postgresql://website_app:pw@pg-website:5432/website"
    assert app["READ_DATABASE_POOL_MODE"] == ""
    assert "pw" not in capsys.readouterr().out


def test_point_read_requires_a_read_host() -> None:
    with pytest.raises(SystemExit, match="PGB_READ_HOST"):
        _point_read(_FakeCoolify())
