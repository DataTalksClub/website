"""Slack reviewer sign-in, profile selection and actionable refusals.

Every ``dtc slack`` command goes through here. ``applications`` and ``whoami``
pick their credential (an explicit ``DTC_TOKEN``, then the Slack reviewer
profile, then the default profile); ``recover`` and ``reconcile`` keep the
credential of the other ``dtc`` commands. All of them turn the server's exact
``permission_denied`` into the authorized way forward. A network or edge
failure is never read as an authorization answer.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import click
from community_base.device_login import DeviceLoginError

from dtc_cli.client import (
    APIError,
    DtcClient,
    EdgeBlockedError,
    PermissionDeniedError,
    TransportError,
)
from dtc_cli.commands.auth import device_credential
from dtc_cli.config import (
    DEFAULT_URL,
    SLACK_REVIEWER_PURPOSE,
    ConfigError,
    profile_path,
    read_slack_profiles,
    resolve_credentials,
    slack_origin,
    slack_reviewer_profile_path,
    write_profile,
)
from dtc_cli.output import emit

#: The device label the approving server knows: it mints the Slack review
#: scopes alone for it (``management_auth.device_login``).
REVIEWER_DEVICE_LABEL = "DTC Slack application reviewer"
#: The label of the separately approved recovery device (``dtc slack recover``).
RECOVERY_DEVICE_LABEL = "DTC Slack invite recovery"
LIST_SCOPE = "slack.applications.list"
LIST_PATH = "/api/v1/admin/slack/applications"
REVIEW_PERMISSION = "slack_access.review_applications"
STUDIO_ACCESS = "core.access_studio"
_KIND_LABEL = {"reviewer": " (Slack reviewer profile)", "default": " (default profile)"}
_NOT_A_DECISION = (
    "This is a network or edge (CloudFront/WAF) failure, not an authorization "
    "decision: do not change credentials for it. Retry, or set DTC_URL if this "
    "profile points at a retired host."
)
_CANNOT_GRANT = (
    "The CLI cannot grant access. If that sign-in is refused, the account is not "
    "allowed to review Slack applications: an owner must grant it that permission."
)
_APPROVAL_HINT = (
    "Approve it with an account that is allowed to review Slack applications. If the "
    "page answers 'Only admins can approve a device login', the account is not: it "
    f"needs to be active staff with explicit Studio access ({STUDIO_ACCESS}) and "
    f"{REVIEW_PERMISSION}, which an owner must grant."
)


@dataclass(frozen=True)
class Credential:
    """Which credential a command used."""

    origin: str
    source: str
    kind: str
    #: The origin of the Slack reviewer profile, when it is another one.
    elsewhere: str = ""


@dataclass(frozen=True)
class SlackProfile:
    credential: Credential
    client: DtcClient


def _not_signed_in(origin: str, default: dict[str, str], reviewer: dict[str, str]) -> str:
    advice = (
        f" Run 'dtc slack login --url {origin}' to sign in as a Slack reviewer, or set DTC_TOKEN."
    )
    elsewhere = sorted(
        {data["url"] for data in (default, reviewer) if data.get("url") and data["url"] != origin}
    )
    if not elsewhere:
        return f"Not signed in to {origin}.{advice}"
    other = " or ".join(elsewhere)
    return (
        f"Not signed in to {origin}: the saved profile is for {other}. "
        f"Set DTC_URL={other} to use it.{advice}"
    )


def _fits(data: dict[str, str], origin: str) -> bool:
    return bool(data.get("token")) and (data.get("url") or "").rstrip("/") == origin


def _select(url: str | None) -> SlackProfile:
    default_path, reviewer_path = profile_path(), slack_reviewer_profile_path()
    default, reviewer = read_slack_profiles()
    origin = slack_origin(url, default, reviewer)
    token = os.getenv("DTC_TOKEN")
    if token:
        return SlackProfile(Credential(origin, "DTC_TOKEN", "token"), DtcClient(origin, token))
    if _fits(reviewer, origin):
        used = Credential(origin, str(reviewer_path), "reviewer")
        return SlackProfile(used, DtcClient(origin, reviewer["token"]))
    if _fits(default, origin):
        # A reviewer profile that is signed in to another origin is not used here,
        # but it is named: the origin of the default profile is what differs.
        elsewhere = (
            reviewer["url"]
            if reviewer.get("token") and reviewer["url"].rstrip("/") != origin
            else ""
        )
        used = Credential(origin, str(default_path), "default", elsewhere)
        return SlackProfile(used, DtcClient(origin, default["token"]))
    raise ConfigError(_not_signed_in(origin, default, reviewer))


def slack_profile(url: str | None = None) -> SlackProfile:
    """The credential ``dtc slack applications`` and ``whoami`` use.

    A missing or unusable one is a CLI error.
    """
    try:
        return _select(url)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc


def operator_profile(url: str | None = None) -> SlackProfile:
    """The credential ``recover`` and ``reconcile`` use.

    It is the one every other ``dtc`` command uses.
    """
    try:
        origin, token = resolve_credentials(url)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc
    if os.getenv("DTC_TOKEN"):
        used = Credential(origin, "DTC_TOKEN", "token")
    else:
        used = Credential(origin, str(profile_path()), "default")
    return SlackProfile(used, DtcClient(origin, token))


def _sign_in(scope: str, credential: Credential) -> list[str]:
    """The authorized way to get a credential that carries ``scope``."""
    origin = credential.origin
    lines = []
    if credential.kind == "token":
        lines.append("DTC_TOKEN is set and is used before any saved profile; unset it to use one.")
    if scope.startswith("slack.invite_recovery."):
        lines.append(
            "The recovery credential comes from its own device, saved to its own file: "
            f"DTC_PROFILE_PATH=<recovery file> dtc login --url {origin} "
            f'--label "{RECOVERY_DEVICE_LABEL}"'
        )
        lines.append(
            "Approve that device in the browser, then run this command with "
            "DTC_PROFILE_PATH=<recovery file>."
        )
    elif scope.startswith("slack.reconciliation."):
        lines.append(
            f"No device login carries {scope}. Sign in with a credential issued for it, "
            f"saved to its own file: DTC_PROFILE_PATH=<reconcile file> dtc login --url {origin} "
            "--token-stdin"
        )
        lines.append("Then run this command with DTC_PROFILE_PATH=<reconcile file>.")
    else:
        lines.append(f"To sign in as a Slack reviewer: dtc slack login --url {origin}")
    return lines


def _sign_in_again(scope: str, credential: Credential) -> list[str]:
    if credential.kind == "token":
        return ["Replace DTC_TOKEN, or unset it to use a saved profile."]
    if credential.kind == "new":
        return ["The server refused the credential it had just issued; sign in again."]
    if credential.kind == "reviewer":
        return [f"Sign in again: dtc slack login --url {credential.origin}"]
    if scope.startswith(("slack.invite_recovery.", "slack.reconciliation.")):
        return [
            "Sign in again with the credential this command needs:",
            *_sign_in(scope, credential),
        ]
    return [
        f"Sign in again to refresh that profile: dtc login --url {credential.origin}. "
        "To use a Slack reviewer credential instead: "
        f"dtc slack login --url {credential.origin}",
    ]


def _elsewhere(credential: Credential) -> list[str]:
    if credential.elsewhere:
        return [
            f"The Slack reviewer profile is for {credential.elsewhere}: set "
            f"DTC_URL={credential.elsewhere} to use it."
        ]
    return []


def describe_refusal(
    exc: APIError, scope: str, *, credential: Credential, unsaved: bool = False
) -> str:
    """The error as before (its code and request id), then what to do about it.

    Only the server's exact ``permission_denied`` gets the access guidance.
    ``unsaved`` marks a sign-in whose credential was not saved because of this
    refusal.
    """
    line = str(exc)
    label = _KIND_LABEL.get(credential.kind, "")
    used = f"Used {credential.source}{label} at {credential.origin}."
    if isinstance(exc, PermissionDeniedError):
        lines = [
            line,
            used,
            f"This command needs the credential scope {scope}, and the account must hold "
            f"{REVIEW_PERMISSION}. The server does not say which of the two is missing.",
            *_sign_in(scope, credential),
            _CANNOT_GRANT,
            *_elsewhere(credential),
        ]
    elif exc.code == "authentication_required":
        lines = [
            line,
            used,
            "The server refused that credential: it expired or was revoked.",
            *_sign_in_again(scope, credential),
        ]
    elif isinstance(exc, (TransportError, EdgeBlockedError)):
        lines = [line, used, _NOT_A_DECISION, *_elsewhere(credential)]
    else:
        lines = [line]
    if unsaved:
        lines.append("Nothing was saved; run 'dtc slack login' again once this is resolved.")
    return "\n".join(lines)


@contextmanager
def refusal(scope: str, credential: Credential) -> Iterator[None]:
    """Turn the server's refusal of ``scope`` into the authorized way forward."""
    try:
        yield
    except APIError as exc:
        raise click.ClickException(describe_refusal(exc, scope, credential=credential)) from exc


