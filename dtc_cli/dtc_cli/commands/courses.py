"""``dtc courses`` -- peer-review status and assignment."""

from __future__ import annotations

import csv
import json
import os
import subprocess
from pathlib import Path
from typing import Any
from uuid import uuid4

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

API = "/api/v1/admin"


@click.group()
def courses() -> None:
    """Manage DataTalks.Club courses and peer reviews."""


@courses.command("registrations-total")
@click.option(
    "--family",
    "family_slug",
    default=None,
    help="Only cohorts of this course family slug.",
)
@click.option(
    "--by-source", is_flag=True, help="Show registration rows grouped by discovery source."
)
@click.option("--format", "fmt", type=click.Choice(["json", "table"]), default="json")
def registrations_total_cmd(family_slug: str | None, by_source: bool, fmt: str) -> None:
    """Course registration totals grouped by cohort (null course = next cohort)."""
    params = {"family": family_slug} if family_slug else None
    data = get_client().get(f"{API}/courses/registrations/totals", params=params)
    if by_source:
        totals = data.get("totals", {})
        if "by_source" not in totals:
            raise click.ClickException("The selected server does not report registration sources.")
        emit(totals["by_source"], fmt, columns=["source", "label", "rows"])
        return
    if fmt == "table":
        rows = [
            {
                "cohort": row.get("cohort_slug") or "(next cohort)",
                "family": row.get("family_slug") or "",
                "visible": row.get("visible") if row.get("visible") is not None else "",
                "rows": row.get("rows"),
                "confirmed": (row.get("email_confirmed") or {}).get("true"),
                "pending": (row.get("status") or {}).get("pending"),
                "approved": (row.get("status") or {}).get("approved"),
                "rejected": (row.get("status") or {}).get("rejected"),
                "baseline": row.get("baseline_count"),
                "excluded": row.get("excluded_pre_cutover_rows"),
                "site_total": row.get("site_total"),
            }
            for row in data.get("cohorts", [])
        ]
        emit(
            rows,
            "table",
            columns=[
                "cohort",
                "family",
                "visible",
                "rows",
                "confirmed",
                "pending",
                "approved",
                "rejected",
                "baseline",
                "excluded",
                "site_total",
            ],
        )
        totals = data.get("totals", {})
        click.echo(
            f"rows={totals.get('rows')} "
            f"site_total={totals.get('site_total')} "
            f"rows_excl_null={totals.get('rows_excluding_null_cohort')} "
            f"site_excl_null={totals.get('site_total_excluding_null_cohort')}"
        )
    else:
        emit(data, "json")


@courses.command("peer-reviews")
@click.argument("course_slug")
@click.option("--cohort", default="", help="Optional cohort identifier or slug.")
@click.option("--project", default="", help="Optional project slug.")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
def peer_reviews_cmd(course_slug: str, cohort: str, project: str, as_json: bool) -> None:
    """Read peer-review state, counts, and deadlines for a course."""
    params = {}
    if cohort:
        params["cohort"] = cohort
    if project:
        params["project"] = project
    data = get_client().get(f"{API}/courses/{course_slug}/peer-reviews", params=params)
    emit(data, "json")


@courses.command("assign-peer-reviews")
@click.argument("course_slug")
@click.option("--cohort", default="", help="Optional cohort identifier or slug.")
@click.option("--project", default="", help="Optional project slug.")
@click.option("--json", "as_json", is_flag=True, help="Output raw JSON.")
def assign_peer_reviews_cmd(course_slug: str, cohort: str, project: str, as_json: bool) -> None:
    """Create round-robin peer review assignments for a course."""
    body = {}
    if cohort:
        body["cohort"] = cohort
    if project:
        body["project"] = project
    data = get_client().post(
        f"{API}/courses/{course_slug}/peer-reviews/assignments",
        json_body=body,
    )
    emit(data, "json")


@courses.group("instructors")
def instructors() -> None:
    """Read or replace a course family's instructor list (the course page's Instructors).

    Each name is matched to its published person profile on the site, which
    supplies the photo, role and profile link.  The course repository's
    course.yaml writes the same list on every repository sync: change it
    there too, or the next sync restores the repository's list.
    """


@instructors.command("show")
@click.argument("course_slug")
def instructors_show(course_slug: str) -> None:
    """Show the ordered instructor list of COURSE_SLUG (e.g. de-zoomcamp)."""
    emit(get_client().get(f"{API}/courses/{course_slug}/instructors"), "json")


def _instructor(value: str) -> dict[str, str]:
    name, _, url = value.partition("=")
    return {"name": name.strip(), "url": url.strip()}


@instructors.command("set")
@click.argument("course_slug")
@click.option(
    "--instructor",
    "items",
    multiple=True,
    required=True,
    help='One instructor, in page order: "Name" or "Name=https://link". Repeat per person.',
)
def instructors_set(course_slug: str, items: tuple[str, ...]) -> None:
    """Replace the instructor list of COURSE_SLUG with the given people, in order."""
    body = {"instructors": [_instructor(item) for item in items]}
    emit(get_client().put(f"{API}/courses/{course_slug}/instructors", json_body=body), "json")


