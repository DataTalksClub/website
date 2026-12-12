from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypedDict, cast

import pytest

from ci import screenshot_runtime


class ScreenshotInputs(TypedDict):
    repository: Path
    controller_repository: Path
    plan: Path
    output: Path
    server_log: Path


class FakeRuntime:
    is_owner = True
    _owner_token = "fake-owner-token"

    def __init__(self) -> None:
        self.cleanup_calls = 0

    def cleanup(self) -> None:
        self.cleanup_calls += 1


class FakeProcess:
    _next_pid = 1000

    def __init__(self, returncode: int = 0) -> None:
        self.pid = self._next_pid
        type(self)._next_pid += 1
        self.returncode = returncode
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode if self.wait_calls else None

    def wait(self, timeout: float | None = None) -> int:
        del timeout
        self.wait_calls += 1
        return self.returncode


def _inputs(tmp_path: Path) -> ScreenshotInputs:
    repository = tmp_path / "release"
    controller = tmp_path / "controller"
    repository.mkdir()
    controller.mkdir()
    plan = controller / "plan.json"
    plan.write_text("{}\n", encoding="utf-8")
    return {
        "repository": repository,
        "controller_repository": controller,
        "plan": plan,
        "output": controller / "output",
        "server_log": controller / "output" / "server.log",
    }


def _record(calls: list[str], name: str, value: Any) -> Callable[..., Any]:
    def callback(*_args: object, **_kwargs: object) -> Any:
        calls.append(name)
        return value

    return callback


def test_signal_cleanup_kills_child_groups_without_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = cast(Any, SimpleNamespace(pid=1234))
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        screenshot_runtime.os,
        "killpg",
        lambda pid, signum: signals.append((pid, signum)),
    )

    screenshot_runtime._kill_process_groups(process)

    assert signals == [
        (1234, screenshot_runtime.signal.SIGTERM),
        (1234, screenshot_runtime.signal.SIGKILL),
    ]


def test_screenshot_server_serves_staticfiles_with_debug_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def spawn(command: list[str], **_kwargs: object) -> FakeProcess:
        assert command[-4:] == ["runserver", "127.0.0.1:8000", "--noreload", "--insecure"]
        return FakeProcess()

    monkeypatch.setattr(screenshot_runtime.subprocess, "Popen", spawn)
    screenshot_runtime._run_server(
        tmp_path,
        host="127.0.0.1",
        port=8000,
        log_path=tmp_path / "server.log",
        environment={"DJANGO_SETTINGS_MODULE": "website.settings.test"},
    )


def test_screenshot_database_setup_loads_reference_data_after_migrating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def spawn(command: list[str], **_kwargs: object) -> FakeProcess:
        assert command[-3:-1] == ["shell", "-c"]
        setup = command[-1]
        assert "from test_support.reference_data import load_reviewed_reference_data" in setup
        assert setup.index("call_command('migrate'") < setup.index("load_reviewed_reference_data()")
        return FakeProcess()

    monkeypatch.setattr(screenshot_runtime.subprocess, "Popen", spawn)
    screenshot_runtime._run_database_setup(
        tmp_path, environment={"DJANGO_SETTINGS_MODULE": "website.settings.test"}
    )


def test_run_capture_keeps_one_owner_across_database_setup_server_and_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    runtime = FakeRuntime()
    database_setup = FakeProcess()
    server = FakeProcess()
    capture = FakeProcess()
    calls: list[str] = []

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.setattr(
        screenshot_runtime.TestRuntime,
        "acquire",
        lambda _repository: runtime,
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_database_setup",
        _record(calls, "database_setup", database_setup),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_server",
        _record(calls, "server", server),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_wait_for_server",
        _record(calls, "health", None),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_capture",
        _record(calls, "capture", capture),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_terminate_processes",
        _record(calls, "stop", None),
    )

    result = screenshot_runtime.run_capture(**inputs)

    assert result == 0
    assert calls == ["database_setup", "server", "health", "capture", "stop"]
    assert runtime.cleanup_calls == 1


def test_run_capture_pins_test_settings_for_every_child_when_unset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    inputs = _inputs(tmp_path)
    runtime = FakeRuntime()
    database_setup = FakeProcess()
    server = FakeProcess()
    capture = FakeProcess()
    environments: list[dict[str, str]] = []

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.setattr(
        screenshot_runtime.TestRuntime,
        "acquire",
        lambda _repository: runtime,
    )

    def run_database_setup(_repository: Path, *, environment: dict[str, str]) -> FakeProcess:
        environments.append(dict(environment))
        return database_setup

    def run_server(
        _repository: Path,
        *,
        host: str,
        port: int,
        log_path: Path,
        environment: dict[str, str],
    ) -> FakeProcess:
        del host, port, log_path
        environments.append(dict(environment))
        return server

    def run_capture(
        _repository: Path,
        *,
        plan: Path,
        output: Path,
        base_url: str,
        environment: dict[str, str],
    ) -> FakeProcess:
        del plan, output, base_url
        environments.append(dict(environment))
        return capture

    monkeypatch.setattr(screenshot_runtime, "_run_database_setup", run_database_setup)
    monkeypatch.setattr(screenshot_runtime, "_run_server", run_server)
    monkeypatch.setattr(screenshot_runtime, "_run_capture", run_capture)
    monkeypatch.setattr(screenshot_runtime, "_wait_for_server", lambda **_kwargs: None)
    monkeypatch.setattr(screenshot_runtime, "_terminate_processes", lambda *_processes: None)

    assert screenshot_runtime.run_capture(**inputs) == 0

    assert len(environments) == 3
    assert all(
        environment["DJANGO_SETTINGS_MODULE"]
        == screenshot_runtime.AUTHORIZED_DJANGO_SETTINGS_MODULE
        for environment in environments
    )
    assert "DJANGO_SETTINGS_MODULE=website.settings.test" in capsys.readouterr().out