#: One row of the pending list: the smallest request that needs the list scope.
LIST_PROOF_PARAMS = {"state": "pending", "after": 0, "limit": 1}


def prove_list_scope(client: DtcClient) -> None:
    """Read one row of the pending list: proof that the credential may list applications.

    The row is not kept or printed.
    """
    client.get(LIST_PATH, params=LIST_PROOF_PARAMS)


def _denied_login(exc: DeviceLoginError) -> str:
    lines = [str(exc)]
    if exc.code == "access_denied" and "approving account" in exc.description:
        lines.append(
            "A Slack reviewer credential needs an approving account that is active staff with "
            f"explicit Studio access ({STUDIO_ACCESS}) and {REVIEW_PERMISSION}."
        )
        lines.append(
            "The CLI cannot grant that. An owner must give the account Slack review access; "
            "then run 'dtc slack login' again."
        )
    elif exc.code == "timeout":
        lines.append(
            "If the approval page answered 'Only admins can approve a device login', the "
            "account is not allowed to approve this sign-in: an owner must give it "
            f"explicit Studio access ({STUDIO_ACCESS}) and {REVIEW_PERMISSION}."
        )
    return "\n".join(lines)


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _sign_in_target(url: str | None) -> tuple[str, Path]:
    """The origin to sign in to and the separate file the credential is saved to."""
    default, reviewer = read_slack_profiles()
    origin = slack_origin(url, default, reviewer)
    path = slack_reviewer_profile_path()
    if _same_file(path, profile_path()):
        raise ConfigError(
            "The Slack reviewer profile must be a separate file: 'dtc slack login' never "
            f"overwrites the default profile {profile_path()}."
        )
    if reviewer and reviewer.get("purpose") != SLACK_REVIEWER_PURPOSE:
        raise ConfigError(
            f"{path} was not written by 'dtc slack login', so it is left as it is. Move that "
            "file away and run 'dtc slack login' again."
        )
    return origin, path


