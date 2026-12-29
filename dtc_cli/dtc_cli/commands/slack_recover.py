"""Recover the DTC Slack invite of one approved applicant after a destination failure."""

from __future__ import annotations

import os
import sys
from uuid import UUID

import click
from community_base.device_login import DeviceLoginError

from dtc_cli.client import APIError, DtcClient
from dtc_cli.commands.auth import device_credential
from dtc_cli.commands.slack_auth import (
    RECOVERY_DEVICE_LABEL,
    REVIEW_PERMISSION,
    STUDIO_ACCESS,
    Credential,
    SlackProfile,
    _fits,
    _same_file,
    describe_refusal,
    device_slack_profile,
    refusal,
)
from dtc_cli.config import (
    SLACK_RECOVERY_PURPOSE,
    ConfigError,
    profile_path,
    read_profile,
    slack_origin,
    slack_recovery_profile_path,
    slack_reviewer_profile_path,
    write_profile,
)
from dtc_cli.output import emit

API = "/api/v1/admin/slack/recovery/invites"
PREVIEW_SCOPE = "slack.invite_recovery.preview"
_PROBE_APPLICATION_ID = str(UUID(int=0))


def _recovery_profile(url: str | None = None) -> SlackProfile:
    path = slack_recovery_profile_path()
    token = os.getenv("DTC_TOKEN")
    try:
        default = read_profile()
        if device := device_slack_profile(url, default, legacy_path=path):
            return device
        recovery = {} if token else read_profile(path)
        origin = slack_origin(url, recovery, default)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    if token:
        return SlackProfile(Credential(origin, "DTC_TOKEN", "token"), DtcClient(origin, token))
    if _fits(recovery, origin):
        used = Credential(origin, str(path), "recovery")
        return SlackProfile(used, DtcClient(origin, recovery["token"]))
    if _fits(default, origin):
        used = Credential(origin, str(profile_path()), "default")
        return SlackProfile(used, DtcClient(origin, default["token"]))
    raise click.ClickException(
        f"No invite recovery credential for {origin}. "
        f"Run 'dtc login --url {origin}' or set DTC_TOKEN."
    )


def _prove_preview(client: DtcClient) -> None:
    # The API authorizes the scoped lookup before it checks whether the application exists.
    try:
        client.get(API, params={"application_id": _PROBE_APPLICATION_ID})
    except APIError as exc:
        if (exc.status_code, exc.code, exc.detail) != (
            404,
            "not_found",
            "The application was not found.",
        ):
            raise


def _report_profile(used: Credential, *, status: str) -> None:
    result = {
        "status": status,
        "url": used.origin,
        "profile": None if used.kind == "token" else used.source,
        "profile_kind": used.kind,
        "required_scope": PREVIEW_SCOPE,
        "preview_scope": "ok",
    }
    if status == "authenticated" and os.getenv("DTC_TOKEN"):
        result["note"] = "DTC_TOKEN is set. Unset it to use the saved recovery profile."
    emit(result)


@click.group()
def recover() -> None:
    """Preview or send one fresh account-bound DTC invite to an approved applicant."""


@recover.command("login")
@click.option("--url", help="Target origin.")
@click.option("--token-stdin", is_flag=True, help="Read a recovery credential from stdin.")
def login(url: str | None, token_stdin: bool) -> None:
    """Sign in for invite recovery and verify preview access before saving."""
    path = slack_recovery_profile_path()
    try:
        default, recovery = read_profile(), read_profile(path)
        origin = slack_origin(url, recovery, default)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    if any(_same_file(path, other) for other in (profile_path(), slack_reviewer_profile_path())):
        raise click.ClickException("The recovery profile must be separate from other profiles.")
    if path.exists() and recovery.get("purpose") != SLACK_RECOVERY_PURPOSE:
        raise click.ClickException(f"{path} belongs to another profile. Move it before signing in.")
    if token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise click.ClickException("No token received on stdin.")
    else:
        click.echo(
            f"Approve the device in Studio as active staff with {STUDIO_ACCESS} and "
            f"{REVIEW_PERMISSION}.",
            err=True,
        )
        try:
            token = str(device_credential(origin, RECOVERY_DEVICE_LABEL)["token"])
        except DeviceLoginError as exc:
            raise click.ClickException(str(exc)) from exc
    try:
        _prove_preview(DtcClient(origin, token))
    except APIError as exc:
        fresh = Credential(origin, "the new credential", "new")
        raise click.ClickException(
            describe_refusal(exc, PREVIEW_SCOPE, credential=fresh, unsaved=True)
        ) from exc
    saved = write_profile({"url": origin, "token": token, "purpose": SLACK_RECOVERY_PURPOSE}, path)
    _report_profile(Credential(origin, str(saved), "recovery"), status="authenticated")


@recover.command("whoami")
@click.option("--url", help="Target origin.")
def whoami(url: str | None) -> None:
    """Verify invite recovery preview access without printing application data."""
    profile = _recovery_profile(url)
    with refusal(PREVIEW_SCOPE, profile.credential):
        _prove_preview(profile.client)
    _report_profile(profile.credential, status="verified")


@recover.command("preview")
@click.option("--application-id", type=click.UUID, help="Read back exactly one application.")
@click.option("--after", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
def preview(application_id: UUID | None, after: int, limit: int) -> None:
    """Read-only: who could get a fresh invite and why others cannot.

    Each eligible row carries its own scope_token; pass it to `apply`.
    `open_review_requests` lists applicants who pressed "Request manual addition"
    and still need an invitation. `invited_review_requests` lists those with a
    pending Slack invitation.
    """
    params: dict[str, str | int] = {"after": after, "limit": limit}
    if application_id is not None:
        params["application_id"] = str(application_id)
    profile = _recovery_profile()
    with refusal(PREVIEW_SCOPE, profile.credential):
        result = profile.client.get(API, params=params)
    emit(result)


@recover.command("apply")
@click.argument("application_id", type=click.UUID)
@click.option("--scope-token", required=True, help="The row's scope_token from `preview`.")
@click.option("--yes", is_flag=True, help="Confirm sending to the previewed applicant.")
@click.option(
    "--idempotency-key",
    help="Defaults to a key derived from the application and scope token, so a retry replays.",
)
def apply(application_id: UUID, scope_token: str, yes: bool, idempotency_key: str | None) -> None:
    """Invalidate the old invite, mint one fresh invite and enqueue its email."""
    if not yes:
        raise click.UsageError("Pass --yes to confirm sending to the previewed applicant.")
    profile = _recovery_profile()
    with refusal("slack.invite_recovery.apply", profile.credential):
        result = profile.client.post(
            API,
            json_body={
                "application_id": str(application_id),
                "confirmed": True,
                "scope_token": scope_token,
            },
            idempotency_key=idempotency_key
            or f"slack-invite-recovery:{application_id}:{scope_token[:16]}",
        )
    emit(result)
