"""Authentication commands for ``dtc`` (device login, token-stdin, logout, whoami)."""

from __future__ import annotations

import socket
import sys
from typing import Any

import click
import httpx
from community_base.device_login import DeviceLoginError, device_login

from dtc_cli.client import get_client
from dtc_cli.config import (
    DEFAULT_URL,
    ConfigError,
    clear_profile,
    profile_path,
    read_profile,
    resolve_origin,
    write_profile,
)
from dtc_cli.output import emit


def _device_login(base_url: str, label: str) -> str:
    """Run the shared community-base device login (same loop as DataOps/Dapier)."""
    with httpx.Client(timeout=30.0, follow_redirects=False) as http:
        try:
            credential = device_login(
                base_url,
                label=label,
                printer=lambda line: click.echo(line, err=True),
                client=http,
            )
        except DeviceLoginError as exc:
            raise click.ClickException(str(exc)) from exc
    return str(credential["token"])


@click.command("login")
@click.option("--url", default=None, help=f"Target origin (default: {DEFAULT_URL}).")
@click.option("--token-stdin", is_flag=True, help="Read bearer token from stdin.")
@click.option("--label", default=None, help="Device label for browser approval.")
def login_cmd(url: str | None, token_stdin: bool, label: str | None) -> None:
    """Sign in via browser device approval or --token-stdin."""
    try:
        base_url = resolve_origin(url)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    if token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise click.ClickException("No token received on stdin.")
    else:
        device_label = label or f"dtc CLI ({socket.gethostname()})"
        token = _device_login(base_url, device_label)

    # Verify token against /api/v1/admin/health
    health = get_client(url=base_url, token=token).get("/api/v1/admin/health")
    saved = write_profile({"url": base_url, "token": token})
    emit({"status": "authenticated", "url": base_url, "profile": str(saved), "health": health})


@click.command("logout")
def logout_cmd() -> None:
    """Remove saved credentials from the local profile."""
    clear_profile()
    emit({"status": "logged_out", "profile": str(profile_path())})


@click.command("whoami")
def whoami_cmd() -> None:
    """Verify current credentials against the server."""
    try:
        profile = read_profile()
        client = get_client()
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    health: dict[str, Any] = client.get("/api/v1/admin/health")
    emit(
        {
            "url": client.base_url,
            "profile": str(profile_path()),
            "configured": bool(profile),
            "health": health,
        }
    )
