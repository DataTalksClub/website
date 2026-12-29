"""Exact-email erasure commands for operators with the privacy scopes.

``dtc privacy erasure`` exports, then erases, website records through the
management API.
``dtc privacy cmp`` erases the same person from the retained legacy CMP
database. ``dtc privacy backup`` takes the fresh, verified backup that every
``apply`` requires first.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any

import click

from dtc_cli import cmp_erasure, privacy_backup
from dtc_cli.client import get_client
from dtc_cli.config import ConfigError, read_profile, resolve_origin
from dtc_cli.output import emit

_ERASURE_API = "/api/v1/admin/privacy/erasure"
_email_option = click.option(
    "--email",
    prompt="Exact email",
    hide_input=True,
    help="One exact address. Omit to enter it without echo.",
)
_preview_token_option = click.option(
    "--preview-token",
    prompt="Preview token",
    hide_input=True,
    help="Token from preview. Omit to enter it without echo.",
)
_export_token_option = click.option(
    "--export-token",
    prompt="Export token",
    hide_input=True,
    help="Token from `erasure export`. Omit to enter it without echo.",
)
_backup_option = click.option(
    "--backup-manifest",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Manifest from `dtc privacy backup` for this database, at most 6 hours old.",
)


def _erasure_client():
    if not os.getenv("DTC_TOKEN"):
        try:
            profile = read_profile()
            origin = resolve_origin()
        except ConfigError as exc:
            raise click.ClickException(str(exc)) from exc
        if profile.get("url") == origin and (token := profile.get("privacy_token")):
            return get_client(url=origin, token=token)
    return get_client()


def _fail_cleanly(func: Callable[..., Any]) -> Callable[..., Any]:
    @wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return func(*args, **kwargs)
        except (cmp_erasure.CmpErasureError, privacy_backup.BackupError) as exc:
            click.echo(json.dumps({"error": exc.code, "message": exc.message}), err=True)
            raise click.exceptions.Exit(1) from None

    return wrapper


@click.group()
def privacy() -> None:
    """Manage approved privacy requests."""


@privacy.command()
@click.option("--database", type=click.Choice(privacy_backup.DATABASES), required=True)
@click.option("--s3-prefix", default=None, help=f"Overrides ${privacy_backup.S3_PREFIX_ENV}.")
@click.option("--restore-image", default=privacy_backup.DEFAULT_RESTORE_IMAGE, show_default=True)
@click.option("--keep-local", is_flag=True, help="Keep the local dump (contains personal data).")
@_fail_cleanly
def backup(database: str, s3_prefix: str | None, restore_image: str, keep_local: bool) -> None:
    """Take a fresh dump, copy it to S3 and verify a test restore."""
    path, manifest = privacy_backup.create_backup(
        database, s3_prefix=s3_prefix, restore_image=restore_image, keep_local=keep_local
    )
    emit({"manifest": str(path), **manifest}, "json")


@privacy.group()
def erasure() -> None:
    """Preview, apply, and verify one website erasure."""


@erasure.command()
@_email_option
def preview(email: str) -> None:
    """Show match counts and issue a short-lived preview token."""
    emit(
        _erasure_client().post(
            f"{_ERASURE_API}/inspect", json_body={"email": email, "mode": "preview"}
        ),
        "json",
    )


def _write_private(path: Path, data: bytes) -> None:
    """Create ``path`` exclusively with owner-only permissions."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


@erasure.command("export")
@_email_option
@click.option(
    "--output",
    "output",
    required=True,
    type=click.Path(dir_okay=False, writable=True, path_type=Path),
    help="New file (mode 0600) for the person's records. Never printed to stdout.",
)
def export_records(email: str, output: Path) -> None:
    """Write the person's approved website records to a file.

    Stdout shows only counts, exclusions, unsupported sources, the file's
    SHA-256 and the export token that `erasure apply` requires.
    """
    if output.exists():
        raise click.UsageError(f"{output} exists; choose a new file.")
    result = _erasure_client().post(f"{_ERASURE_API}/export", json_body={"email": email})
    token = result.pop("export_token")
    data = json.dumps(result, indent=2, sort_keys=True).encode()
    _write_private(output, data)
    emit(
        {
            "scope": result["scope"],
            "output": str(output),
            "sha256": hashlib.sha256(data).hexdigest(),
            "counts": result["counts"],
            "exclusions": result["exclusions"],
            "unsupported_sources": result["unsupported_sources"],
            "redactions": result["redactions"],
            "export_token": token,
        },
        "json",
    )


@erasure.command()
@_email_option
@_preview_token_option
@_export_token_option
@click.option("--confirm", is_flag=True, help="Confirm the approved erasure.")
@click.option(
    "--certificates-handled",
    is_flag=True,
    help="Confirm that the referenced certificate files have been handled separately.",
)
@_backup_option
@_fail_cleanly
def apply(
    email: str,
    preview_token: str,
    export_token: str,
    confirm: bool,
    certificates_handled: bool,
    backup_manifest: str,
) -> None:
    """Erase the records covered by a current preview and export."""
    if not confirm:
        raise click.UsageError("Apply requires --confirm.")
    privacy_backup.check_manifest(backup_manifest, "website")
    result = _erasure_client().post(
        f"{_ERASURE_API}/apply",
        json_body={
            "email": email,
            "preview_token": preview_token,
            "export_token": export_token,
            "confirmed": confirm,
            "certificates_handled": certificates_handled,
        },
        idempotency_key=hashlib.sha256((preview_token + export_token).encode()).hexdigest(),
    )
    emit(result, "json")


@erasure.command()
@_email_option
def verify(email: str) -> None:
    """Check that the primary database has zero remaining matches."""
    result = _erasure_client().post(
        f"{_ERASURE_API}/inspect", json_body={"email": email, "mode": "verify"}
    )
    emit(result, "json")
    if result.get("verified") is not True:
        raise click.exceptions.Exit(1)


@privacy.group()
def cmp() -> None:
    """Preview, apply, and verify one erasure in the retained legacy CMP database.

    Needs $DTC_CMP_PSQL: a command that runs psql on the cmp database and reads
    SQL from stdin.
    """


@cmp.command("preview")
@_email_option
@_fail_cleanly
def cmp_preview(email: str) -> None:
    """Count the rows apply would delete or redact; changes nothing."""
    emit(cmp_erasure.preview(email, cmp_erasure.psql_command()), "json")


@cmp.command("apply")
@_email_option
@_preview_token_option
@click.option("--confirm", is_flag=True, help="Confirm the approved erasure.")
@click.option(
    "--allow-other-addresses",
    is_flag=True,
    help="Proceed although account-linked records use other addresses (after review).",
)
@_backup_option
@_fail_cleanly
def cmp_apply(
    email: str,
    preview_token: str,
    confirm: bool,
    allow_other_addresses: bool,
    backup_manifest: str,
) -> None:
    """Erase the rows covered by a current preview in one transaction."""
    if not confirm:
        raise click.UsageError("Apply requires --confirm.")
    backup_ref = privacy_backup.check_manifest(backup_manifest, "cmp")
    result = cmp_erasure.apply(
        email,
        cmp_erasure.psql_command(),
        token=preview_token,
        allow_other_addresses=allow_other_addresses,
    )
    emit({**result, "backup": backup_ref}, "json")


@cmp.command("verify")
@_email_option
@_fail_cleanly
def cmp_verify(email: str) -> None:
    """Scan every text and JSON column; exit 1 if the address remains."""
    result = cmp_erasure.verify(email, cmp_erasure.psql_command())
    emit(result, "json")
    if result.get("verified") is not True:
        raise click.exceptions.Exit(1)
