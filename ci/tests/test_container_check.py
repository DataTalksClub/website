import json
import subprocess
from pathlib import Path

import pytest

from ci import container_check


def test_relative_repository_uses_absolute_bind_and_rejects_docker_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    revision = "a" * 40
    architecture = container_check.host_cpu_architecture()

    def run(
        arguments: list[str],
        *,
        cwd: Path,
        capture: bool = False,
        expected_success: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        assert cwd == tmp_path
        if arguments[1:3] == ["image", "inspect"]:
            stdout = json.dumps(
                [
                    {
                        "Architecture": architecture.image_architecture,
                        "Config": {
                            "User": "10001:10001",
                            "Labels": {"org.opencontainers.image.revision": revision},
                        },
                    }
                ]
            )
        elif "id" in arguments:
            stdout = "10001"
        elif "--mount" in arguments:
            source = tmp_path / ".tmp" / "verification-container" / revision / "absent"
            mount = arguments[arguments.index("--mount") + 1]
            assert mount == f"type=bind,source={source},target=/app/staticfiles,readonly"
            assert capture and not expected_success
            return subprocess.CompletedProcess(arguments, 125, "", "docker: invalid bind")
        else:
            stdout = ""
        return subprocess.CompletedProcess(arguments, 0, stdout, "")

    monkeypatch.setattr(container_check, "_run", run)
    with pytest.raises(container_check.ContainerCheckError, match="did not reach the verifier"):
        container_check.verify_container(Path("."), revision)
