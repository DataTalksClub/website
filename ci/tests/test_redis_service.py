"""The website shared-Redis Coolify service renders from deploy/redis (intake 758f25b5)."""

from __future__ import annotations

import pytest
import yaml

from deploy.redis.coolify_service import (
    IMAGE,
    MEM_LIMIT,
    REDIS_MAXMEMORY,
    REDIS_MAXMEMORY_POLICY,
    redis_command,
    render_compose,
)


def test_image_is_pinned_by_digest() -> None:
    assert IMAGE.startswith("redis:7.")
    assert "@sha256:" in IMAGE


def test_compose_has_limits_eviction_policy_and_health_check() -> None:
    compose = yaml.safe_load(render_compose("website-redis"))
    service = compose["services"]["website-redis"]

    assert service["image"] == IMAGE
    command = service["command"]
    assert command[:2] == ["redis-server", "--save"]
    assert "--appendonly" in command and "no" in command
    assert f"{REDIS_MAXMEMORY}" in command
    assert command[command.index("--maxmemory-policy") + 1] == REDIS_MAXMEMORY_POLICY
    assert service["mem_limit"] == MEM_LIMIT
    assert service["healthcheck"]["test"] == ["CMD", "redis-cli", "ping"]
    assert service["networks"] == ["coolify"]
    assert compose["networks"]["coolify"]["external"] is True


def test_compose_exposes_nothing_and_disables_traefik() -> None:
    compose = yaml.safe_load(render_compose("website-redis"))
    service = compose["services"]["website-redis"]

    assert "ports" not in service
    assert service["labels"]["traefik.enable"] == "false"


def test_redis_command_is_a_pure_cache() -> None:
    command = redis_command()

    assert command[command.index("--save") + 1] == ""
    assert command[command.index("--appendonly") + 1] == "no"


@pytest.mark.parametrize("name", ["redis", "website-redis-", "website-redis-X"])
def test_service_name_is_a_unique_coolify_dns_name(name: str) -> None:
    with pytest.raises(SystemExit):
        render_compose(name)


def test_dev_variant_renders_with_smaller_limits() -> None:
    compose = yaml.safe_load(
        render_compose("website-redis-dev", mem_limit="256m", maxmemory="128mb")
    )
    service = compose["services"]["website-redis-dev"]

    assert service["mem_limit"] == "256m"
    assert "128mb" in service["command"]
