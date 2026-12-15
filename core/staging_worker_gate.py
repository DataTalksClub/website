"""One startup check for the staging worker, before Django or jobs can run."""

from __future__ import annotations

import http.client
import json
import os
import re
import time

from deploy.development_target import DEVELOPMENT_HOSTNAME


def web_container() -> str:
    # Docker's shared coolify network has several unrelated services called
    # "web". Coolify gives this Compose pair a common resource and rollout ID.
    resource = os.environ["COOLIFY_RESOURCE_UUID"]
    worker = os.environ["COOLIFY_CONTAINER_NAME"]
    if not re.fullmatch(r"[a-z0-9]+", resource) or not re.fullmatch(
        rf"worker-{resource}-[0-9]{{8}}T[0-9]{{6}}", worker
    ):
        raise SystemExit("Cannot identify the matching staging web container")
    return "web-" + worker.removeprefix("worker-")


def ready(host: str, sha: str, digest: str) -> bool:
    connection = http.client.HTTPConnection(host, 8000, timeout=5)
    try:
        connection.request("GET", "/health/ready", headers={"Host": DEVELOPMENT_HOSTNAME})
        response = connection.getresponse()
        if response.status != 200:
            return False
        data = json.loads(response.read(65536))
        return (
            isinstance(data, dict)
            and data.get("status") == "ready"
            and data.get("source_sha") == sha
            and data.get("image_digest") == digest
        )
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def main() -> None:
    host = web_container()
    sha = os.environ["SOURCE_SHA"]
    digest = os.environ["IMAGE_DIGEST"]
    if not re.fullmatch("[0-9a-f]{40}", sha) or not re.fullmatch("sha256:[0-9a-f]{64}", digest):
        raise SystemExit("Missing or invalid staging release identity")
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        if ready(host, sha, digest):
            os.execv("./entrypoint.sh", ["./entrypoint.sh", "worker"])
        time.sleep(5)
    raise SystemExit("Staging web did not become ready for this worker release")


if __name__ == "__main__":
    main()