# -- Catalogue fields --------------------------------------------------------
#
# A course family's /courses card shows its one-line ``outcome`` under the title
# and a facts line (level, length, format); the family page shows ``description``.
# These are database-owned facts: change them here, never in code.

CATALOG_COLUMNS = ["course", "title", "level", "duration_weeks", "outcome"]
LEVELS = ("beginner", "experienced", "")


def _split_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


@courses.command("catalog")
@click.option(
    "--format", "fmt", type=click.Choice(["json", "table"]), default="table", show_default=True
)
@click.option("--missing-outcome", is_flag=True, help="Only families with no card outcome.")
def catalog_cmd(fmt: str, missing_outcome: bool) -> None:
    """List every course family's catalogue fields."""
    rows = get_client().get(f"{API}/course-catalog")["courses"]
    if missing_outcome:
        rows = [row for row in rows if not (row.get("outcome") or "").strip()]
    emit(rows, fmt, columns=CATALOG_COLUMNS)


@courses.command("show")
@click.argument("family_slug")
def show_cmd(family_slug: str) -> None:
    """Print one course family's catalogue fields (outcome, description, facts)."""
    emit(get_client().get(f"{API}/courses/{family_slug}/catalog"), "json")


@courses.command("update")
@click.argument("family_slug")
@click.option("--outcome", default=None, help="One-line summary shown on the /courses card.")
@click.option("--description", default=None, help="Family page description.")
@click.option("--topic", default=None, help="Catalogue topic key, e.g. llm-ai ('' clears).")
@click.option("--level", type=click.Choice(LEVELS), default=None, help="'' clears.")
@click.option("--duration-weeks", default=None, help="Typical cohort length; 'none' clears.")
@click.option(
    "--duration-from-cohort-dates",
    default=None,
    type=click.Choice(["on", "off"]),
    help="State the cohort's own length (start date to end date) instead of the curriculum's.",
)
@click.option("--hours-per-week", default=None, help='Weekly time, e.g. "8–10".')
@click.option("--tools", default=None, help='Comma-separated key tools, e.g. "Docker,dbt".')
@click.option("--project", default=None, help='One line shown as "You will build ...".')
@click.option("--fits", default=None, help="Comma-separated fit keys, e.g. developer,models.")
def update_cmd(
    family_slug: str,
    outcome: str | None,
    description: str | None,
    topic: str | None,
    level: str | None,
    duration_weeks: str | None,
    duration_from_cohort_dates: str | None,
    hours_per_week: str | None,
    tools: str | None,
    project: str | None,
    fits: str | None,
) -> None:
    """Change only the named catalogue fields of a course family."""
    body: dict[str, object] = {}
    for key, value in (
        ("outcome", outcome),
        ("description", description),
        ("topic", topic),
        ("level", level),
        ("hours_per_week", hours_per_week),
        ("project", project),
    ):
        if value is not None:
            body[key] = value
    if duration_from_cohort_dates is not None:
        body["duration_from_cohort_dates"] = duration_from_cohort_dates == "on"
    if duration_weeks is not None:
        raw = duration_weeks.strip().lower()
        if raw in {"", "none", "null"}:
            body["duration_weeks"] = None
        elif raw.isdigit() and int(raw) > 0:
            body["duration_weeks"] = int(raw)
        else:
            raise click.BadParameter(
                "use a positive whole number or 'none'", param_hint="--duration-weeks"
            )
    if tools is not None:
        body["tools"] = _split_list(tools)
    if fits is not None:
        body["fits"] = _split_list(fits)
    if not body:
        raise click.UsageError("Name at least one field to change.")
    data = get_client().patch(f"{API}/courses/{family_slug}/catalog", json_body=body)
    emit(data, "json")


# -- One cohort's project ----------------------------------------------------
#
# ``<cohort>`` is the cohort identifier (usually its year, e.g. 2026) or its slug.


def _project_path(course_slug: str, cohort: str, project_slug: str) -> str:
    return f"{API}/courses/{course_slug}/cohorts/{cohort}/projects/{project_slug}"


@courses.command("project-show")
@click.argument("course_slug")
@click.argument("cohort")
@click.argument("project_slug")
def project_show_cmd(course_slug: str, cohort: str, project_slug: str) -> None:
    """Print a cohort project's instructions link and summary."""
    emit(get_client().get(_project_path(course_slug, cohort, project_slug)), "json")


@courses.command("project-update")
@click.argument("course_slug")
@click.argument("cohort")
@click.argument("project_slug")
@click.option("--instructions-url", default=None, help="Project brief URL ('' clears it).")
@click.option("--summary", default=None, help="What learners build (Markdown description).")
def project_update_cmd(
    course_slug: str,
    cohort: str,
    project_slug: str,
    instructions_url: str | None,
    summary: str | None,
) -> None:
    """Set a cohort project's instructions link and/or summary."""
    body: dict[str, object] = {}
    if instructions_url is not None:
        body["instructions_url"] = instructions_url
    if summary is not None:
        body["description"] = summary
    if not body:
        raise click.UsageError("Name at least one field to change.")
    data = get_client().patch(_project_path(course_slug, cohort, project_slug), json_body=body)
    emit(data, "json")


