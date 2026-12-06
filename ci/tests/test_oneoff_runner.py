"""``deploy/oneoff.sh`` runs long production jobs in their own container.

A job run with ``docker exec`` inside web shares web's memory budget and is
SIGKILLed when a rolling deploy stops that container (2026-12-05: an import
pushed web into swap during a crawler burst and died with exit 137 at the
switchover). These tests drive the runner against a fake ``ssh``/``rsync`` on
``PATH`` and pin what keeps a job safe: every remote argument is shell-quoted
(``ssh`` joins argv into one remote line, so an unquoted ``;`` would run on the
host), the job gets its own swap-free memory limit, a label set and no proxy
route, and environment values travel by name only.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "deploy" / "oneoff.sh"


def _fake_bin(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for tool in ("ssh", "rsync"):
        fake = bin_dir / tool
        fake.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\0" "{tool}" "$@" >> "{log}"\n'
            f'printf "\\n" >> "{log}"\n'
            # Keep the heredoc the remote side would execute, for inspection.
            f'[ "{tool}" = ssh ] && cat > "{tmp_path}/stdin-$$.sh"\n'
            "exit 0\n"
        )
        fake.chmod(0o755)
    return bin_dir, log


def _run(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    bin_dir, log = _fake_bin(tmp_path)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "AGENT_SESSION": "test-session"}
    result = subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, env=env, check=False
    )
    calls = []
    if log.exists():
        for line in log.read_text().split("\n"):
            if line:
                calls.append([part for part in line.split("\0") if part])
    return result, calls


def test_script_is_valid_bash() -> None:
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)


def test_job_command_reaches_the_host_quoted(tmp_path: Path) -> None:
    result, calls = _run(
        tmp_path, "run", "--name", "smoke", "--", "sh", "-c", "echo a; id -u > /tmp/x"
    )

    assert result.returncode == 0, result.stderr
    (ssh_call,) = [call for call in calls if call[0] == "ssh"]
    remote_line = ssh_call[-1]
    words = shlex.split(remote_line)
    assert words[:4] == ["sudo", "-n", "bash", "-s"]
    # The remote shell sees the job command as exactly these three words.
    assert words[-3:] == ["sh", "-c", "echo a; id -u > /tmp/x"]


def test_inputs_are_uploaded_before_the_job_starts(tmp_path: Path) -> None:
    source = tmp_path / "export.json"
    source.write_text("{}")

    result, calls = _run(
        tmp_path, "run", "--name", "x", "--input", str(source), "--", "python", "-V"
    )

    assert result.returncode == 0, result.stderr
    tools = [call[0] for call in calls]
    assert tools == ["ssh", "rsync", "ssh"]
    assert str(source) in calls[1]


def test_invalid_names_are_refused_before_any_remote_call(tmp_path: Path) -> None:
    for index, name in enumerate(("Bad Name", "a;b", "")):
        workdir = tmp_path / str(index)
        workdir.mkdir()
        result, calls = _run(workdir, "run", "--name", name, "--", "true")
        assert result.returncode == 64
        assert calls == []


def test_container_contract() -> None:
    text = SCRIPT.read_text()

    assert "docker exec" not in text.replace("`docker exec`", "")
    assert '--memory "$memory" --memory-swap "$memory"' in text
    for label in ("website.oneoff=true", "agent.session=", "traefik.enable=false"):
        assert label in text
    # Values never go to disk or argv: variables are exported and passed by name.
    assert "--env-file" not in text
    assert 'env_names+=(--env "$key")' in text
    assert "--filter health=healthy" in text


def test_job_shares_only_the_media_root_mount_of_web() -> None:
    # The course repository importer writes lesson assets to default_storage;
    # without web's MEDIA_ROOT bind mount the job dies on a read-only path.
    text = SCRIPT.read_text()

    assert "s/^MEDIA_ROOT=//p" in text
    assert '[ "$mount_target" = "$media_root" ]' in text
    assert 'mounts+=(--mount "type=bind,source=$mount_source,target=$mount_target")' in text
