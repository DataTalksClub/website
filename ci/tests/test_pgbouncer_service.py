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
