"""``dtc courses`` cohort operations over the staff REST API (``/api/courses/...``).

Reading a cohort, scoring, changing an item's state, assigning peer reviews,
deleting an item, the overdue report and the package-mail checks.  Every route
of that API and the command that calls it is listed in
``dtc_cli/course_api_parity.json``; a new route without a command or a stated
exemption fails ``tests_ci/test_course_api_cli_parity.py``.

Writes that reach learners or cannot be undone print a plan and change
nothing until ``--yes`` is passed, like ``dtc certificates issue``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import click

from dtc_cli.client import get_client
from dtc_cli.commands.courses import courses
from dtc_cli.output import emit

HOMEWORK_STATE_NAMES = {"CL": "closed", "OP": "open", "SC": "scored"}
PROJECT_STATE_NAMES = {
    "CL": "closed",
    "CS": "collecting submissions",
    "PR": "peer reviewing",
    "CO": "completed",
}
HOMEWORK_STATE_ALIASES = {"closed": "CL", "open": "OP", "scored": "SC"}
PROJECT_STATE_ALIASES = {
    "closed": "CL",
    "open": "CS",
    "collecting": "CS",
    "peer-review": "PR",
    "completed": "CO",
}

NEXT = "Nothing was changed. Re-run with --yes to apply."


def _state_argument(aliases: dict[str, str]) -> click.Choice:
    return click.Choice([*aliases, *sorted(set(aliases.values()))], case_sensitive=False)


def _state_code(value: str, aliases: dict[str, str]) -> str:
    return aliases.get(value.lower(), value.upper())


def _item_path(cohort_slug: str, kind: str, item: str) -> str:
    """Path of one homework or project; ``item`` is its slug or numeric id."""
    if item.isdigit():
        return f"/api/courses/{cohort_slug}/{kind}/{int(item)}/"
    return f"/api/courses/{cohort_slug}/{kind}/by-slug/{item}/"


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _short_time(value: object) -> str:
    parsed = _parse_time(value)
    if parsed is None:
        return str(value or "")
    return parsed.astimezone(UTC).strftime("%Y-%m-%d %H:%M")


def _now() -> datetime:
    return datetime.now(UTC)


def _is_past(value: object, now: datetime) -> bool:
    parsed = _parse_time(value)
    return parsed is not None and parsed < now


def _state_label(code: object, names: dict[str, str]) -> str:
    return f"{code} ({names[code]})" if isinstance(code, str) and code in names else str(code)


# --- read one cohort -----------------------------------------------------


def _cohort_with_items(cohort_slug: str) -> dict[str, Any]:
    """The cohort's detail with the list records, which carry submission counts."""
    client = get_client()
    cohort = client.get(f"/api/courses/{cohort_slug}/")
    cohort["homeworks"] = client.get(f"/api/courses/{cohort_slug}/homeworks/").get("homeworks", [])
    cohort["projects"] = client.get(f"/api/courses/{cohort_slug}/projects/").get("projects", [])
    return cohort


