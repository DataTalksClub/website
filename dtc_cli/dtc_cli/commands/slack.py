"""Review Slack applications through the scoped management API."""

from __future__ import annotations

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
    profile = slack_profile()
    with refusal(scope, profile.credential):
        result = profile.client.post(
            f"{API}/{application_id}/{endpoint}", json_body=body, idempotency_key=key
        )
    emit(result)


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
    if not all((post_public, author_matches, identity_verified, template_and_code_match)):
        raise click.UsageError("Verification requires all four checklist flags.")
    _review(
        application_id,
        "linkedin-review",
        {
            "outcome": "verify",
            "expected_status": "submitted",
            "checklist": {
                "post_public": post_public,
                "author_is_claimed_profile": author_matches,
                "profile_identity_verified": identity_verified,
                "post_matches_template_and_code": template_and_code_match,
            },
        },
        idempotency_key,
        "slack.applications.linkedin_review",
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