@click.command("login")
@click.option(
    "--url",
    default=None,
    help=f"Target origin (default: DTC_URL, a saved profile, or {DEFAULT_URL}).",
)
@click.option(
    "--token-stdin",
    is_flag=True,
    help="Read an existing Slack reviewer credential from stdin instead of the browser approval.",
)
def login_cmd(url: str | None, token_stdin: bool) -> None:
    """Sign in as a Slack reviewer, and prove the credential can list applications.

    The browser approval asks for a credential with only the Slack review
    scopes. It is saved to its own profile, which the dtc slack applications
    commands use; the default profile is left as it is. Nothing is saved
    unless the credential can list applications.
    """
    try:
        origin, path = _sign_in_target(url)
    except ConfigError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Signing in to {origin} as a Slack reviewer.", err=True)
    if token_stdin:
        token = sys.stdin.read().strip()
        if not token:
            raise click.ClickException("No token received on stdin.")
    else:
        click.echo(_APPROVAL_HINT, err=True)
        try:
            token = str(device_credential(origin, REVIEWER_DEVICE_LABEL)["token"])
        except DeviceLoginError as exc:
            raise click.ClickException(_denied_login(exc)) from exc

    fresh = Credential(origin, "the new credential", "new")
    try:
        prove_list_scope(DtcClient(origin, token))
    except APIError as exc:
        raise click.ClickException(
            describe_refusal(exc, LIST_SCOPE, credential=fresh, unsaved=True)
        ) from exc
    saved = write_profile({"url": origin, "token": token, "purpose": SLACK_REVIEWER_PURPOSE}, path)
    result: dict[str, object] = {
        "status": "authenticated",
        "url": origin,
        "profile": str(saved),
        "profile_kind": "reviewer",
        "required_scope": LIST_SCOPE,
        "list_scope": "ok",
    }
    if os.getenv("DTC_TOKEN"):
        result["note"] = (
            "DTC_TOKEN is set, so dtc slack commands keep using it; "
            "unset DTC_TOKEN to use this profile."
        )
    emit(result)


@click.command("whoami")
@click.option(
    "--url",
    default=None,
    help=f"Target origin (default: DTC_URL, a saved profile, or {DEFAULT_URL}).",
)
def whoami_cmd(url: str | None) -> None:
    """Show which credential the application review uses, and prove it can list applications.

    Read-only: one request for a single application summary, which is not printed.
    """
    profile = slack_profile(url)
    with refusal(LIST_SCOPE, profile.credential):
        prove_list_scope(profile.client)
    used = profile.credential
    emit(
        {
            "url": used.origin,
            "profile": None if used.kind == "token" else used.source,
            "profile_kind": used.kind,
            "required_scope": LIST_SCOPE,
            "list_scope": "ok",
        }
    )