@courses.command("cohort")
@click.argument("cohort_slug")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
def cohort_cmd(cohort_slug: str, as_json: bool) -> None:
    """Show one cohort: its homeworks and projects with state, due dates and submissions.

    COHORT_SLUG is the cohort's slug, e.g. ml-zoomcamp-2026 (see `dtc courses cohorts`).
    Times are UTC.
    """
    cohort = _cohort_with_items(cohort_slug)
    if as_json:
        emit(cohort, "json")
        return
    click.echo(
        f"{cohort.get('slug')}: {cohort.get('title')} "
        f"(finished={cohort.get('finished')}, visible={cohort.get('visible')}, "
        f"project_passing_score={cohort.get('project_passing_score')}, "
        f"min_projects_to_pass={cohort.get('min_projects_to_pass')})"
    )
    click.echo("\nHomeworks")
    emit(
        [
            {
                "slug": row.get("slug"),
                "state": _state_label(row.get("state"), HOMEWORK_STATE_NAMES),
                "due": _short_time(row.get("due_date")),
                "questions": row.get("questions_count"),
                "submissions": row.get("submissions_count"),
                "title": row.get("title"),
            }
            for row in cohort["homeworks"]
        ],
        "table",
        columns=["slug", "state", "due", "questions", "submissions", "title"],
    )
    click.echo("\nProjects")
    emit(
        [
            {
                "slug": row.get("slug"),
                "state": _state_label(row.get("state"), PROJECT_STATE_NAMES),
                "submission_due": _short_time(row.get("submission_due_date")),
                "review_due": _short_time(row.get("peer_review_due_date")),
                "submissions": row.get("submissions_count"),
                "title": row.get("title"),
            }
            for row in cohort["projects"]
        ],
        "table",
        columns=["slug", "state", "submission_due", "review_due", "submissions", "title"],
    )


@courses.command("cohort-update")
@click.argument("cohort_slug")
@click.option("--title", default=None)
@click.option("--identifier", default=None, help="Cohort identifier (e.g. 2027).")
@click.option("--year", type=int, default=None, help="Year in the cohort's certificate URLs.")
@click.option("--description", default=None)
@click.option("--start-date", default=None, help="YYYY-MM-DD.")
@click.option("--end-date", default=None, help="YYYY-MM-DD.")
@click.option("--github-repo-url", default=None)
@click.option("--registration-url", default=None)
@click.option("--hashtag", default=None, help="Social media hashtag.")
@click.option("--min-projects-to-pass", type=int, default=None)
@click.option("--project-passing-score", type=int, default=None)
@click.option(
    "--certificate-date",
    default=None,
    help="YYYY-MM-DD printed on this cohort's certificates (empty string clears it).",
)
@click.option(
    "--certificate-course-name",
    default=None,
    help="Course name printed on this cohort's certificates (empty string clears it).",
)
@click.option("--finished/--unfinished", default=None, help="Mark the cohort finished or running.")
@click.option("--visible/--hidden", default=None, help="Show or hide the cohort.")
def cohort_update_cmd(
    cohort_slug: str,
    title: str | None,
    identifier: str | None,
    year: int | None,
    description: str | None,
    start_date: str | None,
    end_date: str | None,
    github_repo_url: str | None,
    registration_url: str | None,
    hashtag: str | None,
    min_projects_to_pass: int | None,
    project_passing_score: int | None,
    certificate_date: str | None,
    certificate_course_name: str | None,
    finished: bool | None,
    visible: bool | None,
) -> None:
    """Change only the named fields of a cohort (staff token)."""
    body: dict[str, Any] = {}
    for key, value in (
        ("title", title),
        ("identifier", identifier),
        ("year", year),
        ("description", description),
        ("start_date", start_date),
        ("end_date", end_date),
        ("github_repo_url", github_repo_url),
        ("registration_url", registration_url),
        ("social_media_hashtag", hashtag),
        ("min_projects_to_pass", min_projects_to_pass),
        ("project_passing_score", project_passing_score),
        ("certificate_date", certificate_date),
        ("certificate_course_name", certificate_course_name),
        ("finished", finished),
        ("visible", visible),
    ):
        if value is not None:
            body[key] = value
    if not body:
        raise click.UsageError("Name at least one field to change.")
    emit(get_client().patch(f"/api/courses/{cohort_slug}/", json_body=body), "json")


@courses.command("homework-show")
@click.argument("cohort_slug")
@click.argument("homework")
def homework_show_cmd(cohort_slug: str, homework: str) -> None:
    """Print one homework (slug or numeric id): state, due date, counts."""
    emit(get_client().get(_item_path(cohort_slug, "homeworks", homework)), "json")


