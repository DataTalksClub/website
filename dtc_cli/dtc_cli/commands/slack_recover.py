"""Recover the DTC Slack invite of one approved applicant after a destination failure."""

from __future__ import annotations

from uuid import UUID

import click

from dtc_cli.commands.slack_auth import operator_profile, refusal
from dtc_cli.output import emit

API = "/api/v1/admin/slack/recovery/invites"


@click.group()
def recover() -> None:
    """Preview or send one fresh account-bound DTC invite to an approved applicant."""


@recover.command("preview")
@click.option("--application-id", type=click.UUID, help="Read back exactly one application.")
@click.option("--after", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
def preview(application_id: UUID | None, after: int, limit: int) -> None:
    """Read-only: who could get a fresh invite and why others cannot.

    Each eligible row carries its own scope_token; pass it to `apply`.
    """
    params: dict[str, str | int] = {"after": after, "limit": limit}
    if application_id is not None:
        params["application_id"] = str(application_id)
    profile = operator_profile()
    with refusal("slack.invite_recovery.preview", profile.credential):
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
    profile = operator_profile()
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
