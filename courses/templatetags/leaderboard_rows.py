"""Render a leaderboard page without resolving template variables per cell."""

from django import template
from django.urls import reverse
from django.utils.html import format_html, format_html_join

from courses.templatetags.custom_filters import thousands

register = template.Library()


def _stars(projects):
    return format_html_join(
        " ",
        '<span class="leaderboard-passed{}" title="Passed {}">'
        '<span aria-hidden="true">★</span> '
        '<span class="sr-only">Passed {}</span></span>',
        (
            (" " + p["star_class"] if p.get("star_class") else "", p["title"], p["title"])
            for p in projects
        ),
    )


@register.simple_tag
def leaderboard_rows(enrollments, current_id, course):
    """Keep the viewer marker request-local and escape every dynamic field."""

    def cells(row):
        own = row["id"] == current_id
        url = row.get("breakdown_url") or reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": course.course.slug,
                "cohort_identifier": course.identifier,
                "enrollment_id": row["id"],
            },
        )
        return (
            " leaderboard-row-you" if own else "",
            row["id"],
            thousands(row["position_on_leaderboard"]),
            url,
            row["display_name"],
            format_html('<span class="status-pill status-pill-open">{}</span>', "you")
            if own
            else "",
            _stars(row["passed_projects"]),
            row["total_score"],
        )

    return format_html_join(
        "\n",
        '<div class="list-row leaderboard-row{}"'
        ' style="--row-cols: 4rem minmax(0,1fr) 6rem" id="record-{}">'
        '<p class="leaderboard-rank"><span class="sr-only">Position</span> {}</p>'
        '<p class="leaderboard-name"><a href="{}" rel="nofollow">{}</a> {} {}</p>'
        '<p class="leaderboard-score"><span class="sr-only">Total score</span> {}</p></div>',
        (cells(row) for row in enrollments),
    )