@courses.command("homework-submissions")
@click.argument("cohort_slug")
@click.argument("homework")
def homework_submissions_cmd(cohort_slug: str, homework: str) -> None:
    """Export one homework's submission times and scores as JSON (staff token)."""
    client = get_client()
    if homework.isdigit():
        detail = client.get(_item_path(cohort_slug, "homeworks", homework))
        homework_slug = detail.get("slug")
        if not homework_slug:
            raise click.ClickException(f"Could not resolve homework slug for '{homework}'.")
    else:
        homework_slug = homework
    data = client.get(
        f"/api/courses/{cohort_slug}/homeworks/{homework_slug}/submissions",
        params={"view": "summary"},
    )
    if "homework_state" not in data:
        raise click.ClickException("The server did not return a homework submissions summary.")
    emit(data, "json")


@courses.command("homework-consent")
@click.argument("cohort_slug")
@click.argument("homework_slug")
@click.option("--campaign", required=True, help="Campaign that records sharing consent.")
@click.option("--counts-only", is_flag=True, help="Omit internal student IDs.")
def homework_consent_cmd(
    cohort_slug: str, homework_slug: str, campaign: str, counts_only: bool
) -> None:
    """Report distinct homework submitters by sharing consent for internal use."""
    data = get_client().get(
        f"/api/courses/{cohort_slug}/homeworks/{homework_slug}/submissions",
        params={
            "view": "consent-split",
            "campaign": campaign,
            "counts_only": str(counts_only).lower(),
        },
    )
    if not {"consented", "not_consented"} <= data.keys():
        raise click.ClickException("The server did not return a homework consent split.")
    emit(data, "json")


# --- planned writes: score, state, assign reviews, delete -----------------


def _homework_plan(cohort_slug: str, homework: dict[str, Any]) -> dict[str, Any]:
    return {
        "cohort": cohort_slug,
        "homework": homework.get("slug"),
        "title": homework.get("title"),
        "state": homework.get("state"),
        "due_date": homework.get("due_date"),
        "submissions_count": homework.get("submissions_count"),
    }


def _project_plan(cohort_slug: str, project: dict[str, Any]) -> dict[str, Any]:
    return {
        "cohort": cohort_slug,
        "project": project.get("slug"),
        "title": project.get("title"),
        "state": project.get("state"),
        "submission_due_date": project.get("submission_due_date"),
        "peer_review_due_date": project.get("peer_review_due_date"),
        "submissions_count": project.get("submissions_count"),
    }


def _emit_plan(action: str, item: dict[str, Any], *, effect: str, warnings: list[str]) -> None:
    emit(
        {"plan": action, **item, "effect": effect, "warnings": warnings, "applied": False},
        "json",
    )
    click.echo(NEXT, err=True)


YES_HELP = "Apply the change. Without it the command prints the plan and changes nothing."


@courses.command("homework-score")
@click.argument("cohort_slug")
@click.argument("homework")
@click.option("--yes", is_flag=True, help=YES_HELP)
def homework_score_cmd(cohort_slug: str, homework: str, yes: bool) -> None:
    """Plan (default) or score a homework; scoring emails every submitter.

    HOMEWORK is a homework slug or numeric id.  With --yes the homework is
    scored, set to SC and each learner who submitted gets a score email.
    """
    path = _item_path(cohort_slug, "homeworks", homework)
    client = get_client()
    if yes:
        emit(client.post(f"{path}score/"), "json")
        return
    detail = client.get(path)
    warnings = []
    if detail.get("state") == "SC":
        warnings.append("The homework is already scored (SC).")
    if not _is_past(detail.get("due_date"), _now()):
        warnings.append("The due date has not passed yet.")
    _emit_plan(
        "score homework",
        _homework_plan(cohort_slug, detail),
        effect=(
            "Scores every submission, sets the homework to SC (scored) and emails "
            f"a score notification to each of the {detail.get('submissions_count')} submitters."
        ),
        warnings=warnings,
    )


