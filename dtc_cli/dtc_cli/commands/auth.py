"""Authentication commands for ``dtc`` (device login, token-stdin, logout, whoami)."""

from __future__ import annotations

import socket
import sys
from typing import Any

import click
from community_base.device_login import DeviceLoginError, device_login

from dtc_cli.client import get_client, make_http_client
from dtc_cli.config import (
    DEFAULT_URL,
    ConfigError,
    clear_profile,
    clear_slack_recovery_profile,
    clear_slack_reviewer_profile,
    profile_path,
    read_profile,
    resolve_origin,
    write_profile,
)
from dtc_cli.output import emit


def device_credential(base_url: str, label: str) -> dict:
    """Run the shared community-base device login (same loop as DataOps/Dapier).

    The label is shown on the approval page, and the approving server may mint
    a narrower credential for a label it knows (``dtc slack login``).
    """
    with make_http_client(base_url) as http:
        return device_login(
            base_url,
            label=label,
            printer=lambda line: click.echo(line, err=True),
            client=http,
        )


def _device_login(base_url: str, label: str) -> dict:
    try:
        return device_credential(base_url, label)
    except DeviceLoginError as exc:
        raise click.ClickException(str(exc)) from exc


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

    profile = {"url": base_url}
    if token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise click.ClickException("No token received on stdin.")
    else:
        device_label = label or f"dtc CLI ({socket.gethostname()})"
        credential = _device_login(base_url, device_label)
        token = str(credential["token"])
        if credential.get("slack_operator") is True:
            profile["slack_operator"] = "true"
            if slack_token := credential.get("slack_token"):
                profile["slack_token"] = str(slack_token)
        if privacy_token := credential.get("privacy_token"):
            profile["privacy_token"] = str(privacy_token)

    # Verify token against /api/v1/admin/health
    health = get_client(url=base_url, token=token).get("/api/v1/admin/health")
    saved = write_profile({**profile, "token": token})
    emit({"status": "authenticated", "url": base_url, "profile": str(saved), "health": health})


@click.command("logout")
def logout_cmd() -> None:
    """Remove saved credentials from the default, Slack reviewer and recovery profiles."""
    clear_profile()
    slack_profile = clear_slack_reviewer_profile()
    result: dict[str, object] = {"status": "logged_out", "profile": str(profile_path())}
    if slack_profile is not None:
        result["slack_profile"] = str(slack_profile)
    recovery_profile = clear_slack_recovery_profile()
    if recovery_profile is not None:
        result["slack_recovery_profile"] = str(recovery_profile)
    emit(result)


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
