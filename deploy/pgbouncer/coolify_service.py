"""Create or update a website PgBouncer as a Coolify service (intake 2c77c9e3).

Runbook: _docs/runbooks/website-pgbouncer.md.  The Coolify service compose
is rendered from ``start.sh`` next to this file, so the repository stays the
source of truth.  Credentials are copied from the consuming application's
``DATABASE_URL`` through the Coolify API and are never printed: output names
env keys, hosts and counts only.

Usage (token in a mode-600 file, API reached through the SSH tunnel):

    python3 -m deploy.pgbouncer.coolify_service render --name website-pgbouncer-dev
    python3 -m deploy.pgbouncer.coolify_service apply --name website-pgbouncer-dev \\
        --source-app wodajblzizrjunwme3ossav3 --pool-size 6 --max-db-connections 10
    python3 -m deploy.pgbouncer.coolify_service point --app wodajblzizrjunwme3ossav3 \\
        --service-host website-pgbouncer-dev            # or --direct to roll back
    python3 -m deploy.pgbouncer.coolify_service point-read --app wodajblzizrjunwme3ossav3 \\
        --service-host website-pgbouncer-dev --read-host pg-website   # or --direct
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
from urllib.parse import unquote, urlsplit, urlunsplit

IMAGE = (
    "edoburu/pgbouncer:v1.26.1-p0"
    "@sha256:488422e38cff912895d0d65d8963fcd306e6ac589a724398b6eb8e294e94d624"
)
LISTEN_PORT = 6432
START_SCRIPT = Path(__file__).with_name("start.sh")
DEFAULT_BASE = "http://127.0.0.1:18000/api/v1"
DEFAULT_TOKEN_FILE = Path.home() / "tmp/secrets/coolify-api-169.58.119.163.token"
DTC_PROD_PROJECT = "jiayjv9m9koroe8wt4b4ykhx"
CONTABO_A_SERVER = "5dbsz6pjv6wfivzz1krnvf3i"
NAME_PATTERN = re.compile(r"website-pgbouncer-[a-z0-9-]+")


def render_compose(name: str) -> str:
    """The Coolify service compose; ``name`` is also the DNS name on ``coolify``."""

    if not NAME_PATTERN.fullmatch(name):
        raise SystemExit(f"service name must match {NAME_PATTERN.pattern}")
    script = START_SCRIPT.read_text()
    if "${" in script:
        raise SystemExit("start.sh must not use braced variables: Coolify may interpolate them")
    content = "\n".join(("          " + line).rstrip() for line in script.splitlines())
    interval = "20s" if name == "website-pgbouncer-dev" else "10s"
    return f"""services:
  {name}:
    image: {IMAGE}
    entrypoint:
      - /bin/sh
      - /opt/pgb/start.sh
    restart: unless-stopped
    env_file: .env
    volumes:
      - type: bind
        source: ./start.sh
        target: /opt/pgb/start.sh
        read_only: true
        content: |
{content}
    networks:
      - coolify
    mem_limit: 256m
    cpus: 1
    ulimits:
      nofile:
        soft: 4096
        hard: 4096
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
        - psql
        - -h
        - /tmp
        - -p
        - '{LISTEN_PORT}'
        - -U
        - pgb_stats
        - -d
        - pgbouncer
        - -Atc
        - SHOW VERSION
      interval: {interval}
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


def _database_url(api: Coolify, uuid: str) -> tuple[str, str]:
    kind = _kind(api, uuid)
    url = api.envs(kind, uuid).get("DATABASE_URL", "")
    if not url.startswith(("postgres://", "postgresql://")):
        raise SystemExit(f"{kind}/{uuid} has no PostgreSQL DATABASE_URL")
    return kind, url


