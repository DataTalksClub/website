"""Create or update the website shared Redis as a Coolify service (intake 758f25b5).

Runbook: _docs/runbooks/website-redis.md.  The Coolify service compose is
rendered here, so the repository stays the source of truth.  The service is
a pure cache: RDB snapshots and AOF are off, ``maxmemory`` with
``allkeys-lru`` eviction bounds it, and a lost container only costs a cold
cache because Django's ``FailOpenRedisCache`` degrades to rendering
(core/cache_backends.py, covered by core/tests/test_redis_caches.py).

Usage (token in a mode-600 file, API reached through the SSH tunnel):

    python3 -m deploy.redis.coolify_service render --name website-redis
    python3 -m deploy.redis.coolify_service apply --name website-redis
    python3 -m deploy.redis.coolify_service point --app d18vjytnnuq6xyzi71ulnnhk

``point`` sets ``CACHE_REDIS_URL`` to ``redis://<name>:6379/0``; the
anonymous page cache derives DB 1 from it
(core/cache_backends.py::_derive_anonymous_pages_redis_url).  Takes effect
on the app's next (rolling) deployment.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

IMAGE = "redis:7.4-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe"
LISTEN_PORT = 6379
DEFAULT_BASE = "http://127.0.0.1:18000/api/v1"
DEFAULT_TOKEN_FILE = Path.home() / "tmp/secrets/coolify-api-169.58.119.163.token"
DTC_PROD_PROJECT = "jiayjv9m9koroe8wt4b4ykhx"
CONTABO_A_SERVER = "5dbsz6pjv6wfivzz1krnvf3i"
NAME_PATTERN = re.compile(r"website-redis(-[a-z0-9-]+)?")

#: Container limit; redis ``maxmemory`` sits below it so the kernel OOM killer
#: never fires first.  Live usage Dec 2026 is ~0.7 GiB (see the runbook
#: memory budget, intake 758f25b5 AC4).
MEM_LIMIT = "2560m"
REDIS_MAXMEMORY = "2gb"
REDIS_MAXMEMORY_POLICY = "allkeys-lru"


def redis_command(maxmemory: str = REDIS_MAXMEMORY) -> list[str]:
    """Pure-cache server flags: no persistence, bounded LRU eviction."""

    return [
        "redis-server",
        "--save",
        "",
        "--appendonly",
        "no",
        "--maxmemory",
        maxmemory,
        "--maxmemory-policy",
        REDIS_MAXMEMORY_POLICY,
        "--loglevel",
        "warning",
    ]


def render_compose(
    name: str,
    *,
    mem_limit: str = MEM_LIMIT,
    maxmemory: str = REDIS_MAXMEMORY,
    cpus: float = 1,
) -> str:
    """The Coolify service compose; ``name`` is also the DNS name on ``coolify``."""

    if not NAME_PATTERN.fullmatch(name):
        raise SystemExit(f"service name must match {NAME_PATTERN.pattern}")
    command = "\n".join(f"      - {part!r}" for part in redis_command(maxmemory))
    return f"""services:
  {name}:
    image: {IMAGE}
    command:
{command}
    restart: unless-stopped
    networks:
      - coolify
    mem_limit: {mem_limit}
    cpus: {cpus}
    stop_grace_period: 30s
    logging:
      driver: json-file
      options:
        max-size: 10m
        max-file: '3'
    labels:
      traefik.enable: 'false'
    healthcheck:
      test:
        - CMD
        - redis-cli
        - ping
      interval: 10s
      timeout: 5s
      retries: 3
      start_period: 10s
networks:
  coolify:
    external: true
