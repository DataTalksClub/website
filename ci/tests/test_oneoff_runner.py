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

import json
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


def test_job_shares_only_the_media_root_mount_of_web() -> None:
    # The course repository importer writes lesson assets to default_storage;
    # without web's MEDIA_ROOT bind mount the job dies on a read-only path.
    text = SCRIPT.read_text()

    assert 'media_root="$(source_env MEDIA_ROOT)"' in text
    assert '[ "$mount_target" = "$media_root" ]' in text
    assert 'mounts+=(--mount "type=bind,source=$mount_source,target=$mount_target")' in text


def test_default_host_follows_the_target(tmp_path: Path) -> None:
    # Production web moved to contabo-c on 16 December 2026 and staging runs on
    # contabo-b; the old default host (contabo-a) is the CI box without a single
    # web container, so every production job ended with "no healthy web".
    expected = {"production": "contabo-c", "staging": "contabo-b"}
    for target, host in expected.items():
        workdir = tmp_path / target
        workdir.mkdir()
        result, calls = _run(workdir, "run", "--name", "x", "--target", target, "--", "true")
        assert result.returncode == 0, result.stderr
        (ssh_call,) = [call for call in calls if call[0] == "ssh"]
        assert ssh_call[-2] == host

    workdir = tmp_path / "status"
    workdir.mkdir()
    result, calls = _run(workdir, "status")
    assert result.returncode == 0, result.stderr
    assert calls[0][-2] == "contabo-c"

    workdir = tmp_path / "logs"
    workdir.mkdir()
    result, calls = _run(workdir, "logs", "--target", "staging", "website-oneoff-x-1")
    assert result.returncode == 0, result.stderr
    assert "contabo-b" in calls[0]


def test_oneoff_host_override_wins(tmp_path: Path) -> None:
    bin_dir, log = _fake_bin(tmp_path)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "ONEOFF_HOST": "recovery-host"}
    subprocess.run(["bash", str(SCRIPT), "run", "--name", "x", "--", "true"], env=env, check=True)
    assert "recovery-host" in log.read_text().split("\0")


def test_unknown_target_is_refused_before_any_remote_call(tmp_path: Path) -> None:
    result, calls = _run(tmp_path, "run", "--name", "x", "--target", "prod", "--", "true")
    assert result.returncode == 64
    assert calls == []


_FAKE_DOCKER = r"""#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
args = sys.argv[1:]
if args[0] == "ps":
    prefix = next(a for a in args if a.startswith("name=^"))[len("name=^"):]
    for name, info in state["containers"].items():
        if name.startswith(prefix):
            print(f"{info['created']}	{name}")
elif args[0] == "inspect":
    fmt, name = args[2], args[3]
    info = state["containers"][name]
    if ".State.Status" in fmt:
        print(info["state"])
    elif "println .IPAddress" in fmt:
        print(info["address"])
    elif ".Config.Image" in fmt:
        print("ghcr.io/example/website:tag")
    elif "$name" in fmt:
        print("coolify ")
    elif ".Config.WorkingDir" in fmt:
        print("/app")
    elif ".Mounts" in fmt:
        for mount in info.get("mounts", []):
            print("\t".join(mount))
    elif "println ." in fmt:
        for pair in info.get("env", []):
            print(pair)
elif args[0] == "run":
    with open(os.environ["FAKE_RUN_LOG"], "w") as handle:
        json.dump(args, handle)
"""

_FAKE_CURL = r"""#!/usr/bin/env python3
import json, os, sys
state = json.load(open(os.environ["FAKE_STATE"]))
code = state["http"].get(sys.argv[-1], "000")
sys.stdout.write(code)
sys.exit(0 if code != "000" else 7)
"""