@courses.command("project-score")
@click.argument("cohort_slug")
@click.argument("project")
@click.option("--yes", is_flag=True, help=YES_HELP)
def project_score_cmd(cohort_slug: str, project: str, yes: bool) -> None:
    """Plan (default) or score a project; scoring emails every submitter.

    PROJECT is a project slug or numeric id.  With --yes the peer reviews are
    turned into scores, the project is set to CO and each learner who
    submitted gets a result email.
    """
    path = _item_path(cohort_slug, "projects", project)
    client = get_client()
    if yes:
        emit(client.post(f"{path}score/"), "json")
        return
    detail = client.get(path)
    warnings = []
    if detail.get("state") != "PR":
        warnings.append(
            f"The project is {_state_label(detail.get('state'), PROJECT_STATE_NAMES)}; "
            "scoring expects PR (peer reviewing)."
        )
    if not _is_past(detail.get("peer_review_due_date"), _now()):
        warnings.append("The peer-review due date has not passed yet.")
    _emit_plan(
        "score project",
        _project_plan(cohort_slug, detail),
        effect=(
            "Scores every reviewed submission, sets the project to CO (completed) and "
            f"emails the result to each of the {detail.get('submissions_count')} submitters."
        ),
        warnings=warnings,
    )


@courses.command("project-assign-reviews")
@click.argument("cohort_slug")
@click.argument("project")
@click.option("--yes", is_flag=True, help=YES_HELP)
def project_assign_reviews_cmd(cohort_slug: str, project: str, yes: bool) -> None:
    """Plan (default) or assign peer reviews for a project; emails every submitter.

    PROJECT is a project slug or numeric id.  With --yes the peer reviews are
    assigned, the project is set to PR and each learner who submitted is told
    which projects to review.
    """
    path = _item_path(cohort_slug, "projects", project)
    client = get_client()
    if yes:
        emit(client.post(f"{path}assign-reviews/"), "json")
        return
    detail = client.get(path)
    warnings = []
    if detail.get("state") != "CS":
        warnings.append(
            f"The project is {_state_label(detail.get('state'), PROJECT_STATE_NAMES)}; "
            "assigning expects CS (collecting submissions)."
        )
    if not _is_past(detail.get("submission_due_date"), _now()):
        warnings.append("The submission due date has not passed yet.")
    _emit_plan(
        "assign peer reviews",
        _project_plan(cohort_slug, detail),
        effect=(
            "Assigns peer reviews, sets the project to PR (peer reviewing) and emails "
            f"their assignments to each of the {detail.get('submissions_count')} submitters."
        ),
        warnings=warnings,
    )


@courses.command("homework-state")
@click.argument("cohort_slug")
@click.argument("homework")
@click.argument("state", type=_state_argument(HOMEWORK_STATE_ALIASES))
@click.option("--yes", is_flag=True, help=YES_HELP)
def homework_state_cmd(cohort_slug: str, homework: str, state: str, yes: bool) -> None:
    """Plan (default) or set a homework's state: open, closed or scored (OP, CL, SC).

    HOMEWORK is a homework slug or numeric id.  Setting the state sends no
    email and scores nothing; use `dtc courses homework-score` to score.
    """
    code = _state_code(state, HOMEWORK_STATE_ALIASES)
    path = _item_path(cohort_slug, "homeworks", homework)
    client = get_client()
    if yes:
        emit(client.patch(path, json_body={"state": code}), "json")
        return
    detail = client.get(path)
    warnings = []
    if detail.get("state") == code:
        warnings.append(f"The homework is already {code}.")
    if code == "SC":
        warnings.append(
            "Setting SC by hand scores nothing and emails nobody; "
            "`dtc courses homework-score` does both."
        )
    _emit_plan(
        "set homework state",
        {**_homework_plan(cohort_slug, detail), "new_state": code},
        effect=(
            f"Changes the state from {_state_label(detail.get('state'), HOMEWORK_STATE_NAMES)} "
            f"to {_state_label(code, HOMEWORK_STATE_NAMES)}. No email is sent."
        ),
        warnings=warnings,
    )


