"""Reconcile pending Slack requests from members who are already in Slack."""

from __future__ import annotations

import click

from dtc_cli.client import APIError, get_client
from dtc_cli.output import emit

API = "/api/v1/admin/slack/reconciliation/already-members"


@click.group()
def reconcile() -> None:
    """Preview or apply already-member reconciliation of pending requests."""


@reconcile.command("preview")
@click.option("--after", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
def preview(after: int, limit: int) -> None:
    """Read-only: list who would be reconciled and why others are left alone.

    The output carries eligible_count and scope_token; pass both to `apply`.
    """
    emit(get_client().get(API, params={"after": after, "limit": limit}))


@reconcile.command("apply")
@click.option("--expected-count", type=click.IntRange(min=0), required=True)
@click.option("--scope-token", required=True, help="The scope_token printed by `preview`.")
@click.option("--yes", is_flag=True, help="Confirm the previewed scope.")
@click.option("--idempotency-key", help="Reuse a key when retrying the same confirmation.")
def apply(expected_count: int, scope_token: str, yes: bool, idempotency_key: str | None) -> None:
    """Mark exactly the previewed requests as already joined (no mail, no approval)."""
    if not yes:
        raise click.UsageError("Pass --yes to confirm the previewed scope.")
    try:
        result = get_client().post(
            API,
            json_body={
                "confirmed": True,
                "expected_count": expected_count,
                "scope_token": scope_token,
            },
            idempotency_key=idempotency_key,
        )
    except APIError as exc:
        raise click.ClickException(str(exc)) from exc
    emit(result)
