"""Check every project submission's GitHub repository and store its status.

No GitHub API: an anonymous HTTPS HEAD per repository at about one request
per second (``courses.services.repo_availability``). The worker runs the same
check hourly in small batches (``courses.repo_status_jobs``), so each
repository is re-checked weekly and a failure is confirmed an hour later.

First full run (re-checks failures once at the end instead of waiting an hour):

    python manage.py check_project_repos --all --confirm-now --csv /tmp/unavailable.csv
"""

from __future__ import annotations

import csv
from collections import Counter
from typing import Any

from django.core.management.base import BaseCommand

from courses.models.project import UNAVAILABLE_REPO_STATUSES, ProjectSubmission
from courses.services.repo_availability import DEFAULT_DELAY_SECONDS, check_repositories

CSV_FIELDS = (
    "submission_id",
    "repo_status",
    "repo_status_checked_at",
    "github_link",
    "course",
    "cohort",
    "project",
)


def unavailable_rows() -> list[dict[str, Any]]:
    rows = (
        ProjectSubmission.objects.filter(repo_status__in=UNAVAILABLE_REPO_STATUSES)
        .select_related("project__course__course")
        .order_by("project__course__course__slug", "project__course__identifier", "id")
    )
    return [
        {
            "submission_id": row.pk,
            "repo_status": row.repo_status,
            "repo_status_checked_at": row.repo_status_checked_at.isoformat()
            if row.repo_status_checked_at
            else "",
            "github_link": row.github_link,
            "course": row.project.course.course.slug,
            "cohort": row.project.course.identifier,
            "project": row.project.slug,
        }
        for row in rows
    ]


class Command(BaseCommand):
    help = (
        "Check project repositories without the GitHub API and store "
        "ProjectSubmission.repo_status. Never deletes anything."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--all", action="store_true", help="Check every repository, not only the due ones."
        )
        parser.add_argument("--limit", type=int, help="Check at most this many repositories.")
        parser.add_argument(
            "--delay",
            type=float,
            default=DEFAULT_DELAY_SECONDS,
            help="Seconds between requests (default 1).",
        )
        parser.add_argument(
            "--max-seconds", type=float, help="Stop starting new checks after this long."
        )
        parser.add_argument(
            "--confirm-now",
            action="store_true",
            help="Re-check this run's failures once at the end instead of an hour later.",
        )
        parser.add_argument(
            "--csv",
            help="Write unavailable submissions as CSV to this path ('-' for stdout).",
        )
        parser.add_argument("--verbose-log", action="store_true", help="Print one line per check.")

    def handle(self, *args, **options):
        report = check_repositories(
            check_all=options["all"],
            limit=options["limit"],
            delay=options["delay"],
            max_seconds=options["max_seconds"],
            confirm_now=options["confirm_now"],
            log=self.stdout.write if options["verbose_log"] else None,
        )
        self.stdout.write(
            f"Checked {report.checked} repositories; probe results {dict(report.probes)}; "
            f"confirmed at end of run: {report.confirmed_now}"
            + ("; stopped at the time limit" if report.stopped_early else "")
        )
        counts = Counter(ProjectSubmission.objects.values_list("repo_status", flat=True))
        self.stdout.write(f"Submissions by repo_status: {dict(sorted(counts.items()))}")
        if options["csv"]:
            rows = unavailable_rows()
            if options["csv"] == "-":
                self._write_csv(self.stdout, rows)
            else:
                with open(options["csv"], "w", newline="", encoding="utf-8") as output:
                    self._write_csv(output, rows)
                self.stdout.write(f"Wrote {len(rows)} unavailable submissions to {options['csv']}")

    @staticmethod
    def _write_csv(output, rows: list[dict[str, Any]]) -> None:
        writer = csv.DictWriter(output, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