def _remote_selection(tmp_path: Path, state: dict[str, object]) -> tuple[int, str, list[str]]:
    """Run the remote half of ``run`` against a fake docker, curl and install."""
    result, _calls = _run(tmp_path, "run", "--name", "x", "--", "python", "-V")
    assert result.returncode == 0, result.stderr
    (remote_script,) = [path for path in tmp_path.glob("stdin-*.sh") if path.stat().st_size]
    prefixes = "nax9srpks6z7w1jgpebiuwuo- d18vjytnnuq6xyzi71ulnnhk-"
    assert prefixes in SCRIPT.read_text()

    host_bin = tmp_path / "host-bin"
    host_bin.mkdir()
    for tool, body in (("docker", _FAKE_DOCKER), ("curl", _FAKE_CURL)):
        (host_bin / tool).write_text(body)
        (host_bin / tool).chmod(0o755)
    (host_bin / "install").write_text("#!/bin/sh\nexit 0\n")
    (host_bin / "install").chmod(0o755)
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps(state))
    run_log = tmp_path / "run.json"
    env = {
        **os.environ,
        "PATH": f"{host_bin}:{os.environ['PATH']}",
        "FAKE_STATE": str(state_file),
        "FAKE_RUN_LOG": str(run_log),
    }
    remote = subprocess.run(
        ["bash", str(remote_script), "job-1", prefixes, "production", "2g", "2", "s", "", "true"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    started = json.loads(run_log.read_text()) if run_log.exists() else []
    return remote.returncode, remote.stderr, started


def _source_label(started: list[str]) -> str:
    (label,) = [arg for arg in started if arg.startswith("website.oneoff.source=")]
    return label.removeprefix("website.oneoff.source=")


def test_job_starts_from_a_ready_web_container_without_a_docker_healthcheck(
    tmp_path: Path,
) -> None:
    # The production web containers have no Docker healthcheck (the rolling
    # deploy gates on HTTP checks since 15 December 2026), so the old
    # ``--filter health=healthy`` matched nothing and no job could start.
    code, stderr, started = _remote_selection(
        tmp_path,
        {
            "containers": {
                "nax9srpks6z7w1jgpebiuwuo-1": {
                    "created": "2026-12-18 17:07:20",
                    "state": "running none",
                    "address": "172.18.0.24",
                }
            },
            "http": {
                "http://172.18.0.24:8099/ready": "200",
                "http://172.18.0.24:8000/health/ready": "200",
            },
        },
    )

    assert code == 0, stderr
    assert _source_label(started) == "nax9srpks6z7w1jgpebiuwuo-1"


def test_draining_or_unready_web_is_skipped_for_the_other_replica(tmp_path: Path) -> None:
    code, stderr, started = _remote_selection(
        tmp_path,
        {
            "containers": {
                # Newest container of the preferred replica is still booting.
                "nax9srpks6z7w1jgpebiuwuo-2": {
                    "created": "2026-12-18 18:00:00",
                    "state": "running none",
                    "address": "172.18.0.30",
                },
                # Its predecessor is being drained by the deploy.
                "nax9srpks6z7w1jgpebiuwuo-1": {
                    "created": "2026-12-18 17:07:20",
                    "state": "running none",
                    "address": "172.18.0.24",
                },
                "d18vjytnnuq6xyzi71ulnnhk-1": {
                    "created": "2026-12-18 17:08:40",
                    "state": "running none",
                    "address": "172.18.0.25",
                },
            },
            "http": {
                "http://172.18.0.24:8099/ready": "503",
                "http://172.18.0.24:8000/health/ready": "200",
                "http://172.18.0.25:8099/ready": "200",
                "http://172.18.0.25:8000/health/ready": "200",
            },
        },
    )

    assert code == 0, stderr
    assert _source_label(started) == "d18vjytnnuq6xyzi71ulnnhk-1"


def test_no_job_starts_when_no_web_container_is_ready(tmp_path: Path) -> None:
    code, stderr, started = _remote_selection(
        tmp_path,
        {
            "containers": {
                "nax9srpks6z7w1jgpebiuwuo-1": {
                    "created": "2026-12-18 17:07:20",
                    "state": "running unhealthy",
                    "address": "172.18.0.24",
                },
                "d18vjytnnuq6xyzi71ulnnhk-1": {
                    "created": "2026-12-18 17:08:40",
                    "state": "running none",
                    "address": "172.18.0.25",
                },
            },
            "http": {"http://172.18.0.25:8000/health/ready": "503"},
        },
    )

    assert code == 69
    assert "no ready production web container" in stderr
    assert started == []


def test_job_gets_the_settings_module_that_is_mounted_into_web(tmp_path: Path) -> None:
    # Production web runs with DJANGO_SETTINGS_MODULE=website.settings.cdn, a
    # host file bind-mounted into the container and absent from the image. A
    # job that copies only the environment dies on its first Django import.
    code, stderr, started = _remote_selection(
        tmp_path,
        {
            "containers": {
                "nax9srpks6z7w1jgpebiuwuo-1": {
                    "created": "2026-12-18 17:07:20",
                    "state": "running none",
                    "address": "172.18.0.24",
                    "env": ["DJANGO_SETTINGS_MODULE=website.settings.cdn", "MEDIA_ROOT=/media"],
                    "mounts": [
                        ["bind", "/data/assets/rolling-launch.py", "/opt/rolling-launch.py"],
                        ["bind", "/data/assets/dtc-cdn.py", "/app/website/settings/cdn.py"],
                        ["bind", "/data/media", "/media"],
                        ["volume", "/var/lib/docker/volumes/x", "/app/website/settings/cdn.py"],
                    ],
                }
            },
            "http": {"http://172.18.0.24:8000/health/ready": "200"},
        },
    )

    assert code == 0, stderr
    shared = [arg for arg in started if "target=/oneoff/" not in arg and "type=bind" in arg]
    assert shared == [
        "type=bind,source=/data/assets/dtc-cdn.py,target=/app/website/settings/cdn.py,readonly",
        "type=bind,source=/data/media,target=/media",
    ]