"""


class Coolify:
    def __init__(self, base: str, token: str) -> None:
        self.base = base.rstrip("/")
        self.token = token

    def __call__(self, method: str, path: str, payload: object = None) -> Any:
        request = urllib.request.Request(
            self.base + path,
            method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            body = response.read()
        return json.loads(body) if body else {}

    def envs(self, kind: str, uuid: str) -> dict[str, str]:
        return {
            row["key"]: row.get("value") or ""
            for row in self("GET", f"/{kind}/{uuid}/envs")
            if not row.get("is_preview")
        }

    def set_envs(self, kind: str, uuid: str, values: dict[str, str]) -> None:
        self(
            "PATCH",
            f"/{kind}/{uuid}/envs/bulk",
            {
                "data": [
                    {"key": key, "value": value, "is_literal": True, "is_preview": False}
                    for key, value in sorted(values.items())
                ]
            },
        )


def _kind(api: Coolify, uuid: str) -> str:
    """Website apps are Coolify applications; the worker is a service."""

    try:
        api("GET", f"/applications/{uuid}")
        return "applications"
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    api("GET", f"/services/{uuid}")
    return "services"


def _service_by_name(api: Coolify, name: str) -> dict[str, Any]:
    matches = [s for s in api("GET", "/services") if s.get("name") == name]
    if not matches:
        raise SystemExit(f"no Coolify service named {name}")
    return matches[0]


def apply(args: argparse.Namespace, api: Coolify) -> None:
    compose = base64.b64encode(
        render_compose(args.name, mem_limit=args.mem_limit, maxmemory=args.maxmemory).encode()
    ).decode()
    existing = [s for s in api("GET", "/services") if s.get("name") == args.name]
    if existing:
        uuid = existing[0]["uuid"]
        api("PATCH", f"/services/{uuid}", {"docker_compose_raw": compose})
    else:
        created = api(
            "POST",
            "/services",
            {
                "name": args.name,
                "description": "Shared Redis cache for the website (default + "
                "anonymous page cache); runbook _docs/runbooks/website-redis.md",
                "project_uuid": DTC_PROD_PROJECT,
                "environment_name": "production",
                "server_uuid": CONTABO_A_SERVER,
                "docker_compose_raw": compose,
                "instant_deploy": False,
            },
        )
        uuid = created["uuid"]
    print(
        json.dumps(
            {"service": uuid, "name": args.name, "compose": "updated" if existing else "created"}
        )
    )


def point(args: argparse.Namespace, api: Coolify) -> None:
    """Point an app's CACHE_REDIS_URL at the Redis service (or back to LocMem).

    Takes effect on the app's next (rolling) deployment.  ``--direct`` clears
    the variable so the app falls back to LocMemCache + DatabaseCache.
    """

    kind = _kind(api, args.app)
    _service_by_name(api, args.service_host)
    value = "" if args.direct else f"redis://{args.service_host}:{LISTEN_PORT}/0"
    api.set_envs(kind, args.app, {"CACHE_REDIS_URL": value})
    print(
        json.dumps(
            {
                "app": args.app,
                "kind": kind,
                "CACHE_REDIS_URL": value or "(cleared: LocMem + DatabaseCache)",
            }
        )
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default=os.environ.get("COOLIFY_API", DEFAULT_BASE))
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)
    commands = parser.add_subparsers(dest="command", required=True)
    render = commands.add_parser("render")
    render.add_argument("--name", required=True)
    render.add_argument("--mem-limit", default=MEM_LIMIT)
    render.add_argument("--maxmemory", default=REDIS_MAXMEMORY)
    apply_parser = commands.add_parser("apply")
    apply_parser.add_argument("--name", required=True)
    apply_parser.add_argument("--mem-limit", default=MEM_LIMIT)
    apply_parser.add_argument("--maxmemory", default=REDIS_MAXMEMORY)
    point_parser = commands.add_parser("point")
    point_parser.add_argument("--app", required=True)
    point_parser.add_argument("--service-host", default="website-redis")
    point_parser.add_argument("--direct", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "render":
        sys.stdout.write(
            render_compose(args.name, mem_limit=args.mem_limit, maxmemory=args.maxmemory)
        )
        return
    api = Coolify(args.base, args.token_file.read_text().strip())
    {"apply": apply, "point": point}[args.command](args, api)


if __name__ == "__main__":
    main()
