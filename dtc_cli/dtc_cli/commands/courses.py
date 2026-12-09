"""``dtc courses`` -- peer-review status and assignment."""

from __future__ import annotations

import click

from dtc_cli.client import get_client
from dtc_cli.output import emit

API = "/api/v1/admin"


@click.group()
def courses() -> None:
    """Manage DataTalks.Club courses and peer reviews."""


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
