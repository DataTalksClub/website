"""Website erasure commands for operators with the privacy scopes."""

from __future__ import annotations

import hashlib

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

_ERASURE_API = "/api/v1/admin/privacy/erasure"
_email_option = click.option(
    "--email",
    prompt="Exact email",
    hide_input=True,
    help="One exact address. Omit to enter it without echo.",
)


@click.group()
def privacy() -> None:
    """Manage approved website privacy requests."""


@privacy.group()
def erasure() -> None:
    """Preview, apply, and verify one website erasure."""


@erasure.command()
@_email_option
def preview(email: str) -> None:
    """Show match counts and issue a short-lived preview token."""
    emit(
        get_client().post(f"{_ERASURE_API}/inspect", json_body={"email": email, "mode": "preview"}),
        "json",
    )


@erasure.command()
@_email_option
@click.option(
    "--preview-token",
    prompt="Preview token",
    hide_input=True,
    help="Token from preview. Omit to enter it without echo.",
)
@click.option("--confirm", is_flag=True, help="Confirm the approved erasure.")
@click.option(
    "--certificates-handled",
    is_flag=True,
    help="Confirm that the referenced certificate files have been handled separately.",
)
def apply(email: str, preview_token: str, confirm: bool, certificates_handled: bool) -> None:
    """Erase the records covered by a current preview."""
    if not confirm:
        raise click.UsageError("Apply requires --confirm.")
    result = get_client().post(
        f"{_ERASURE_API}/apply",
        json_body={
            "email": email,
            "preview_token": preview_token,
            "confirmed": confirm,
            "certificates_handled": certificates_handled,
        },
        idempotency_key=hashlib.sha256(preview_token.encode()).hexdigest(),
    )
    emit(result, "json")


@erasure.command()
@_email_option
def verify(email: str) -> None:
    """Check that the primary database has zero remaining matches."""
    result = get_client().post(
        f"{_ERASURE_API}/inspect", json_body={"email": email, "mode": "verify"}
    )
    emit(result, "json")
    if result.get("verified") is not True:
        raise click.exceptions.Exit(1)
