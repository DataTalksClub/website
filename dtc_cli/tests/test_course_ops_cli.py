"""``dtc courses`` cohort operations over ``/api/courses/`` (HTTP mocked)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import click
import pytest
from click.testing import CliRunner
from dtc_cli.cli import cli

PARITY = Path(__file__).resolve().parents[1] / "course_api_parity.json"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

HOMEWORK = {
    "id": 7,
    "slug": "hw09",
    "title": "Homework 9",
    "due_date": "2026-12-10T23:00:00+00:00",
    "state": "OP",
    "questions_count": 6,
    "submissions_count": 212,
    "can_delete": False,
    "delete_blockers": ["not_closed", "has_submissions"],
}
PROJECT = {
    "id": 3,
    "slug": "midterm",
    "title": "Midterm project",
    "submission_due_date": "2026-11-20T23:00:00+00:00",
    "peer_review_due_date": "2026-12-01T23:00:00+00:00",
    "state": "PR",
    "submissions_count": 95,
    "can_delete": False,
    "delete_blockers": ["not_closed", "has_submissions"],
}


def run(args: list[str], fake: MagicMock) -> Any:
    with (
        patch("dtc_cli.commands.course_ops.get_client", return_value=fake),
        patch("dtc_cli.commands.course_ops._now", return_value=NOW),
    ):
        return CliRunner().invoke(cli, ["courses", *args])


def plan_of(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def no_writes(fake: MagicMock) -> None:
    fake.post.assert_not_called()
    fake.patch.assert_not_called()
    fake.delete.assert_not_called()


def routed(responses: dict[str, Any]) -> MagicMock:
    fake = MagicMock()
    fake.get.side_effect = lambda path, **_: json.loads(json.dumps(responses[path]))
    return fake


def test_cohort_shows_items_with_state_due_dates_and_submission_counts() -> None:
    fake = routed(
        {
            "/api/courses/ml-zoomcamp-2026/": {
                "slug": "ml-zoomcamp-2026",
                "title": "ML Zoomcamp 2026",
                "finished": False,
                "visible": True,
                "project_passing_score": 14,
                "min_projects_to_pass": 2,
                "homeworks": [{"slug": "hw09", "state": "OP"}],
                "projects": [{"slug": "midterm", "state": "PR"}],
            },
            "/api/courses/ml-zoomcamp-2026/homeworks/": {"homeworks": [HOMEWORK]},
            "/api/courses/ml-zoomcamp-2026/projects/": {"projects": [PROJECT]},
        }
    )
    table = run(["cohort", "ml-zoomcamp-2026"], fake)
    assert table.exit_code == 0, table.output
    assert "project_passing_score=14" in table.output
    hw_line = next(line for line in table.output.splitlines() if line.startswith("hw09"))
    assert hw_line.split()[:6] == ["hw09", "OP", "(open)", "2026-12-10", "23:00", "6"]
    assert " 212 " in hw_line
    pr_line = next(line for line in table.output.splitlines() if line.startswith("midterm"))
    assert "PR (peer reviewing)" in pr_line
    assert "2026-11-20 23:00" in pr_line and "2026-12-01 23:00" in pr_line
    assert " 95 " in pr_line

    raw = plan_of(run(["cohort", "ml-zoomcamp-2026", "--json"], fake))
    assert raw["homeworks"] == [HOMEWORK]
    assert raw["projects"] == [PROJECT]
    no_writes(fake)


def test_homework_show_reads_by_slug_or_by_id() -> None:
    fake = MagicMock()
    fake.get.return_value = HOMEWORK
    assert run(["homework-show", "ml-zoomcamp-2026", "hw09"], fake).exit_code == 0
    assert run(["homework-show", "ml-zoomcamp-2026", "7"], fake).exit_code == 0
    assert [c.args[0] for c in fake.get.call_args_list] == [
        "/api/courses/ml-zoomcamp-2026/homeworks/by-slug/hw09/",
        "/api/courses/ml-zoomcamp-2026/homeworks/7/",
    ]


@pytest.mark.parametrize("homework", ["hw09", "7"])
def test_homework_submissions_requests_summary(homework: str) -> None:
    summary = {"homework_state": "OP", "submissions": []}
    path = "/api/courses/ml-zoomcamp-2026/homeworks/hw09/submissions"
    fake = routed({path: summary, "/api/courses/ml-zoomcamp-2026/homeworks/7/": HOMEWORK})

    result = run(["homework-submissions", "ml-zoomcamp-2026", homework], fake)

    assert plan_of(result) == summary
    fake.get.assert_called_with(path, params={"view": "summary"})
    assert fake.get.call_count == (2 if homework == "7" else 1)
    no_writes(fake)


def test_homework_submissions_rejects_full_export_from_older_server() -> None:
    fake = MagicMock()
    fake.get.return_value = {"submissions": [{"answers": ["private answer"]}]}

    result = run(["homework-submissions", "ml-zoomcamp-2026", "hw09"], fake)

    assert result.exit_code == 1
    assert "did not return a homework submissions summary" in result.stderr
    assert result.stdout == ""


def test_cohort_update_sends_only_the_named_fields() -> None:
    fake = MagicMock()
    fake.patch.return_value = {"slug": "ml-zoomcamp-2026", "finished": True}
    result = run(
        ["cohort-update", "ml-zoomcamp-2026", "--finished", "--project-passing-score", "14"], fake
    )
    assert result.exit_code == 0, result.output
    fake.patch.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2026/",
        json_body={"project_passing_score": 14, "finished": True},
    )
    hidden = run(["cohort-update", "ml-zoomcamp-2026", "--hidden", "--unfinished"], fake)
    assert hidden.exit_code == 0, hidden.output
    assert fake.patch.call_args.kwargs["json_body"] == {"finished": False, "visible": False}
    year = run(["cohort-update", "ml-zoomcamp-2026", "--year", "2027"], fake)
    assert year.exit_code == 0, year.output
    assert fake.patch.call_args.kwargs["json_body"] == {"year": 2027}
    empty = run(["cohort-update", "ml-zoomcamp-2026"], fake)
    assert empty.exit_code == 2
    assert "Name at least one field" in empty.output


def test_homework_score_plans_by_default_and_changes_nothing() -> None:
    fake = MagicMock()
    fake.get.return_value = HOMEWORK
    result = run(["homework-score", "ml-zoomcamp-2026", "hw09"], fake)
    plan = plan_of(result)
    assert plan["plan"] == "score homework"
    assert plan["applied"] is False
    assert (plan["homework"], plan["state"], plan["submissions_count"]) == ("hw09", "OP", 212)
    assert plan["due_date"] == "2026-12-10T23:00:00+00:00"
    assert "emails a score notification to each of the 212 submitters" in plan["effect"]
    assert plan["warnings"] == []
    assert "Re-run with --yes" in result.stderr
    fake.get.assert_called_once_with("/api/courses/ml-zoomcamp-2026/homeworks/by-slug/hw09/")
    no_writes(fake)


def test_homework_score_plan_warns_when_already_scored_or_not_yet_due() -> None:
    fake = MagicMock()
    fake.get.return_value = {**HOMEWORK, "state": "SC", "due_date": "2026-12-25T23:00:00+00:00"}
    plan = plan_of(run(["homework-score", "ml-zoomcamp-2026", "hw09"], fake))
    assert plan["warnings"] == [
        "The homework is already scored (SC).",
        "The due date has not passed yet.",
    ]
    no_writes(fake)


def test_homework_score_with_yes_posts_to_the_score_route() -> None:
    fake = MagicMock()
    fake.post.return_value = {"status": "OK", "state": "SC", "rescored_submissions_count": 212}
    by_slug = run(["homework-score", "ml-zoomcamp-2026", "hw09", "--yes"], fake)
    by_id = run(["homework-score", "ml-zoomcamp-2026", "7", "--yes"], fake)
    assert json.loads(by_slug.stdout)["state"] == "SC"
    assert by_id.exit_code == 0, by_id.output
    assert [c.args[0] for c in fake.post.call_args_list] == [
        "/api/courses/ml-zoomcamp-2026/homeworks/by-slug/hw09/score/",
        "/api/courses/ml-zoomcamp-2026/homeworks/7/score/",
    ]
    fake.get.assert_not_called()


def test_project_score_plans_by_default_and_posts_with_yes() -> None:
    fake = MagicMock()
    fake.get.return_value = PROJECT
    fake.post.return_value = {"status": "OK", "state": "CO", "passed_submissions_count": 80}
    plan = plan_of(run(["project-score", "ml-zoomcamp-2026", "midterm"], fake))
    assert plan["plan"] == "score project"
    assert (plan["project"], plan["state"], plan["submissions_count"]) == ("midterm", "PR", 95)
    assert plan["peer_review_due_date"] == "2026-12-01T23:00:00+00:00"
    assert "emails the result to each of the 95 submitters" in plan["effect"]
    assert plan["warnings"] == []
    no_writes(fake)

    done = run(["project-score", "ml-zoomcamp-2026", "midterm", "--yes"], fake)
    assert json.loads(done.stdout)["state"] == "CO"
    fake.post.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2026/projects/by-slug/midterm/score/"
    )


def test_project_score_plan_warns_when_the_project_is_not_in_peer_review() -> None:
    fake = MagicMock()
    fake.get.return_value = {**PROJECT, "state": "CS"}
    plan = plan_of(run(["project-score", "ml-zoomcamp-2026", "midterm"], fake))
    assert plan["warnings"] == [
        "The project is CS (collecting submissions); scoring expects PR (peer reviewing)."
    ]


def test_project_assign_reviews_plans_by_default_and_posts_with_yes() -> None:
    fake = MagicMock()
    fake.get.return_value = {**PROJECT, "state": "CS"}
    fake.post.return_value = {"status": "OK", "state": "PR", "assigned_peer_reviews_count": 285}
    plan = plan_of(run(["project-assign-reviews", "ml-zoomcamp-2026", "midterm"], fake))
    assert plan["plan"] == "assign peer reviews"
    assert plan["warnings"] == []
    assert "emails their assignments to each of the 95 submitters" in plan["effect"]
    no_writes(fake)

    done = run(["project-assign-reviews", "ml-zoomcamp-2026", "3", "--yes"], fake)
    assert done.exit_code == 0, done.output
    fake.post.assert_called_once_with("/api/courses/ml-zoomcamp-2026/projects/3/assign-reviews/")


def test_homework_state_plans_by_default_and_patches_with_yes() -> None:
    fake = MagicMock()
    fake.get.return_value = {**HOMEWORK, "state": "CL"}
    fake.patch.return_value = {**HOMEWORK, "state": "OP"}
    plan = plan_of(run(["homework-state", "ml-zoomcamp-2026", "hw09", "open"], fake))
    assert plan["plan"] == "set homework state"
    assert (plan["state"], plan["new_state"]) == ("CL", "OP")
    assert plan["effect"] == "Changes the state from CL (closed) to OP (open). No email is sent."
    no_writes(fake)

    done = run(["homework-state", "ml-zoomcamp-2026", "hw09", "closed", "--yes"], fake)
    assert done.exit_code == 0, done.output
    fake.patch.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2026/homeworks/by-slug/hw09/", json_body={"state": "CL"}
    )
    manual = plan_of(run(["homework-state", "ml-zoomcamp-2026", "hw09", "sc"], fake))
    assert manual["new_state"] == "SC"
    assert "scores nothing and emails nobody" in manual["warnings"][0]


def test_project_state_accepts_names_and_codes_and_patches_with_yes() -> None:
    fake = MagicMock()
    fake.get.return_value = {**PROJECT, "state": "CL"}
    fake.patch.return_value = {**PROJECT, "state": "CS"}
    plan = plan_of(run(["project-state", "ml-zoomcamp-2026", "capstone2", "open"], fake))
    assert (plan["state"], plan["new_state"]) == ("CL", "CS")
    assert plan["effect"] == (
        "Changes the state from CL (closed) to CS (collecting submissions). No email is sent."
    )
    no_writes(fake)

    for value, code in (
        ("open", "CS"),
        ("CS", "CS"),
        ("closed", "CL"),
        ("peer-review", "PR"),
        ("co", "CO"),
    ):
        done = run(["project-state", "ml-zoomcamp-2026", "capstone2", value, "--yes"], fake)
        assert done.exit_code == 0, done.output
        fake.patch.assert_called_with(
            "/api/courses/ml-zoomcamp-2026/projects/by-slug/capstone2/", json_body={"state": code}
        )
    refused = run(["project-state", "ml-zoomcamp-2026", "capstone2", "OP", "--yes"], fake)
    assert refused.exit_code == 2
    assert fake.patch.call_count == 5

    same = plan_of(run(["project-state", "ml-zoomcamp-2026", "capstone2", "closed"], fake))
    assert same["warnings"] == ["The project is already CL."]


def test_project_deadline_offers_the_states_the_api_accepts() -> None:
    fake = MagicMock()
    fake.patch.return_value = {"ok": True}
    with patch("dtc_cli.commands.courses.get_client", return_value=fake):
        ok = CliRunner().invoke(
            cli, ["courses", "project-deadline", "ml-zoomcamp-2026", "capstone2", "--state", "CS"]
        )
        refused = CliRunner().invoke(
            cli, ["courses", "project-deadline", "ml-zoomcamp-2026", "capstone2", "--state", "OP"]
        )
    assert ok.exit_code == 0, ok.output
    assert refused.exit_code == 2
    fake.patch.assert_called_once_with(
        "/api/courses/ml-zoomcamp-2026/projects/by-slug/capstone2/", json_body={"state": "CS"}
    )


def test_delete_plans_with_the_servers_blockers_and_deletes_with_yes() -> None:
    fake = MagicMock()
    fake.get.return_value = HOMEWORK
    fake.delete.return_value = {"deleted": True}
    plan = plan_of(run(["homework-delete", "ml-zoomcamp-2026", "hw09"], fake))
    assert plan["plan"] == "delete homework"
    assert plan["can_delete"] is False
    assert plan["warnings"] == ["The server will refuse: not_closed, has_submissions."]
    no_writes(fake)

    assert run(["homework-delete", "ml-zoomcamp-2026", "hw09", "--yes"], fake).exit_code == 0
    assert run(["project-delete", "ml-zoomcamp-2026", "attempt-3", "--yes"], fake).exit_code == 0
    assert [c.args[0] for c in fake.delete.call_args_list] == [
        "/api/courses/ml-zoomcamp-2026/homeworks/by-slug/hw09/",
        "/api/courses/ml-zoomcamp-2026/projects/by-slug/attempt-3/",
    ]


def cohort(slug: str, *, finished: bool, homeworks: list, projects: list) -> dict[str, Any]:
    return {"slug": slug, "finished": finished, "homeworks": homeworks, "projects": projects}


def hw(slug: str, state: str, due: str) -> dict[str, Any]:
    return {"slug": slug, "title": slug, "state": state, "due_date": due}


def pr(slug: str, state: str, submission_due: str, review_due: str) -> dict[str, Any]:
    return {
        "slug": slug,
        "title": slug,
        "state": state,
        "submission_due_date": submission_due,
        "peer_review_due_date": review_due,
    }


PAST, LATER, FUTURE = (
    "2026-12-08T12:00:00+00:00",
    "2026-12-16T11:00:00+00:00",
    "2027-01-10T23:00:00+00:00",
)
OVERDUE_API = {
    "/api/courses/": {
        "courses": [{"slug": "old-2025"}, {"slug": "ml-zoomcamp-2026"}, {"slug": "de-2027"}]
    },
    # A finished cohort: its closed project is not reported, its stuck homework is.
    "/api/courses/old-2025/": cohort(
        "old-2025",
        finished=True,
        homeworks=[hw("hw1", "OP", PAST)],
        projects=[pr("never-opened", "CL", PAST, PAST), pr("done", "CO", PAST, PAST)],
    ),
    "/api/courses/ml-zoomcamp-2026/": cohort(
        "ml-zoomcamp-2026",
        finished=False,
        homeworks=[
            hw("hw08", "SC", PAST),
            hw("hw10", "OP", FUTURE),
            hw("hw-closed", "CL", PAST),
        ],
        projects=[
            pr("midterm", "PR", PAST, LATER),
            pr("capstone1", "CS", PAST, FUTURE),
            pr("capstone2", "CL", FUTURE, FUTURE),
            pr("reviewing", "PR", PAST, FUTURE),
            pr("collecting", "CS", FUTURE, FUTURE),
        ],
    ),
    "/api/courses/de-2027/": cohort("de-2027", finished=False, homeworks=[], projects=[]),
    "/api/courses/old-2025/homeworks/": {"homeworks": [{"slug": "hw1", "submissions_count": 5}]},
    "/api/courses/ml-zoomcamp-2026/projects/": {
        "projects": [
            {"slug": "midterm", "submissions_count": 95},
            {"slug": "capstone1", "submissions_count": 40},
            {"slug": "capstone2", "submissions_count": 0},
        ]
    },
}


def test_overdue_lists_only_unscored_items_past_their_deadline() -> None:
    fake = routed(OVERDUE_API)
    data = plan_of(run(["overdue", "--json"], fake))
    assert data["cohorts_checked"] == 3
    assert data["checked_at"] == NOW.isoformat()
    rows = {
        (r["cohort"], r["slug"]): (
            r["kind"],
            r["reason"],
            r["days_overdue"],
            r["submissions_count"],
        )
        for r in data["items"]
    }
    assert rows == {
        ("old-2025", "hw1"): ("homework", "open_past_due", 10, 5),
        ("ml-zoomcamp-2026", "midterm"): ("project", "peer_review_past_due", 2, 95),
        ("ml-zoomcamp-2026", "capstone1"): ("project", "submissions_past_due", 10, 40),
        ("ml-zoomcamp-2026", "capstone2"): ("project", "closed_in_unfinished_cohort", None, 0),
    }
    assert [r["next"] for r in data["items"]] == [
        "dtc courses homework-score old-2025 hw1",
        "dtc courses project-score ml-zoomcamp-2026 midterm",
        "dtc courses project-assign-reviews ml-zoomcamp-2026 capstone1",
        "dtc courses project-state ml-zoomcamp-2026 capstone2 open",
    ]
    # Submission counts are read only for the cohorts and kinds that have a row.
    assert "/api/courses/ml-zoomcamp-2026/homeworks/" not in [
        c.args[0] for c in fake.get.call_args_list
    ]
    no_writes(fake)


def test_overdue_table_and_single_cohort_filter() -> None:
    fake = routed(OVERDUE_API)
    table = run(["overdue", "--cohort", "ml-zoomcamp-2026"], fake)
    assert table.exit_code == 0, table.output
    assert "/api/courses/" not in [c.args[0] for c in fake.get.call_args_list]
    line = next(x for x in table.output.splitlines() if " midterm " in x)
    assert "PR (peer_review_past_due)" in line
    assert "2026-12-16 11:00" in line
    assert "dtc courses project-score ml-zoomcamp-2026 midterm" in line
    assert "hw1" not in table.output
    assert "3 item(s) in 1 cohort(s) checked." in table.output

    clean = run(["overdue", "--cohort", "de-2027"], routed(OVERDUE_API))
    assert clean.output == "Nothing overdue in 1 cohort(s).\n"


def test_overdue_flags_closed_coursework_due_soon_and_zero_passing_score() -> None:
    due = "2026-12-25T12:00:00+00:00"
    slug = "live-2026"
    detail = cohort(
        slug,
        finished=False,
        homeworks=[hw("hw", "CL", due)],
        projects=[pr("project", "CL", due, FUTURE)],
    )
    detail["project_passing_score"] = 0
    fake = routed(
        {
            f"/api/courses/{slug}/": detail,
            f"/api/courses/{slug}/homeworks/": {"homeworks": []},
            f"/api/courses/{slug}/projects/": {"projects": []},
        }
    )
    data = plan_of(run(["overdue", "--cohort", slug, "--json"], fake))
    assert {row["kind"]: row["reason"] for row in data["items"]} == {
        "homework": "closed_due_within_7_days",
        "project": "closed_due_within_7_days",
        "cohort": "project_passing_score_zero",
    }
    no_writes(fake)


def test_package_mail_preview_and_test_send() -> None:
    fake = MagicMock()
    fake.post.return_value = {"subject": "Welcome"}
    preview = run(["package-mail", "preview", "de-zoomcamp-2027", "--recipient-name", "Orin"], fake)
    assert json.loads(preview.stdout)["subject"] == "Welcome"
    fake.post.assert_called_once_with(
        "/api/courses/de-zoomcamp-2027/package-mail/preview/",
        json_body={"recipient_name": "Orin"},
    )

    fake.post.reset_mock()
    send = [
        "package-mail",
        "test-send",
        "de-zoomcamp-2027",
        "--recipient",
        "orin@datatalks.club",
        "--purpose",
        "enrollment-confirmation",
    ]
    plan = plan_of(run(send, fake))
    assert plan["applied"] is False
    fake.post.assert_not_called()

    assert run([*send, "--yes"], fake).exit_code == 0
    fake.post.assert_called_once_with(
        "/api/courses/de-zoomcamp-2027/package-mail/test-send/",
        json_body={
            "purpose": "enrollment-confirmation",
            "recipient": "orin@datatalks.club",
            "confirm": True,
        },
    )


def test_every_command_in_the_parity_list_exists() -> None:
    routes = json.loads(PARITY.read_text(encoding="utf-8"))["routes"]
    commands = {
        entry for methods in routes.values() for entry in methods.values() if isinstance(entry, str)
    }
    assert "dtc courses homework-score" in commands
    for command in sorted(commands):
        node: click.Command = cli
        for name in command.split()[1:]:
            assert isinstance(node, click.Group), command
            found = node.get_command(click.Context(node), name)
            if found is None:
                pytest.fail(f"{command}: no such dtc command")
            node = found
        assert not isinstance(node, click.Group), f"{command} is a group, not a command"