# --- project repository availability (courses.project_repos.*) -----------

REPO_STATUSES = ("available", "not_found", "private", "unknown")


@courses.group("repos")
def repos() -> None:
    """Project repository availability (available, not_found, private, unknown)."""


@repos.command("list")
@click.option("--status", type=click.Choice(REPO_STATUSES), help="Only this status.")
@click.option("--course", "course_slug", help="Only this course family slug.")
@click.option("--format", "fmt", type=click.Choice(["json", "table", "csv"]), default="table")
def repos_list_cmd(status: str | None, course_slug: str | None, fmt: str) -> None:
    """List submissions with their repository status, plus counts by status."""
    params = {key: value for key, value in (("status", status), ("course", course_slug)) if value}
    data = get_client().get(f"{API}/project-repos", params=params or None)
    columns = ["id", "course", "cohort", "project", "repo", "repo_status", "repo_status_checked_at"]
    if fmt == "json":
        emit(data, "json")
    elif fmt == "csv":
        writer = csv.DictWriter(
            click.get_text_stream("stdout"),
            fieldnames=[*columns, "github_link"],
            extrasaction="ignore",
        )
        writer.writeheader()
        writer.writerows(data.get("submissions", []))
    else:
        emit(data.get("submissions", []), "table", columns=columns)
        click.echo(f"counts: {data.get('counts', {})}")


@repos.command("set")
@click.argument("submission_id", type=int)
@click.argument("status", type=click.Choice(REPO_STATUSES))
def repos_set_cmd(submission_id: int, status: str) -> None:
    """Override a repository's status (applies to every submission of that repo)."""
    data = get_client().patch(
        f"{API}/project-repos/{submission_id}", json_body={"repo_status": status}
    )
    emit(data, "json")


# --- course-family sponsors (courses.sponsors.*) --------------------------


@courses.group("sponsors")
def course_sponsors() -> None:
    """A course family's sponsors (from the sponsor directory) and their notes."""


def _sponsors_path(course_slug: str) -> str:
    return f"{API}/courses/{course_slug}/sponsors"


def _current(course_slug: str) -> list[dict[str, str]]:
    data = get_client().get(_sponsors_path(course_slug))
    return [
        {"sponsor": str(item.get("sponsor", "")), "note": str(item.get("note", ""))}
        for item in data.get("sponsors", [])
    ]


def _replace(course_slug: str, sponsors: list[dict[str, str]]) -> None:
    data = get_client().post(f"{_sponsors_path(course_slug)}/set", json_body={"sponsors": sponsors})
    emit(data, "json")


@course_sponsors.command("list")
@click.argument("course_slug")
def course_sponsors_list_cmd(course_slug: str) -> None:
    """Show the course family's sponsors in order, with their notes."""
    emit(get_client().get(_sponsors_path(course_slug)), "json")


@course_sponsors.command("add")
@click.argument("course_slug")
@click.argument("sponsor_key")
@click.option("--note", default=None, help="One line on what the sponsor provides.")
def course_sponsors_add_cmd(course_slug: str, sponsor_key: str, note: str | None) -> None:
    """Add a directory sponsor to the course family (or update its note)."""
    sponsors = _current(course_slug)
    for item in sponsors:
        if item["sponsor"] == sponsor_key:
            if note is not None:
                item["note"] = note
            break
    else:
        sponsors.append({"sponsor": sponsor_key, "note": note or ""})
    _replace(course_slug, sponsors)


@course_sponsors.command("note")
@click.argument("course_slug")
@click.argument("sponsor_key")
@click.argument("note")
def course_sponsors_note_cmd(course_slug: str, sponsor_key: str, note: str) -> None:
    """Set the note line for one of the course family's sponsors ("" clears it)."""
    sponsors = _current(course_slug)
    for item in sponsors:
        if item["sponsor"] == sponsor_key:
            item["note"] = note
            break
    else:
        raise click.ClickException(f"{sponsor_key} is not a sponsor of {course_slug}.")
    _replace(course_slug, sponsors)


@course_sponsors.command("remove")
@click.argument("course_slug")
@click.argument("sponsor_key")
def course_sponsors_remove_cmd(course_slug: str, sponsor_key: str) -> None:
    """Remove a sponsor from the course family."""
    sponsors = _current(course_slug)
    kept = [item for item in sponsors if item["sponsor"] != sponsor_key]
    if len(kept) == len(sponsors):
        raise click.ClickException(f"{sponsor_key} is not a sponsor of {course_slug}.")
    _replace(course_slug, kept)


CURRICULUM_FORMATS = ("legacy", "modules", "shared")


@courses.command("cohorts")
@click.argument("course_slug", required=False, default="")
def cohorts_cmd(course_slug: str) -> None:
    """List cohorts with their curriculum format (optionally one course's)."""
    data = get_client().get("/api/courses/")
    rows = data.get("courses", [])
    if course_slug:
        prefix = f"{course_slug}-"
        rows = [row for row in rows if str(row.get("slug", "")).startswith(prefix)]
    emit({"cohorts": rows}, "json")