def apply(args: argparse.Namespace, api: Coolify) -> None:
    compose = base64.b64encode(render_compose(args.name).encode()).decode()
    existing = [s for s in api("GET", "/services") if s.get("name") == args.name]
    if args.compose_only:
        # Config change on a running PgBouncer: keep its env, then restart it
        # deliberately (see the runbook; prefer RELOAD for upstream changes).
        if not existing:
            raise SystemExit(f"no Coolify service named {args.name}")
        api("PATCH", f"/services/{existing[0]['uuid']}", {"docker_compose_raw": compose})
        print(json.dumps({"service": existing[0]["uuid"], "name": args.name, "compose": "updated"}))
        return
    if not args.source_app:
        raise SystemExit("--source-app is required unless --compose-only")
    _kind_name, url = _database_url(api, args.source_app)
    parts = urlsplit(url)
    if parts.query:
        raise SystemExit("source DATABASE_URL carries query options; refusing to guess")
    if not parts.hostname or not parts.username or parts.password is None:
        raise SystemExit("source DATABASE_URL lacks host, user or password")
    if parts.hostname.startswith("website-pgbouncer-"):
        raise SystemExit("source DATABASE_URL already points at a PgBouncer")
    env = {
        "PGB_UPSTREAM_HOST": parts.hostname,
        "PGB_UPSTREAM_PORT": str(parts.port or 5432),
        "PGB_DB_NAME": parts.path.lstrip("/"),
        "PGB_DB_USER": unquote(parts.username),
        "PGB_DB_PASSWORD": unquote(parts.password),
        "PGB_POOL_SIZE": str(args.pool_size),
        "PGB_RESERVE_POOL_SIZE": str(args.reserve_pool_size),
        "PGB_MAX_DB_CONNECTIONS": str(args.max_db_connections),
        "PGB_MAX_CLIENT_CONN": str(args.max_client_conn),
    }
    if existing:
        uuid = existing[0]["uuid"]
        api("PATCH", f"/services/{uuid}", {"docker_compose_raw": compose})
    else:
        created = api(
            "POST",
            "/services",
            {
                "name": args.name,
                "description": "PgBouncer (transaction mode) for the website primary; "
                "runbook _docs/runbooks/website-pgbouncer.md",
                "project_uuid": DTC_PROD_PROJECT,
                "environment_name": "production",
                "server_uuid": CONTABO_A_SERVER,
                "docker_compose_raw": compose,
                "instant_deploy": False,
            },
        )
        uuid = created["uuid"]
    api.set_envs("services", uuid, env)
    print(
        json.dumps(
            {
                "service": uuid,
                "name": args.name,
                "upstream": f"{env['PGB_UPSTREAM_HOST']}:{env['PGB_UPSTREAM_PORT']}",
                "database": env["PGB_DB_NAME"],
                "env_keys": sorted(env),
            }
        )
    )


def point(args: argparse.Namespace, api: Coolify) -> None:
    """Point an app's DATABASE_URL at the PgBouncer, or back at the primary.

    Takes effect on the app's next (rolling) deployment.  The upstream for
    ``--direct`` is read from the PgBouncer service env, so no address is
    typed by hand.
    """

    kind, url = _database_url(api, args.app)
    parts = urlsplit(url)
    service = [s for s in api("GET", "/services") if s.get("name") == args.service_host]
    if not service:
        raise SystemExit(f"no Coolify service named {args.service_host}")
    pgb_env = api.envs("services", service[0]["uuid"])
    if args.direct:
        host, port, mode = pgb_env["PGB_UPSTREAM_HOST"], pgb_env["PGB_UPSTREAM_PORT"], ""
    else:
        host, port, mode = args.service_host, str(LISTEN_PORT), "transaction"
    if parts.path.lstrip("/") != pgb_env["PGB_DB_NAME"]:
        raise SystemExit("app database differs from the PgBouncer database")
    userinfo = parts.netloc.rsplit("@", 1)[0]
    new_url = urlunsplit((parts.scheme, f"{userinfo}@{host}:{port}", parts.path, "", ""))
    api.set_envs(kind, args.app, {"DATABASE_URL": new_url, "DATABASE_POOL_MODE": mode})
    print(
        json.dumps(
            {
                "app": args.app,
                "kind": kind,
                "database_host": f"{host}:{port}",
                "DATABASE_POOL_MODE": mode or "(direct)",
            }
        )
    )


READ_ALIAS_SUFFIX = "_replica"
HOST_PATTERN = re.compile(r"[a-z0-9.-]+")


