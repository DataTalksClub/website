"""Review Slack applications through the scoped management API."""

from __future__ import annotations

from typing import TextIO
from uuid import UUID

import click

from dtc_cli.commands.slack_auth import login_cmd, refusal, slack_profile, whoami_cmd
from dtc_cli.commands.slack_reconcile import reconcile
from dtc_cli.commands.slack_recover import recover
from dtc_cli.output import emit

API = "/api/v1/admin/slack/applications"
STATES = click.Choice(["pending", "approved", "joined", "rejected", "banned"])
SUMMARY_FIELDS = (
    "id",
    "user_id",
    "state",
    "sponsor_id",
    "approval_source",
    "email",
    "application_code",
)


@click.group()
def slack() -> None:
    """Review Slack access requests."""


@slack.group()
def applications() -> None:
    """List, inspect or review Slack applications."""


@applications.command("list")
@click.option("--state", type=STATES, default="pending", show_default=True)
@click.option("--after", type=click.IntRange(min=0), default=0, show_default=True)
@click.option("--limit", type=click.IntRange(1, 100), default=25, show_default=True)
@click.option("--with-evidence", is_flag=True, help="Include the review details for each row.")
def list_applications(state: str, after: int, limit: int, with_evidence: bool) -> None:
    """List a page of applications. Pass next_after to --after for the next page."""
    profile = slack_profile()
    with refusal("slack.applications.list", profile.credential):
        page = profile.client.get(API, params={"state": state, "after": after, "limit": limit})
    if with_evidence:
        emit(page)
        return
    emit(
        {
            "applications": [
                {field: application[field] for field in SUMMARY_FIELDS}
                for application in page["applications"]
            ],
            "next_after": page["next_after"],
        }
    )


@applications.command("show")
@click.argument("application_id", type=click.UUID)
@click.option("--state", type=STATES, help="Limit the search to one state. Defaults to all states.")
def show_application(application_id: UUID, state: str | None) -> None:
    """Find an application by UUID and show its evidence."""
    profile = slack_profile()
    queues = (state,) if state is not None else STATES.choices
    with refusal("slack.applications.list", profile.credential):
        for queue in queues:
            after = 0
            while True:
                page = profile.client.get(
                    API,
                    params={
                        "state": queue,
                        "after": after,
                        "limit": 100,
                        "attribution_for": str(application_id),
                    },
                )
                for application in page["applications"]:
                    if application["id"] == str(application_id):
                        emit(application)
                        return
                cursor = page["next_after"]
                if cursor is None:
                    break
                if not isinstance(cursor, int) or cursor <= after:
                    raise click.ClickException("The application queue returned an invalid cursor.")
                after = cursor
    searched = state if state is not None else "any state"
    raise click.ClickException(f"Application {application_id} was not found in {searched}.")


def _review(application_id: UUID, endpoint: str, body: dict, key: str | None, scope: str) -> None:
    emit(_post_review(f"{application_id}/{endpoint}", body, key, scope))


def _post_review(endpoint: str, body: dict, key: str | None, scope: str) -> dict:
    profile = slack_profile()
    with refusal(scope, profile.credential):
        return profile.client.post(f"{API}/{endpoint}", json_body=body, idempotency_key=key)


def _batch_ids(ids: tuple[UUID, ...], ids_file: TextIO | None) -> list[str]:
    if ids_file is not None:
        if ids:
            raise click.UsageError("Use either --id or --ids-file.")
        values = []
        for line in ids_file:
            if value := line.strip():
                values.append(click.UUID.convert(value, None, None))
                if len(values) > 100:
                    break
        ids = tuple(values)
    if not 1 <= len(ids) <= 100:
        raise click.UsageError("Supply between 1 and 100 application UUIDs.")
    return [str(identifier) for identifier in ids]


def _batch_review(endpoint: str, body: dict, key: str | None, scope: str) -> None:
    result = _post_review(endpoint, body, key, scope)
    emit(result)
    if any("error" in item for item in result["results"]):
        raise click.exceptions.Exit(1)


@applications.command("review")
@click.argument("application_id", type=click.UUID)
@click.argument("action", type=click.Choice(["approve", "reject"]))
@click.option("--reason", help="Reason to email to the applicant when rejecting.")
@click.option("--idempotency-key", help="Reuse a key when retrying the same decision.")
def review_application(
    application_id: UUID, action: str, reason: str | None, idempotency_key: str | None
) -> None:
    """Approve or reject an application that is still pending."""
    body = {"action": action, "expected_state": "pending"}
    if reason is not None:
        if action != "reject":
            raise click.UsageError("--reason is available for reject decisions.")
        body["reason"] = reason
    _review(application_id, "review", body, idempotency_key, "slack.applications.review")


