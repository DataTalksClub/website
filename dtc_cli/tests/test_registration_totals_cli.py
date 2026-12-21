"""Tests for ``dtc courses registrations-total`` and ``dtc events registrations-total``."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from click.testing import CliRunner
from dtc_cli.cli import cli


def test_courses_registrations_total_json_and_table() -> None:
    runner = CliRunner()
    payload = {
        "family": None,
        "cohorts": [
            {
                "cohort_id": 7,
                "cohort_slug": "de-zoomcamp-2027",
                "cohort_title": "DE Zoomcamp 2027",
                "family_slug": "de-zoomcamp",
                "family_title": "DE Zoomcamp",
                "visible": True,
                "finished": False,
                "rows": 5,
                "email_confirmed": {"true": 5, "false": 0},
                "status": {"pending": 0, "approved": 5, "rejected": 0},
                "baseline_count": 100,
                "excluded_pre_cutover_rows": 2,
                "site_total": 103,
            },
            {
                "cohort_id": None,
                "cohort_slug": None,
                "cohort_title": "Next cohort",
                "family_slug": None,
                "family_title": None,
                "visible": None,
                "finished": None,
                "rows": 2,
                "email_confirmed": {"true": 1, "false": 1},
                "status": {"pending": 2, "approved": 0, "rejected": 0},
                "baseline_count": 0,
                "excluded_pre_cutover_rows": 0,
                "site_total": 2,
            },
        ],
        "null_cohort": {"rows": 2},
        "totals": {
            "rows": 7,
            "site_total": 105,
            "rows_excluding_null_cohort": 5,
            "site_total_excluding_null_cohort": 103,
        },
    }
    fake_client = MagicMock()
    fake_client.get.return_value = payload
    with patch("dtc_cli.commands.courses.get_client", return_value=fake_client):
        as_json = runner.invoke(cli, ["courses", "registrations-total"])
        as_table = runner.invoke(cli, ["courses", "registrations-total", "--format", "table"])
        as_family = runner.invoke(
            cli, ["courses", "registrations-total", "--family", "de-zoomcamp"]
        )
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output)["totals"]["rows"] == 7
    assert as_table.exit_code == 0, as_table.output
    assert "de-zoomcamp-2027" in as_table.output
    assert "(next cohort)" in as_table.output
    assert "site_total=105" in as_table.output
    assert as_family.exit_code == 0, as_family.output
    fake_client.get.assert_any_call("/api/v1/admin/courses/registrations/totals", params=None)
    fake_client.get.assert_any_call(
        "/api/v1/admin/courses/registrations/totals", params={"family": "de-zoomcamp"}
    )


def test_events_registrations_total_json_and_table() -> None:
    runner = CliRunner()
    payload = {
        "events": [
            {
                "event_id": 9,
                "public_id": 472,
                "slug": "de-zoomcamp-2027-course-launch",
                "title": "DE Zoomcamp 2027 Course Launch",
                "status": "upcoming",
                "is_published": True,
                "start_datetime": "2027-01-15T17:00:00+01:00",
                "site_count": 1060,
                "no_dedup_count": 1061,
                "all_status_count": 1065,
                "provider": {"by_status": {"luma:approved": 900}, "eligible": 900, "total": 901},
                "native": {"by_status": {"confirmed": 160}, "counted": 161, "total": 164},
            }
        ],
        "totals": {
            "events": 477,
            "site_total": 85848,
            "no_dedup_total": 85853,
            "all_status_total": 85968,
        },
        "top": 1,
        "published_only": False,
    }
    fake_client = MagicMock()
    fake_client.get.return_value = payload
    with patch("dtc_cli.commands.events.get_client", return_value=fake_client):
        as_json = runner.invoke(cli, ["events", "registrations-total", "--top", "1"])
        as_table = runner.invoke(
            cli,
            [
                "events",
                "registrations-total",
                "--top",
                "1",
                "--published-only",
                "--format",
                "table",
            ],
        )
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.output)["totals"]["site_total"] == 85848
    assert as_table.exit_code == 0, as_table.output
    assert "1060" in as_table.output
    assert "site_total=85848" in as_table.output
    fake_client.get.assert_any_call(
        "/api/v1/admin/events/registrations/totals", params={"top": "1"}
    )
    fake_client.get.assert_any_call(
        "/api/v1/admin/events/registrations/totals",
        params={"top": "1", "published_only": "true"},
    )


def test_courses_registrations_total_by_source_json_and_table() -> None:
    sources = [
        {"source": "youtube", "label": "YouTube", "rows": 3},
        {"source": "", "label": "Unanswered", "rows": 2},
    ]
    client = MagicMock()
    client.get.return_value = {"totals": {"by_source": sources}}
    runner = CliRunner()
    command = ["courses", "registrations-total", "--family", "de-zoomcamp", "--by-source"]
    with patch("dtc_cli.commands.courses.get_client", return_value=client):
        result = runner.invoke(cli, command)
        table = runner.invoke(cli, [*command, "--format", "table"])
        client.get.return_value = {"totals": {"rows": 5}}
        unsupported = runner.invoke(cli, command)

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == sources
    assert table.exit_code == 0, table.output
    assert "YouTube" in table.output and "Unanswered" in table.output
    assert unsupported.exit_code == 1
    assert "does not report registration sources" in unsupported.output
    client.get.assert_called_with(
        "/api/v1/admin/courses/registrations/totals", params={"family": "de-zoomcamp"}
    )