def point_read(args: argparse.Namespace, api: Coolify) -> None:
    """Point an app's READ_DATABASE_URL at the PgBouncer read alias, or direct.

    ``--read-host`` (and ``--read-port``) store the standby behind the alias in
    the PgBouncer service env (``PGB_READ_HOST``/``PGB_READ_PORT``) so a later
    restart renders the same alias; a running PgBouncer needs the alias line
    added and a ``RELOAD`` (runbook).  The read URL reuses the credentials of
    the app's ``DATABASE_URL``: a physical standby has the same role, and the
    PgBouncer authenticates exactly that user.  ``--direct`` points the app at
    ``PGB_READ_HOST:PGB_READ_PORT`` itself.  Takes effect on the app's next
    (rolling) deployment.
    """

    kind, url = _database_url(api, args.app)
    parts = urlsplit(url)
    service = [s for s in api("GET", "/services") if s.get("name") == args.service_host]
    if not service:
        raise SystemExit(f"no Coolify service named {args.service_host}")
    service_uuid = service[0]["uuid"]
    pgb_env = api.envs("services", service_uuid)
    if args.read_host:
        if not HOST_PATTERN.fullmatch(args.read_host):
            raise SystemExit(f"--read-host must match {HOST_PATTERN.pattern}")
        pgb_env["PGB_READ_HOST"] = args.read_host
        pgb_env["PGB_READ_PORT"] = str(args.read_port)
        api.set_envs(
            "services",
            service_uuid,
            {"PGB_READ_HOST": args.read_host, "PGB_READ_PORT": str(args.read_port)},
        )
    if not pgb_env.get("PGB_READ_HOST") or not pgb_env.get("PGB_READ_PORT"):
        raise SystemExit("PgBouncer service has no PGB_READ_HOST/PGB_READ_PORT; pass --read-host")
    database = pgb_env["PGB_DB_NAME"]
    if parts.path.lstrip("/") != database:
        raise SystemExit("app database differs from the PgBouncer database")
    if args.direct:
        host, port, name, mode = pgb_env["PGB_READ_HOST"], pgb_env["PGB_READ_PORT"], database, ""
    else:
        host, port = args.service_host, str(LISTEN_PORT)
        name, mode = database + READ_ALIAS_SUFFIX, "transaction"
    userinfo = parts.netloc.rsplit("@", 1)[0]
    new_url = urlunsplit((parts.scheme, f"{userinfo}@{host}:{port}", "/" + name, "", ""))
    api.set_envs(kind, args.app, {"READ_DATABASE_URL": new_url, "READ_DATABASE_POOL_MODE": mode})
    print(
        json.dumps(
            {
                "app": args.app,
                "kind": kind,
                "read_database": f"{host}:{port}/{name}",
                "pgbouncer_read_upstream": f"{pgb_env['PGB_READ_HOST']}:{pgb_env['PGB_READ_PORT']}",
                "READ_DATABASE_POOL_MODE": mode or "(direct)",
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
    apply_parser = commands.add_parser("apply")
    apply_parser.add_argument("--name", required=True)
    apply_parser.add_argument("--source-app")
    apply_parser.add_argument("--compose-only", action="store_true")
    apply_parser.add_argument("--pool-size", type=int, default=20)
    apply_parser.add_argument("--reserve-pool-size", type=int, default=4)
    apply_parser.add_argument("--max-db-connections", type=int, default=28)
    apply_parser.add_argument("--max-client-conn", type=int, default=400)
    point_parser = commands.add_parser("point")
    point_parser.add_argument("--app", required=True)
    point_parser.add_argument("--service-host", required=True)
    point_parser.add_argument("--direct", action="store_true")
    read_parser = commands.add_parser("point-read")
    read_parser.add_argument("--app", required=True)
    read_parser.add_argument("--service-host", required=True)
    read_parser.add_argument("--read-host")
    read_parser.add_argument("--read-port", type=int, default=5432)
    read_parser.add_argument("--direct", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "render":
        sys.stdout.write(render_compose(args.name))
        return
    api = Coolify(args.base, args.token_file.read_text().strip())
    {"apply": apply, "point": point, "point-read": point_read}[args.command](args, api)


if __name__ == "__main__":
    main()