@courses.command("set-format")
@click.argument("cohort_slug")
@click.argument("curriculum_format", type=click.Choice(CURRICULUM_FORMATS))
def set_format_cmd(cohort_slug: str, curriculum_format: str) -> None:
    """Set a cohort's curriculum format (legacy keeps the old page format)."""
    data = get_client().patch(
        f"/api/courses/{cohort_slug}/",
        json_body={"curriculum_format": curriculum_format},
    )
    emit(data, "json")


@courses.group("self-paced")
def self_paced() -> None:
    """A course family's self-paced cohort: what "Start self-paced" enrolls learners in.

    With no live cohort the family page registers learners for the next
    cohort and, with "Start self-paced", also enrolls them in this cohort so
    they can start at once (ungraded).  Without a self-paced cohort the page
    can only offer "Notify me".
    """


@self_paced.command("show")
@click.argument("course_slug")
def self_paced_show(course_slug: str) -> None:
    """Show COURSE_SLUG's self-paced cohort and registration campaign (e.g. llm-zoomcamp)."""
    emit(get_client().get(f"{API}/courses/{course_slug}/self-paced"), "json")


@self_paced.command("open")
@click.argument("course_slug")
@click.option(
    "--self-paced-only",
    is_flag=True,
    help=(
        "No live cohort is planned (e.g. mlops-zoomcamp): the new self-paced cohort sorts "
        "after the live ones and the form asks 'Tell me if a live cohort is announced'. "
        "Only used when the cohort is created."
    ),
)
def self_paced_open(course_slug: str, self_paced_only: bool) -> None:
    """Create or reopen COURSE_SLUG's self-paced cohort; idempotent.

    Also places every published module of the course's shared curriculum in it
    and, when no registration campaign offers the course, creates one (so the
    course page shows the registration form) and binds it to the cohort.
    """
    body = {"self_paced_only": True} if self_paced_only else {}
    emit(get_client().post(f"{API}/courses/{course_slug}/self-paced", json_body=body), "json")


@courses.command("submission-link")
@click.argument("cohort_slug")
@click.argument("project_slug")
@click.argument("submission_id", type=int)
@click.argument("github_link")
def submission_link_cmd(
    cohort_slug: str, project_slug: str, submission_id: int, github_link: str
) -> None:
    """Set a project submission's repository link (staff token).

    Use the URL the learner actually submitted, e.g. the project folder
    inside a notes repository (https://github.com/<owner>/<repo>/tree/<branch>/<path>).
    """
    data = get_client().patch(
        f"/api/courses/{cohort_slug}/projects/by-slug/{project_slug}/submissions/{submission_id}/",
        json_body={"github_link": github_link},
    )
    emit(data, "json")


@courses.command("submission-status")
@click.argument("cohort_slug")
@click.argument("project_slug")
@click.argument("submission_id", type=int)
@click.option("--passed/--failed", required=True, help="Set submission status to passed or failed.")
@click.option("--project-score", type=int, default=None, help="Optional project_score override.")
@click.option("--total-score", type=int, default=None, help="Optional total_score override.")
def submission_status_cmd(
    cohort_slug: str,
    project_slug: str,
    submission_id: int,
    passed: bool,
    project_score: int | None,
    total_score: int | None,
) -> None:
    """Set a project submission's pass/fail status and optional scores (staff token).

    Never modifies or revokes the learner's certificate.
    """
    body: dict[str, Any] = {"passed": passed}
    if project_score is not None:
        body["project_score"] = project_score
    if total_score is not None:
        body["total_score"] = total_score
    data = get_client().patch(
        f"/api/courses/{cohort_slug}/projects/by-slug/{project_slug}/submissions/{submission_id}/status/",
        json_body=body,
    )
    emit(data, "json")


@courses.command("empty-project-audit")
@click.option(
    "--include-unavailable",
    is_flag=True,
    help="Include repositories marked unavailable (404/private).",
)
def empty_project_audit_cmd(include_unavailable: bool) -> None:
    """List passed project submissions whose enrichment looks empty or low-confidence."""
    params = {"include_unavailable": "true"} if include_unavailable else None
    data = get_client().get("/api/project-gallery/empty-audit/", params=params)
    emit(data, "json")


@courses.command("gallery-titles")
@click.argument("rows_file", type=click.File("r"))
@click.option("--dry-run", is_flag=True, help="Validate and report without writing.")
def gallery_titles_cmd(rows_file, dry_run: bool) -> None:
    """Create or update project gallery title rows from a JSONL file (staff token).

    One object per line: {"repo": "owner/name[/path]", "title": "...",
    "title_source": "readme|model|repo", "is_coursework": false,
    "confidence": "high"}. A row keyed owner/name/<path> names a project
    folder inside a repository.
    """
    import json

    rows = [json.loads(line) for line in rows_file if line.strip()]
    data = get_client().post(
        "/api/project-gallery/titles/",
        json_body={"rows": rows, "dry_run": dry_run},
    )
    emit(data, "json")