@courses.command("project-state")
@click.argument("cohort_slug")
@click.argument("project")
@click.argument("state", type=_state_argument(PROJECT_STATE_ALIASES))
@click.option("--yes", is_flag=True, help=YES_HELP)
def project_state_cmd(cohort_slug: str, project: str, state: str, yes: bool) -> None:
    """Plan (default) or set a project's state.

    STATE is closed (CL), open or collecting (CS: learners can submit),
    peer-review (PR) or completed (CO).  PROJECT is a project slug or numeric
    id.  Setting the state sends no email, assigns no reviews and scores
    nothing; `dtc courses project-assign-reviews` and
    `dtc courses project-score` do that.
    """
    code = _state_code(state, PROJECT_STATE_ALIASES)
    path = _item_path(cohort_slug, "projects", project)
    client = get_client()
    if yes:
        emit(client.patch(path, json_body={"state": code}), "json")
        return
    detail = client.get(path)
    warnings = []
    if detail.get("state") == code:
        warnings.append(f"The project is already {code}.")
    if code == "PR":
        warnings.append(
            "Setting PR by hand assigns no reviews; "
            "`dtc courses project-assign-reviews` assigns them and emails the learners."
        )
    if code == "CO":
        warnings.append(
            "Setting CO by hand scores nothing and emails nobody; "
            "`dtc courses project-score` does both."
        )
    _emit_plan(
        "set project state",
        {**_project_plan(cohort_slug, detail), "new_state": code},
        effect=(
            f"Changes the state from {_state_label(detail.get('state'), PROJECT_STATE_NAMES)} "
            f"to {_state_label(code, PROJECT_STATE_NAMES)}. No email is sent."
        ),
        warnings=warnings,
    )


def _delete_item(cohort_slug: str, kind: str, item: str, yes: bool) -> None:
    path = _item_path(cohort_slug, kind, item)
    client = get_client()
    if yes:
        emit(client.delete(path), "json")
        return
    detail = client.get(path)
    noun = "homework" if kind == "homeworks" else "project"
    plan = _homework_plan if kind == "homeworks" else _project_plan
    blockers = detail.get("delete_blockers") or []
    _emit_plan(
        f"delete {noun}",
        {**plan(cohort_slug, detail), "can_delete": detail.get("can_delete")},
        effect=f"Deletes the {noun}. It cannot be undone.",
        warnings=[f"The server will refuse: {', '.join(blockers)}."] if blockers else [],
    )


@courses.command("homework-delete")
@click.argument("cohort_slug")
@click.argument("homework")
@click.option("--yes", is_flag=True, help=YES_HELP)
def homework_delete_cmd(cohort_slug: str, homework: str, yes: bool) -> None:
    """Plan (default) or delete a closed homework that has no submissions."""
    _delete_item(cohort_slug, "homeworks", homework, yes)


@courses.command("project-delete")
@click.argument("cohort_slug")
@click.argument("project")
@click.option("--yes", is_flag=True, help=YES_HELP)
def project_delete_cmd(cohort_slug: str, project: str, yes: bool) -> None:
    """Plan (default) or delete a closed project that has no submissions."""
    _delete_item(cohort_slug, "projects", project, yes)


# --- overdue report -------------------------------------------------------

OVERDUE_COLUMNS = ["cohort", "kind", "slug", "state", "due", "days", "submissions", "next"]
UPCOMING_WINDOW = timedelta(days=7)


def _due_soon(due: object, now: datetime) -> bool:
    deadline = _parse_time(due)
    return deadline is not None and now <= deadline <= now + UPCOMING_WINDOW


