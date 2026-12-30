from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from dtc_cli import privacy_backup


def _proc(
    args: list[str],
    returncode: int = 0,
    stdout: str | bytes = "",
    stderr: str | bytes = "",
) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(
        args=args, returncode=returncode, stdout=stdout, stderr=stderr
    )


def _write_dummy_dump(tmp_path: Path) -> Path:
    dump = tmp_path / "sample.dump"
    dump.write_bytes(b"PGDMP" + b"\x00" * 64)
    return dump


def test_restore_check_normal_completion_removes_container_with_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = _write_dummy_dump(tmp_path)
    calls: list[list[str]] = []

    monkeypatch.setattr(privacy_backup.time, "sleep", lambda _: None)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            return _proc(cmd, 0, stdout="container-id\n")
        if "pg_isready" in cmd:
            return _proc(cmd, 0)
        if cmd[-2:] == ["pg_restore", "--list"]:
            toc = (
                b"; Archive created\n"
                b"215; 1259 16389 TABLE public accounts_user postgres\n"
                b"216; 1259 16400 TABLE public courses_course postgres\n"
            )
            return _proc(cmd, 0, stdout=toc)
        if "pg_restore" in cmd:
            return _proc(cmd, 0, stdout=b"")
        if "psql" in cmd:
            return _proc(cmd, 0, stdout="2\n")
        if cmd[:2] == ["docker", "rm"]:
            return _proc(cmd, 0, stdout=b"")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(privacy_backup, "_run", fake_run)

    result = privacy_backup._restore_check(dump, "postgres:16")

    assert result == {
        "image": "postgres:16",
        "tables_expected": 2,
        "tables_restored": 2,
        "ok": True,
    }
    container_name = calls[0][calls[0].index("--name") + 1]
    assert container_name.startswith("dtc-restore-check-")
    assert calls[-1] == ["docker", "rm", "-f", "-v", container_name]


@pytest.mark.parametrize(
    "fail_stage",
    [
        "docker_run",
        "pg_isready_timeout",
        "pg_restore_list",
        "pg_restore_apply",
        "psql_count",
        "table_count_mismatch",
    ],
)
def test_restore_check_error_runs_remove_container_and_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_stage: str
) -> None:
    dump = _write_dummy_dump(tmp_path)
    calls: list[list[str]] = []

    monkeypatch.setattr(privacy_backup.time, "sleep", lambda _: None)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            if fail_stage == "docker_run":
                return _proc(cmd, 125, stderr="docker: Error response from daemon: start failed\n")
            return _proc(cmd, 0, stdout="container-id\n")
        if "pg_isready" in cmd:
            if fail_stage == "pg_isready_timeout":
                return _proc(cmd, 1)
            return _proc(cmd, 0)
        if cmd[-2:] == ["pg_restore", "--list"]:
            if fail_stage == "pg_restore_list":
                return _proc(cmd, 1, stderr=b"pg_restore: error: corrupt archive\n")
            toc = b"215; 1259 16389 TABLE public accounts_user postgres\n"
            return _proc(cmd, 0, stdout=toc)
        if "pg_restore" in cmd:
            if fail_stage == "pg_restore_apply":
                return _proc(cmd, 1, stderr=b"pg_restore: error: could not execute query\n")
            return _proc(cmd, 0, stdout=b"")
        if "psql" in cmd:
            if fail_stage == "psql_count":
                return _proc(cmd, 2, stderr="psql: connection failed\n")
            stdout = "0\n" if fail_stage == "table_count_mismatch" else "1\n"
            return _proc(cmd, 0, stdout=stdout)
        if cmd[:2] == ["docker", "rm"]:
            return _proc(cmd, 0, stdout=b"")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(privacy_backup, "_run", fake_run)

    with pytest.raises(privacy_backup.BackupError) as exc:
        privacy_backup._restore_check(dump, "postgres:16")

    assert exc.value.code == "restore_failed"
    container_name = calls[0][calls[0].index("--name") + 1]
    assert calls[-1] == ["docker", "rm", "-f", "-v", container_name]