# --- Staff REST API helpers & commands (/api/courses/...) -----------------

HOMEWORK_STATES = ("OP", "CL", "SC")
PROJECT_STATES = ("CL", "CS", "PR", "CO")
QUESTION_TYPES = ("MC", "FF")
ANSWER_TYPES = ("ANY", "EXS", "CTS")


def _homework_path(cohort_slug: str, homework: str) -> str:
    if homework.isdigit():
        return f"/api/courses/{cohort_slug}/homeworks/{int(homework)}/"
    return f"/api/courses/{cohort_slug}/homeworks/by-slug/{homework}/"


def _resolve_homework_id(cohort_slug: str, homework: str) -> int:
    if homework.isdigit():
        return int(homework)
    detail = get_client().get(f"/api/courses/{cohort_slug}/homeworks/by-slug/{homework}/")
    hw_id = detail.get("id")
    if not isinstance(hw_id, int):
        raise click.ClickException(f"Could not resolve homework id for '{homework}'.")
    return hw_id


def _project_api_path(cohort_slug: str, project: str) -> str:
    if project.isdigit():
        return f"/api/courses/{cohort_slug}/projects/{int(project)}/"
    return f"/api/courses/{cohort_slug}/projects/by-slug/{project}/"


def _load_json_items(path: Path) -> list[dict[str, Any]]:
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        raise click.ClickException(f"{path} is empty.")
    if raw.startswith("["):
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not all(isinstance(x, dict) for x in parsed):
            raise click.ClickException(f"{path}: expected a JSON array of objects.")
        return parsed
    if raw.startswith("{") and "\n" not in raw:
        parsed_obj = json.loads(raw)
        if not isinstance(parsed_obj, dict):
            raise click.ClickException(f"{path}: expected a JSON object.")
        return [parsed_obj]
    # Try whole-file JSON object first, else JSONL.
    try:
        parsed_doc = json.loads(raw)
    except ValueError:
        items: list[dict[str, Any]] = []
        for number, line in enumerate(raw.splitlines(), start=1):
            if not line.strip():
                continue
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise click.ClickException(f"{path}:{number}: expected a JSON object.") from None
            items.append(obj)
        return items
    if isinstance(parsed_doc, dict):
        if isinstance(parsed_doc.get("questions"), list):
            return list(parsed_doc["questions"])
        return [parsed_doc]
    raise click.ClickException(f"{path}: expected JSON object, array, or JSONL.")


@courses.command("cohort-create")
@click.argument("slug")
@click.option("--title", required=True, help="Cohort title, e.g. 'Data Engineering Zoomcamp 2027'.")
@click.option("--identifier", default=None, help="Cohort identifier (e.g. 2027).")
@click.option("--year", type=int, default=None, help="Year in the cohort's certificate URLs.")
@click.option("--description", default=None, help="Cohort description.")
@click.option("--start-date", default=None, help="Start date in YYYY-MM-DD format.")
@click.option("--end-date", default=None, help="End date in YYYY-MM-DD format.")
@click.option("--github-repo-url", default=None, help="Course GitHub repository URL.")
@click.option("--registration-url", default=None, help="Registration URL.")
@click.option("--hashtag", default=None, help="Social media hashtag.")
@click.option("--min-projects-to-pass", type=int, default=None)
@click.option("--project-passing-score", type=int, default=None)
@click.option("--hidden", is_flag=True, help="Create cohort with visible=false.")
@click.option("--finished", is_flag=True, help="Create cohort with finished=true.")
def cohort_create_cmd(
    slug: str,
    title: str,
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
    hidden: bool,
    finished: bool,
) -> None:
    """Create a new course cohort (staff token)."""
    body: dict[str, Any] = {"slug": slug, "title": title}
    for key, value in (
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
    ):
        if value is not None:
            body[key] = value
    if hidden:
        body["visible"] = False
    if finished:
        body["finished"] = True
    emit(get_client().post("/api/courses/", json_body=body), "json")


@courses.command("homeworks")
@click.argument("cohort_slug")
def homeworks_list_cmd(cohort_slug: str) -> None:
    """List homeworks for a cohort."""
    emit(get_client().get(f"/api/courses/{cohort_slug}/homeworks/"), "json")


@courses.command("homework-create")
@click.argument("cohort_slug")
@click.option("--opens-at", help="Automatic opening date/time (ISO-8601).")
@click.option("--name", required=True, help="Homework title/name.")
@click.option(
    "--due-date",
    required=True,
    help="Exact due date/time (ISO-8601, e.g. 2026-12-20T23:59:00Z).",
)
@click.option("--slug", default=None, help="Optional homework slug (defaults to slugified name).")
@click.option("--description", default="", help="Optional Markdown description.")
@click.option("--instructions-url", default=None, help="Optional instructions URL.")
@click.option(
    "--questions-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Optional JSON/JSONL file of questions to create with the homework.",
)
def homework_create_cmd(
    cohort_slug: str,
    name: str,
    due_date: str,
    slug: str | None,
    description: str,
    instructions_url: str | None,
    questions_file: Path | None,
    opens_at: str | None,
) -> None:
    """Create a homework in COHORT_SLUG (staff token)."""
    body: dict[str, Any] = {"name": name, "due_date": due_date}
    if opens_at is not None:
        body["opens_at"] = opens_at
    if slug:
        body["slug"] = slug
    if description:
        body["description"] = description
    if instructions_url:
        body["instructions_url"] = instructions_url
    if questions_file is not None:
        body["questions"] = _load_json_items(questions_file)
    emit(get_client().post(f"/api/courses/{cohort_slug}/homeworks/", json_body=body), "json")