def test_run_capture_inherits_acquired_runtime_identity_for_every_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    runtime = FakeRuntime()
    database_setup = FakeProcess()
    server = FakeProcess()
    capture = FakeProcess()
    environments: dict[str, dict[str, str]] = {}
    run_id = "shared-runtime-run"

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.delenv(screenshot_runtime.test_runtime.OWNER_TOKEN_ENV, raising=False)
    monkeypatch.delenv(screenshot_runtime.test_runtime.RUN_ID_ENV, raising=False)

    def acquire(_repository: Path) -> FakeRuntime:
        monkeypatch.setenv(
            screenshot_runtime.test_runtime.OWNER_TOKEN_ENV,
            runtime._owner_token,
        )
        monkeypatch.setenv(screenshot_runtime.test_runtime.RUN_ID_ENV, run_id)
        return runtime

    monkeypatch.setattr(screenshot_runtime.TestRuntime, "acquire", acquire)

    def run_database_setup(
        _repository: Path,
        *,
        environment: dict[str, str],
    ) -> FakeProcess:
        environments["database_setup"] = dict(environment)
        return database_setup

    def run_server(
        _repository: Path,
        *,
        host: str,
        port: int,
        log_path: Path,
        environment: dict[str, str],
    ) -> FakeProcess:
        del host, port, log_path
        environments["server"] = dict(environment)
        return server

    def run_capture(
        _repository: Path,
        *,
        plan: Path,
        output: Path,
        base_url: str,
        environment: dict[str, str],
    ) -> FakeProcess:
        del plan, output, base_url
        environments["capture"] = dict(environment)
        return capture

    monkeypatch.setattr(screenshot_runtime, "_run_database_setup", run_database_setup)
    monkeypatch.setattr(screenshot_runtime, "_run_server", run_server)
    monkeypatch.setattr(screenshot_runtime, "_run_capture", run_capture)
    monkeypatch.setattr(screenshot_runtime, "_wait_for_server", lambda **_kwargs: None)
    monkeypatch.setattr(screenshot_runtime, "_terminate_processes", lambda *_processes: None)

    assert screenshot_runtime.run_capture(**inputs) == 0

    assert set(environments) == {"database_setup", "server", "capture"}
    for environment in environments.values():
        assert environment["DTC_TEST_OWNER_TOKEN"] == runtime._owner_token
        assert environment["DTC_TEST_RUN_ID"] == run_id
        assert (
            environment["DJANGO_SETTINGS_MODULE"]
            == screenshot_runtime.AUTHORIZED_DJANGO_SETTINGS_MODULE
        )


def test_run_capture_rejects_wrong_settings_before_any_child_or_capture(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    child_calls: list[str] = []

    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "website.settings.local")
    monkeypatch.setattr(
        screenshot_runtime.TestRuntime,
        "acquire",
        lambda _repository: pytest.fail("runtime must not be acquired"),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_database_setup",
        lambda *_args, **_kwargs: child_calls.append("database_setup"),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_server",
        lambda *_args, **_kwargs: child_calls.append("server"),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_capture",
        lambda *_args, **_kwargs: child_calls.append("capture"),
    )

    with pytest.raises(
        screenshot_runtime.ScreenshotRuntimeError,
        match=r"DJANGO_SETTINGS_MODULE=website\.settings\.test",
    ):
        screenshot_runtime.run_capture(**inputs)

    assert child_calls == []
    assert not inputs["output"].exists()


def test_run_capture_returns_database_setup_failure_and_never_starts_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    runtime = FakeRuntime()
    database_setup = FakeProcess(returncode=17)
    calls: list[str] = []

    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.setattr(
        screenshot_runtime.TestRuntime,
        "acquire",
        lambda _repository: runtime,
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_database_setup",
        _record(calls, "database_setup", database_setup),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_run_server",
        _record(calls, "server", FakeProcess()),
    )
    monkeypatch.setattr(
        screenshot_runtime,
        "_terminate_processes",
        _record(calls, "stop", None),
    )

    result = screenshot_runtime.run_capture(**inputs)

    assert result == 17
    assert calls == ["database_setup", "stop"]
    assert runtime.cleanup_calls == 1


def test_run_capture_rejects_inherited_child_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inputs = _inputs(tmp_path)
    runtime = SimpleNamespace(is_owner=False, cleanup=lambda: pytest.fail("child cleaned owner"))
    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    monkeypatch.setattr(
        screenshot_runtime.TestRuntime,
        "acquire",
        lambda _repository: runtime,
    )

    with pytest.raises(
        screenshot_runtime.ScreenshotRuntimeError,
        match="must own its test runtime",
    ):
        screenshot_runtime.run_capture(**inputs)


@pytest.mark.parametrize(
    ("url", "host", "port"),
    [
        ("https://127.0.0.1:8000", "127.0.0.1", 8000),
        ("http://example.invalid:8000", "127.0.0.1", 8000),
        ("http://127.0.0.1:8001", "127.0.0.1", 8000),
        ("http://user:pass@127.0.0.1:8000", "127.0.0.1", 8000),
        ("http://127.0.0.1:8000", "0.0.0.0", 8000),
    ],
)
def test_local_endpoint_guard_rejects_non_loopback_capture_targets(
    url: str,
    host: str,
    port: int,
) -> None:
    with pytest.raises(
        screenshot_runtime.ScreenshotRuntimeError,
        match="loopback",
    ):
        screenshot_runtime._validate_local_endpoint(
            base_url=url,
            host=host,
            port=port,
        )