@applications.command("linkedin-verify")
@click.argument("application_id", type=click.UUID)
@click.option("--post-public", is_flag=True)
@click.option("--author-matches", is_flag=True, help="The post author is the applicant.")
@click.option("--identity-verified", is_flag=True, help="The author has LinkedIn identity proof.")
@click.option("--template-and-code-match", is_flag=True)
@click.option("--idempotency-key", help="Reuse a key when retrying the same decision.")
def linkedin_verify(
    application_id: UUID,
    post_public: bool,
    author_matches: bool,
    identity_verified: bool,
    template_and_code_match: bool,
    idempotency_key: str | None,
) -> None:
    """Verify submitted LinkedIn evidence after checking all four items."""
    _review(
        application_id,
        "linkedin-review",
        {
            "outcome": "verify",
            "expected_status": "submitted",
            "checklist": _checklist(
                post_public, author_matches, identity_verified, template_and_code_match
            ),
        },
        idempotency_key,
        "slack.applications.linkedin_review",
    )


def _checklist(
    post_public: bool, author_matches: bool, identity_verified: bool, template_and_code_match: bool
) -> dict[str, bool]:
    if not all((post_public, author_matches, identity_verified, template_and_code_match)):
        raise click.UsageError("Verification requires all four checklist flags.")
    return {
        "post_public": post_public,
        "author_is_claimed_profile": author_matches,
        "profile_identity_verified": identity_verified,
        "post_matches_template_and_code": template_and_code_match,
    }


@applications.command("approve-batch")
@click.option("--id", "ids", type=click.UUID, multiple=True, help="Application UUID. Repeatable.")
@click.option("--ids-file", type=click.File(), help="Read one UUID per line. Use - for stdin.")
@click.option("--idempotency-key", help="Reuse a key when retrying the same batch.")
def approve_batch(
    ids: tuple[UUID, ...], ids_file: TextIO | None, idempotency_key: str | None
) -> None:
    """Approve up to 100 pending Slack applications."""
    _batch_review(
        "approve-batch",
        {"application_ids": _batch_ids(ids, ids_file)},
        idempotency_key,
        "slack.applications.approve_batch",
    )


@applications.command("linkedin-verify-batch")
@click.option("--id", "ids", type=click.UUID, multiple=True, help="Application UUID. Repeatable.")
@click.option("--ids-file", type=click.File(), help="Read one UUID per line. Use - for stdin.")
@click.option("--post-public", is_flag=True)
@click.option("--author-matches", is_flag=True, help="The post author is the applicant.")
@click.option("--identity-verified", is_flag=True, help="The author has LinkedIn identity proof.")
@click.option("--template-and-code-match", is_flag=True)
@click.option("--idempotency-key", help="Reuse a key when retrying the same batch.")
def linkedin_verify_batch(
    ids: tuple[UUID, ...],
    ids_file: TextIO | None,
    post_public: bool,
    author_matches: bool,
    identity_verified: bool,
    template_and_code_match: bool,
    idempotency_key: str | None,
) -> None:
    """Verify up to 100 applications after checking all four items for each."""
    _batch_review(
        "linkedin-verify-batch",
        {
            "application_ids": _batch_ids(ids, ids_file),
            "checklist": _checklist(
                post_public, author_matches, identity_verified, template_and_code_match
            ),
        },
        idempotency_key,
        "slack.applications.linkedin_verify_batch",
    )


@applications.command("linkedin-correct")
@click.argument("application_id", type=click.UUID)
@click.argument(
    "issue",
    type=click.Choice(["missing", "private", "mismatched", "unverified"]),
)
@click.option("--idempotency-key", help="Reuse a key when retrying the same decision.")
def linkedin_correct(application_id: UUID, issue: str, idempotency_key: str | None) -> None:
    """Record why submitted LinkedIn evidence needs correction."""
    _review(
        application_id,
        "linkedin-review",
        {"outcome": "mismatch", "issue": issue, "expected_status": "submitted"},
        idempotency_key,
        "slack.applications.linkedin_review",
    )


slack.add_command(reconcile)
slack.add_command(recover)
slack.add_command(login_cmd)
slack.add_command(whoami_cmd)