@courses.command("homework-deadline")
@click.argument("cohort_slug")
@click.argument("homework")
@click.option(
    "--due-date",
    default=None,
    help="Exact due date/time (ISO-8601, e.g. 2026-12-20T23:59:00Z).",
)
@click.option(
    "--state",
    type=click.Choice(HOMEWORK_STATES),
    default=None,
    help="Optional homework state (OP=open, CL=closed, SC=scored).",
)
def homework_deadline_cmd(
    cohort_slug: str, homework: str, due_date: str | None, state: str | None
) -> None:
    """Set an exact deadline (and/or state) on any homework, including closed ones.

    HOMEWORK is a homework slug or numeric id.
    """
    body: dict[str, Any] = {}
    if due_date is not None:
        body["due_date"] = due_date
    if state is not None:
        body["state"] = state
    if not body:
        raise click.UsageError("Give --due-date and/or --state.")
    emit(get_client().patch(_homework_path(cohort_slug, homework), json_body=body), "json")


@courses.command("projects")
@click.argument("cohort_slug")
def projects_list_cmd(cohort_slug: str) -> None:
    """List projects for a cohort."""
    emit(get_client().get(f"/api/courses/{cohort_slug}/projects/"), "json")


@courses.command("project-create")
@click.argument("cohort_slug")
@click.option("--opens-at", help="Automatic opening date/time (ISO-8601).")
@click.option("--name", required=True, help="Project title/name.")
@click.option(
    "--submission-due-date",
    required=True,
    help="Exact submission deadline (ISO-8601, e.g. 2026-12-20T23:59:00Z).",
)
@click.option(
    "--peer-review-due-date",
    required=True,
    help="Exact peer-review deadline (ISO-8601, e.g. 2026-12-27T23:59:00Z).",
)
@click.option("--slug", default=None, help="Optional project slug (defaults to slugified name).")
@click.option("--description", default="", help="Optional Markdown description.")
@click.option("--instructions-url", default=None, help="Optional instructions URL.")
def project_create_cmd(
    cohort_slug: str,
    name: str,
    submission_due_date: str,
    peer_review_due_date: str,
    slug: str | None,
    description: str,
    instructions_url: str | None,
    opens_at: str | None,
) -> None:
    """Create a project in COHORT_SLUG (staff token)."""
    body: dict[str, Any] = {
        "name": name,
        "submission_due_date": submission_due_date,
        "peer_review_due_date": peer_review_due_date,
    }
    if opens_at is not None:
        body["opens_at"] = opens_at
    if slug:
        body["slug"] = slug
    if description:
        body["description"] = description
    if instructions_url:
        body["instructions_url"] = instructions_url
    emit(get_client().post(f"/api/courses/{cohort_slug}/projects/", json_body=body), "json")


@courses.command("project-deadline")
@click.argument("cohort_slug")
@click.argument("project")
@click.option(
    "--submission-due-date",
    default=None,
    help="Exact submission deadline (ISO-8601).",
)
@click.option(
    "--peer-review-due-date",
    default=None,
    help="Exact peer-review deadline (ISO-8601).",
)
@click.option(
    "--state",
    type=click.Choice(PROJECT_STATES),
    default=None,
    help="Optional project state (CL=closed, CS=open, PR=peer review, CO=completed).",
)
def project_deadline_cmd(
    cohort_slug: str,
    project: str,
    submission_due_date: str | None,
    peer_review_due_date: str | None,
    state: str | None,
) -> None:
    """Set exact submission/peer-review deadlines (and/or state) on a project.

    PROJECT is a project slug or numeric id.
    """
    body: dict[str, Any] = {}
    if submission_due_date is not None:
        body["submission_due_date"] = submission_due_date
    if peer_review_due_date is not None:
        body["peer_review_due_date"] = peer_review_due_date
    if state is not None:
        body["state"] = state
    if not body:
        raise click.UsageError(
            "Give --submission-due-date, --peer-review-due-date, and/or --state."
        )
    emit(get_client().patch(_project_api_path(cohort_slug, project), json_body=body), "json")


@courses.group("questions")
def questions_group() -> None:
    """List, add, update, or delete homework questions (staff token)."""


@questions_group.command("list")
@click.argument("cohort_slug")
@click.argument("homework")
def questions_list_cmd(cohort_slug: str, homework: str) -> None:
    """List questions for HOMEWORK (slug or numeric id) in COHORT_SLUG."""
    hw_id = _resolve_homework_id(cohort_slug, homework)
    emit(get_client().get(f"/api/courses/{cohort_slug}/homeworks/{hw_id}/questions/"), "json")