def _overdue_row(
    cohort_slug: str,
    kind: str,
    item: dict[str, Any],
    *,
    reason: str,
    due: object,
    command: str,
    now: datetime,
) -> dict[str, Any]:
    parsed = _parse_time(due)
    days = (now - parsed).days if parsed is not None and parsed < now else None
    return {
        "cohort": cohort_slug,
        "kind": kind,
        "slug": item.get("slug"),
        "title": item.get("title"),
        "state": item.get("state"),
        "reason": reason,
        "due_date": due,
        "days_overdue": days,
        "submissions_count": None,
        "next": f"dtc courses {command} {cohort_slug} {item.get('slug')}",
    }


def _cohort_overdue(cohort: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
    slug = str(cohort.get("slug"))
    active = not cohort.get("finished") and cohort.get("delivery_mode", "live") == "live"
    rows = []
    for homework in cohort.get("homeworks", []):
        state = homework.get("state")
        due = homework.get("due_date")
        if state == "OP" and _is_past(due, now):
            reason, command = "open_past_due", "homework-score"
        elif state == "CL" and active and _due_soon(due, now):
            reason, command = "closed_due_within_7_days", "homework-state"
        else:
            continue
        row = _overdue_row(
            slug, "homework", homework, reason=reason, due=due, command=command, now=now
        )
        if state == "CL":
            row["next"] = _opening_action(homework, due, row["next"], now)
        rows.append(row)
    projects = cohort.get("projects", [])
    for project in projects:
        state = project.get("state")
        review_due = project.get("peer_review_due_date")
        submission_due = project.get("submission_due_date")
        if state == "PR" and _is_past(review_due, now):
            reason, due, command = "peer_review_past_due", review_due, "project-score"
        elif state == "CS" and _is_past(submission_due, now):
            reason, due, command = "submissions_past_due", submission_due, "project-assign-reviews"
        elif state == "CL" and not cohort.get("finished"):
            reason = (
                "closed_due_within_7_days"
                if active and _due_soon(submission_due, now)
                else "closed_in_unfinished_cohort"
            )
            due, command = submission_due, "project-state"
        else:
            continue
        row = _overdue_row(
            slug, "project", project, reason=reason, due=due, command=command, now=now
        )
        if command == "project-state":
            row["next"] = _opening_action(project, due, row["next"], now)
        rows.append(row)
    if active and projects and cohort.get("project_passing_score") == 0:
        rows.append(
            {
                "cohort": slug,
                "kind": "cohort",
                "slug": slug,
                "title": cohort.get("title"),
                "state": "0",
                "reason": "project_passing_score_zero",
                "due_date": None,
                "days_overdue": None,
                "submissions_count": None,
                "next": "Set the project passing score",
            }
        )
    return rows


def _opening_action(item: dict[str, Any], due: object, command: str, now: datetime) -> str:
    opens_at = _parse_time(item.get("opens_at"))
    deadline = _parse_time(due)
    if opens_at is not None and deadline is not None and now < opens_at < deadline:
        return f"Scheduled to open {_short_time(opens_at.isoformat())} UTC"
    return f"{command} open"


def _add_submission_counts(rows: list[dict[str, Any]]) -> None:
    """Fill ``submissions_count`` from the list routes of the cohorts that have rows."""
    client = get_client()
    for cohort_slug in sorted({row["cohort"] for row in rows}):
        counts: dict[tuple[str, object], object] = {}
        for kind, key in (("homework", "homeworks"), ("project", "projects")):
            if any(row["cohort"] == cohort_slug and row["kind"] == kind for row in rows):
                listed = client.get(f"/api/courses/{cohort_slug}/{key}/").get(key, [])
                counts.update({(kind, x.get("slug")): x.get("submissions_count") for x in listed})
        for row in rows:
            if row["cohort"] == cohort_slug:
                row["submissions_count"] = counts.get((row["kind"], row["slug"]))


@courses.command("overdue")
@click.option("--cohort", default="", help="Only this cohort slug (default: every cohort).")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
def overdue_cmd(cohort: str, as_json: bool) -> None:
    """List coursework that needs operator attention. Read-only.

    Reports a homework still OPEN after its due date, a project still PEER
    REVIEWING after its review due date, a project still COLLECTING
    SUBMISSIONS after its submission due date, and a project still CLOSED in
    a cohort that is not finished. Flags closed coursework due within seven
    days and live, unfinished cohorts with projects and a zero passing score.
    Times are UTC.
    """
    client = get_client()
    if cohort:
        slugs = [cohort]
    else:
        slugs = [str(row.get("slug")) for row in client.get("/api/courses/").get("courses", [])]
    now = _now()
    rows: list[dict[str, Any]] = []
    for slug in slugs:
        rows.extend(_cohort_overdue(client.get(f"/api/courses/{slug}/"), now))
    _add_submission_counts(rows)
    if as_json:
        emit(
            {"checked_at": now.isoformat(), "cohorts_checked": len(slugs), "items": rows},
            "json",
        )
        return
    if not rows:
        click.echo(f"Nothing overdue in {len(slugs)} cohort(s).")
        return
    emit(
        [
            {
                "cohort": row["cohort"],
                "kind": row["kind"],
                "slug": row["slug"],
                "state": f"{row['state']} ({row['reason']})",
                "due": _short_time(row["due_date"]),
                "days": row["days_overdue"],
                "submissions": row["submissions_count"],
                "next": row["next"],
            }
            for row in rows
        ],
        "table",
        columns=OVERDUE_COLUMNS,
    )
    click.echo(f"{len(rows)} item(s) in {len(slugs)} cohort(s) checked.")


# --- package mail ---------------------------------------------------------


@courses.group("package-mail")
def package_mail() -> None:
    """Preview or test-send the mail a cohort sends on registration and enrollment."""


PURPOSE_HELP = "Mail purpose (default: course-registration-confirmation)."


def _package_mail_body(purpose: str | None, recipient_name: str | None) -> dict[str, Any]:
    body: dict[str, Any] = {}
    if purpose:
        body["purpose"] = purpose
    if recipient_name:
        body["recipient_name"] = recipient_name
    return body


@package_mail.command("preview")
@click.argument("cohort_slug")
@click.option("--purpose", default=None, help=PURPOSE_HELP)
@click.option("--recipient-name", default=None, help="Name to greet in the preview.")
def package_mail_preview_cmd(
    cohort_slug: str, purpose: str | None, recipient_name: str | None
) -> None:
    """Render the cohort's mail (subject, text, HTML); sends and writes nothing."""
    emit(
        get_client().post(
            f"/api/courses/{cohort_slug}/package-mail/preview/",
            json_body=_package_mail_body(purpose, recipient_name),
        ),
        "json",
    )


@package_mail.command("test-send")
@click.argument("cohort_slug")
@click.option("--recipient", required=True, help="One approved operator test address.")
@click.option("--purpose", default=None, help=PURPOSE_HELP)
@click.option("--recipient-name", default=None, help="Name to greet in the mail.")
@click.option("--yes", is_flag=True, help="Send the email. Without it nothing is sent.")
def package_mail_test_send_cmd(
    cohort_slug: str,
    recipient: str,
    purpose: str | None,
    recipient_name: str | None,
    yes: bool,
) -> None:
    """Plan (default) or send one test email to an approved operator address."""
    body = {**_package_mail_body(purpose, recipient_name), "recipient": recipient}
    if not yes:
        emit(
            {
                "plan": "send package-mail test",
                "cohort": cohort_slug,
                **body,
                "effect": f"Sends one email to {recipient}. No learner is contacted.",
                "applied": False,
            },
            "json",
        )
        click.echo("Nothing was sent. Re-run with --yes to send.", err=True)
        return
    emit(
        get_client().post(
            f"/api/courses/{cohort_slug}/package-mail/test-send/",
            json_body={**body, "confirm": True},
        ),
        "json",
    )