def test_restore_check_keyboard_interrupt_removes_container_and_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dump = _write_dummy_dump(tmp_path)
    calls: list[list[str]] = []

    monkeypatch.setattr(privacy_backup.time, "sleep", lambda _: None)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if cmd[:2] == ["docker", "run"]:
            return _proc(cmd, 0, stdout="container-id\n")
        if "pg_isready" in cmd:
            return _proc(cmd, 0)
        if cmd[-2:] == ["pg_restore", "--list"]:
            raise KeyboardInterrupt
        if cmd[:2] == ["docker", "rm"]:
            return _proc(cmd, 0, stdout=b"")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(privacy_backup, "_run", fake_run)

    with pytest.raises(KeyboardInterrupt):
        privacy_backup._restore_check(dump, "postgres:16")

    container_name = calls[0][calls[0].index("--name") + 1]
    assert calls[-1] == ["docker", "rm", "-f", "-v", container_name]


@pytest.mark.parametrize("abort_restore", [False, True])
def test_privacy_backup_cli_cleans_up_restore_container_volumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, abort_restore: bool
) -> None:
    import json
    import shutil

    from click.testing import CliRunner
    from dtc_cli.cli import cli

    state_home = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state_home))
    monkeypatch.setenv("DTC_PG_DUMP_CMP", "fake-pg-dump")
    monkeypatch.setenv(privacy_backup.S3_PREFIX_ENV, "s3://backup-bucket/privacy")
    monkeypatch.setattr(privacy_backup.shutil, "which", lambda _: "/usr/bin/docker")
    monkeypatch.setattr(privacy_backup.time, "sleep", lambda _: None)

    dump_bytes = b"PGDMP" + b"x" * 128
    docker_rm_calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        if cmd == ["fake-pg-dump"]:
            out = kwargs["stdout"]
            assert hasattr(out, "write")
            out.write(dump_bytes)
            return _proc(cmd, 0, stderr=b"")
        if cmd[:3] == ["aws", "s3", "cp"]:
            src, dst = cmd[3], cmd[4]
            if dst.startswith("s3://"):
                assert Path(src).read_bytes() == dump_bytes
            else:
                shutil.copyfile(tmp_path / "uploaded.dump", dst)
            if dst.startswith("s3://"):
                (tmp_path / "uploaded.dump").write_bytes(Path(src).read_bytes())
            return _proc(cmd, 0)
        if cmd[:2] == ["docker", "run"]:
            return _proc(cmd, 0, stdout="cid\n")
        if "pg_isready" in cmd:
            return _proc(cmd, 0)
        if cmd[-2:] == ["pg_restore", "--list"]:
            if abort_restore:
                return _proc(cmd, 1, stderr=b"pg_restore: aborted\n")
            return _proc(
                cmd, 0, stdout=b"215; 1259 16389 TABLE public accounts_customuser postgres\n"
            )
        if "pg_restore" in cmd:
            return _proc(cmd, 0, stdout=b"")
        if "psql" in cmd:
            return _proc(cmd, 0, stdout="1\n")
        if cmd[:2] == ["docker", "rm"]:
            docker_rm_calls.append(cmd)
            return _proc(cmd, 0, stdout=b"")
        raise AssertionError(f"Unexpected command: {cmd}")

    monkeypatch.setattr(privacy_backup, "_run", fake_run)

    result = CliRunner().invoke(cli, ["privacy", "backup", "--database", "cmp"])

    assert len(docker_rm_calls) == 1
    assert docker_rm_calls[0][:4] == ["docker", "rm", "-f", "-v"]
    assert docker_rm_calls[0][4].startswith("dtc-restore-check-")
    if abort_restore:
        assert result.exit_code == 1
        assert "restore_failed" in result.output
    else:
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["restore"]["ok"] is True
        assert payload["restore"]["tables_restored"] == 1