@questions_group.command("add")
@click.argument("cohort_slug")
@click.argument("homework")
@click.option(
    "--file",
    "path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="JSON array, JSON object, or JSONL of question definitions.",
)
@click.option("--text", default=None, help="Question prompt text (inline mode).")
@click.option(
    "--question-type",
    type=click.Choice(QUESTION_TYPES),
    default="FF",
    show_default=True,
    help="MC (multiple choice) or FF (free form).",
)
@click.option(
    "--answer-type",
    type=click.Choice(ANSWER_TYPES),
    default=None,
    help="Choose how a free-form answer is scored.",
)
@click.option(
    "--option",
    "options",
    multiple=True,
    help="Possible answer choice (repeatable for MC questions).",
)
@click.option(
    "--correct-answer", default="", help="Correct answer value (or 1-based index for MC)."
)
@click.option(
    "--score", type=int, default=1, show_default=True, help="Points for a correct answer."
)
def questions_add_cmd(
    cohort_slug: str,
    homework: str,
    path: Path | None,
    text: str | None,
    question_type: str,
    answer_type: str | None,
    options: tuple[str, ...],
    correct_answer: str,
    score: int,
) -> None:
    """Add one or more questions to HOMEWORK (slug or numeric id) in COHORT_SLUG."""
    if path is not None and text is not None:
        raise click.UsageError("Use either --file or --text, not both.")
    if path is not None:
        payload: Any = _load_json_items(path)
    elif text is not None:
        item: dict[str, Any] = {
            "text": text,
            "question_type": question_type,
            "correct_answer": correct_answer,
            "scores_for_correct_answer": score,
        }
        if answer_type is not None:
            item["answer_type"] = answer_type
        if options:
            item["possible_answers"] = list(options)
        payload = item
    else:
        raise click.UsageError("Provide --file PATH or --text QUESTION.")
    hw_id = _resolve_homework_id(cohort_slug, homework)
    emit(
        get_client().post(
            f"/api/courses/{cohort_slug}/homeworks/{hw_id}/questions/",
            json_body=payload,
        ),
        "json",
    )


@questions_group.command("update")
@click.argument("cohort_slug")
@click.argument("homework")
@click.argument("question_id", type=int)
@click.option("--text", default=None)
@click.option("--question-type", type=click.Choice(QUESTION_TYPES), default=None)
@click.option("--answer-type", type=click.Choice(ANSWER_TYPES), default=None)
@click.option("--option", "options", multiple=True, help="Replace possible answers (repeatable).")
@click.option("--correct-answer", default=None)
@click.option("--score", type=int, default=None)
def questions_update_cmd(
    cohort_slug: str,
    homework: str,
    question_id: int,
    text: str | None,
    question_type: str | None,
    answer_type: str | None,
    options: tuple[str, ...],
    correct_answer: str | None,
    score: int | None,
) -> None:
    """Update a question on HOMEWORK (slug or numeric id)."""
    body: dict[str, Any] = {}
    for key, value in (
        ("text", text),
        ("question_type", question_type),
        ("answer_type", answer_type),
        ("correct_answer", correct_answer),
        ("scores_for_correct_answer", score),
    ):
        if value is not None:
            body[key] = value
    if options:
        body["possible_answers"] = list(options)
    if not body:
        raise click.UsageError("Name at least one field to update.")
    hw_id = _resolve_homework_id(cohort_slug, homework)
    emit(
        get_client().patch(
            f"/api/courses/{cohort_slug}/homeworks/{hw_id}/questions/{question_id}/",
            json_body=body,
        ),
        "json",
    )


@questions_group.command("delete")
@click.argument("cohort_slug")
@click.argument("homework")
@click.argument("question_id", type=int)
def questions_delete_cmd(cohort_slug: str, homework: str, question_id: int) -> None:
    """Delete a question with no submitted answers from HOMEWORK."""
    hw_id = _resolve_homework_id(cohort_slug, homework)
    emit(
        get_client().delete(
            f"/api/courses/{cohort_slug}/homeworks/{hw_id}/questions/{question_id}/"
        ),
        "json",
    )


@courses.group("registration")
def registration_group() -> None:
    """Inspect, export or stop registration campaigns."""


