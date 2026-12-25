import json
import subprocess
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner
from dtc_cli.cli import cli

EXPORT = ["courses", "registration", "export", "campaign"]


def test_registration_export_writes_private_ignored_file_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "--quiet"], check=True)
    Path(".gitignore").write_text(".tmp/\n", encoding="utf-8")
    content = "id,email,name,company,country,region,role,status,created_at,consent\r\n"
    content += "1,synthetic@example.test,,,,,,approved,,True\r\n"
    with patch("dtc_cli.commands.courses.get_client") as client:
        client.return_value.get.return_value = {"content": content, "count": 1}
        result = CliRunner().invoke(cli, [*EXPORT, "--consented-only", "--format", "csv", "--yes"])
    assert result.exit_code == 0, result.output
    assert "synthetic@example.test" not in result.output
    [path] = Path(".tmp").glob("registrations-internal-*.csv")
    assert path.read_bytes() == content.encode()
    assert path.stat().st_mode & 0o777 == 0o600


def test_registration_export_refuses_unconsented_partner_label_before_read():
    with patch("dtc_cli.commands.courses.get_client") as client:
        result = CliRunner().invoke(
            cli, [*EXPORT, "--consented-only=false", "--partner-ready", "--yes"]
        )
    assert result.exit_code == 2
    assert "requires --consented-only=true" in result.output
    client.assert_not_called()


def test_registration_export_counts_only_omits_rows():
    counts = {"total": 2, "consented": 1, "by_status": {"approved": 2}}
    with patch("dtc_cli.commands.courses.get_client") as client:
        client.return_value.get.return_value = counts | {"registrations": ["sensitive"]}
        result = CliRunner().invoke(cli, [*EXPORT, "--counts-only"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == counts
    client.return_value.get.assert_called_once_with(
        "/api/registration-campaigns/campaign/registrations/", params={"view": "export-counts"}
    )


def test_homework_consent_report_uses_cohort_homework_and_campaign():
    report = {"consented": {"count": 1}, "not_consented": {"count": 2}}
    with patch("dtc_cli.commands.course_ops.get_client") as client:
        client.return_value.get.return_value = report
        result = CliRunner().invoke(
            cli,
            [
                "courses",
                "homework-consent",
                "cohort",
                "module2",
                "--campaign",
                "campaign",
                "--counts-only",
            ],
        )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == report
    client.return_value.get.assert_called_once_with(
        "/api/courses/cohort/homeworks/module2/submissions",
        params={"view": "consent-split", "campaign": "campaign", "counts_only": "true"},
    )
