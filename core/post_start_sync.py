"""Relay syncs that run after this web container serves, not before.

``entrypoint.sh web-migrate`` used to run ``sync_relay_schedules`` and
``import_mail_templates`` between the migrations and ``exec gunicorn``. Both
are maintained out of band and a failure never stopped startup, yet each one
boots Django and calls Relay before the port is bound. Staging is a Coolify
Compose resource, so the old web is already stopped while this runs:
dev.datatalks.club answered 502 for the whole time (about 12 s of a 75 s
gap on 21 Dec 2026, run 50699610859).

The entrypoint now starts this module in the background and execs Gunicorn.
It waits until a worker answers HTTP on the serving port, then runs the same
commands in the same order. The process becomes a child of the Gunicorn
master, which reaps it and halts the server on exit codes 3 and 4, so this
module always exits 0.
"""

from __future__ import annotations

import http.client
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence

SERVING_PORT = 8000
WAIT_SECONDS = 600.0


def serving(port: int = SERVING_PORT) -> bool:
    """True once any Gunicorn worker answers an HTTP request on ``port``."""

    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        connection.request("GET", "/health/live")
        connection.getresponse().read(4096)
        return True
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def sync_commands(environ: dict[str, str] | os._Environ[str] = os.environ) -> list[list[str]]:
    commands = []
    if environ.get("RELAY_SYNC_SCHEDULES", "true") != "false":
        commands.append(["python", "manage.py", "sync_relay_schedules"])
    commands.append(["python", "manage.py", "import_mail_templates"])
    commands.append(["python", "manage.py", "backfill_cb_certificates"])
    return commands


def run(
    *,
    is_serving: Callable[[], bool] = serving,
    call: Callable[[Sequence[str]], int] = subprocess.call,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    environ: dict[str, str] | os._Environ[str] = os.environ,
    wait_seconds: float = WAIT_SECONDS,
) -> None:
    deadline = monotonic() + wait_seconds
    while not is_serving():
        if monotonic() >= deadline:
            print(
                "post-start sync: web did not answer within "
                f"{int(wait_seconds)}s; running the Relay syncs anyway.",
                file=sys.stderr,
                flush=True,
            )
            break
        sleep(1.0)
    for command in sync_commands(environ):
        if call(command) != 0:
            print(
                f"post-start sync: {' '.join(command[1:])} failed; web keeps serving; "
                f"retry manage.py {command[-1]} after Relay recovers.",
                file=sys.stderr,
                flush=True,
            )


def main() -> None:
    try:
        run()
    except BaseException as error:  # noqa: BLE001 - never hand Gunicorn a halting exit code.
        print(
            f"post-start sync: stopped ({type(error).__name__}); web keeps serving.",
            file=sys.stderr,
            flush=True,
        )
    os._exit(0)


if __name__ == "__main__":
    main()