def _registration_export_path(fmt: str, *, partner_ready: bool) -> Path:
    """Choose a filename in the current repository's ignored scratch directory."""
    try:
        root = Path(
            subprocess.check_output(
                ["git", "rev-parse", "--show-toplevel"], text=True, stderr=subprocess.DEVNULL
            ).strip()
        )
        purpose = "partner-ready" if partner_ready else "internal"
        path = root / ".tmp" / f"registrations-{purpose}-{uuid4().hex}.{fmt}"
        ignored = subprocess.run(
            ["git", "check-ignore", "--quiet", "--", str(path)],
            cwd=root,
            check=False,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise click.ClickException(
            "Run the export from a Git checkout with an ignored .tmp directory."
        ) from exc
    if ignored.returncode != 0 or path.parent.is_symlink():
        raise click.ClickException("The export requires a local, Git-ignored .tmp directory.")
    return path


@registration_group.command("export")
@click.argument("campaign")
@click.option(
    "--format", "fmt", type=click.Choice(["csv", "json"]), default="csv", show_default=True
)
@click.option(
    "--consented-only",
    type=bool,
    is_flag=False,
    flag_value=True,
    default=False,
    help="Require explicit Nebius sharing consent. Accepts true or false.",
)
@click.option("--partner-ready", is_flag=True, help="Populate only email and consent.")
@click.option("--counts-only", is_flag=True, help="Show campaign totals without fetching rows.")
@click.option(
    "--yes", is_flag=True, help="Confirm writing a private file under the ignored .tmp directory."
)
def registration_export_cmd(
    campaign: str, fmt: str, consented_only: bool, partner_ready: bool, counts_only: bool, yes: bool
) -> None:
    """Export CAMPAIGN with fixed columns and rows ordered by registration ID.

    Columns: id, email, name, company, country, region, role, status, created_at, consent.
    Files with the full set of fields are for internal use.
    """
    if partner_ready and not consented_only:
        raise click.UsageError("--partner-ready requires --consented-only=true.")
    url = f"/api/registration-campaigns/{campaign}/registrations/"
    if counts_only:
        data = get_client().get(url, params={"view": "export-counts"})
        if not {"total", "consented", "by_status"} <= data.keys():
            raise click.ClickException("The server did not return registration export counts.")
        emit({key: data[key] for key in ("total", "consented", "by_status")}, "json")
        return
    if not yes:
        raise click.UsageError(
            "Pass --yes to write the export, or --counts-only to inspect totals."
        )
    path = _registration_export_path(fmt, partner_ready=partner_ready)
    data = get_client().get(
        url,
        params={
            "view": "export",
            "confirmed": "true",
            "format": fmt,
            "consented_only": str(consented_only).lower(),
            "partner_ready": str(partner_ready).lower(),
        },
    )
    if not isinstance(data.get("content"), str) or not isinstance(data.get("count"), int):
        raise click.ClickException("The server did not return a registration export.")
    try:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
                stream.write(data["content"])
        except OSError:
            path.unlink(missing_ok=True)
            raise
    except OSError as exc:
        raise click.ClickException(f"Could not write registration export to {path}.") from exc
    click.echo(f"Wrote {data['count']} registration rows to {path}")


@registration_group.command("show")
@click.argument("campaign_slug")
def registration_show_cmd(campaign_slug: str) -> None:
    """Print CAMPAIGN_SLUG's state (current_course is null once stopped)."""
    emit(get_client().get(f"/api/registration-campaigns/{campaign_slug}/"), "json")


@registration_group.command("stop")
@click.argument("campaign_slug")
@click.option("--yes", is_flag=True, help="Confirm closing registration (no prompt).")
def registration_stop_cmd(campaign_slug: str, yes: bool) -> None:
    """Stop registration on CAMPAIGN_SLUG (staff token).

    Clears the campaign's current cohort through the audited stop-registration
    service. Existing registrations, learner access and the next-edition
    interest form are untouched, and no learner is notified. It fails when the
    campaign has nothing open to stop.
    """
    if not yes:
        click.confirm(f"Stop registration on {campaign_slug}?", abort=True)
    emit(
        get_client().patch(
            f"/api/registration-campaigns/{campaign_slug}/",
            json_body={"current_course": None},
        ),
        "json",
    )


@courses.command("waitlist-move")
@click.argument("campaign_slug")
@click.option(
    "--from-cohort",
    default=None,
    help="Only move registrations currently assigned to this cohort slug.",
)
@click.option(
    "--email",
    "emails",
    multiple=True,
    help="Only move these email addresses (repeatable).",
)
@click.option(
    "--emails-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Plain-text file of email addresses to move (one per line).",
)
@click.option(
    "--no-rollover",
    is_flag=True,
    help="Set rollover=false (notify only, do not auto-enroll on next cohort open).",
)
@click.option("--dry-run", is_flag=True, help="Count matching registrations without writing.")
def waitlist_move_cmd(
    campaign_slug: str,
    from_cohort: str | None,
    emails: tuple[str, ...],
    emails_file: Path | None,
    no_rollover: bool,
    dry_run: bool,
) -> None:
    """Move existing registrations on CAMPAIGN_SLUG onto the next cohort's waitlist.

    The campaign must have registration stopped (no active current cohort).
    """
    body: dict[str, Any] = {"rollover": not no_rollover, "dry_run": dry_run}
    if from_cohort:
        body["from_cohort"] = from_cohort
    email_list = [e.strip() for e in emails if e.strip()]
    if emails_file is not None:
        for line in emails_file.read_text(encoding="utf-8").splitlines():
            cleaned = line.strip()
            if cleaned and not cleaned.startswith("#"):
                email_list.append(cleaned)
    if email_list:
        body["emails"] = email_list
    emit(
        get_client().post(
            f"/api/registration-campaigns/{campaign_slug}/registrations/move-to-waitlist/",
            json_body=body,
        ),
        "json",
    )
