"""The Compose worker can only consume jobs after its own web is ready."""

import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from core import staging_worker_gate as gate
from deploy.development_target import DEVELOPMENT_HOSTNAME

SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
ENV = {
    "COOLIFY_RESOURCE_UUID": "test123",
    "COOLIFY_CONTAINER_NAME": "worker-test123-20261215T193100",
    "SOURCE_SHA": SHA,
    "IMAGE_DIGEST": DIGEST,
}
WEB = "web.test123"
WEB_IP = "10.0.6.3"


@patch.dict(os.environ, ENV)
class StagingWorkerTests(SimpleTestCase):
    def test_independent_web_and_worker_timestamps_resolve_on_private_network(self):
        with (
            patch.dict(os.environ, COOLIFY_CONTAINER_NAME="worker-test123-20261215T201941"),
            patch.object(
                gate.socket,
                "gethostbyname_ex",
                return_value=("web-test123-20261215T201940", [], [WEB_IP]),
            ) as resolve,
            patch.object(gate.http.client, "HTTPConnection") as connect,
        ):
            response = connect.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps(
                {"status": "ready", "source_sha": SHA, "image_digest": DIGEST}
            ).encode()
            self.assertTrue(gate.ready(gate.web_container(), SHA, DIGEST))
            resolve.assert_called_once_with("web.test123")
            connect.assert_called_once_with(WEB_IP, 8000, timeout=5)

    def test_unavailable_or_ambiguous_dns_is_retried_without_connecting(self):
        with (
            patch.object(
                gate.socket,
                "gethostbyname_ex",
                side_effect=[OSError(), (WEB, [], []), (WEB, [], [WEB_IP, "10.0.6.5"])],
            ),
            patch.object(gate.http.client, "HTTPConnection") as connect,
        ):
            for _ in range(3):
                self.assertFalse(gate.ready(WEB, SHA, DIGEST))
            connect.assert_not_called()

    def test_matching_container_and_release_only(self):
        self.assertEqual(gate.web_container(), WEB)
        ready = {"status": "ready", "source_sha": SHA, "image_digest": DIGEST}
        with (
            patch.object(gate.socket, "gethostbyname_ex", return_value=(WEB, [], [WEB_IP])),
            patch.object(gate.http.client, "HTTPConnection") as connect,
        ):
            client = connect.return_value
            response = client.getresponse.return_value
            for status, body, expected in (
                (503, ready, False),
                (302, ready, False),
                (200, {}, False),
                (200, {**ready, "source_sha": "c" * 40}, False),
                (200, {**ready, "image_digest": "sha256:" + "c" * 64}, False),
                (200, {**ready, "status": "not_ready"}, False),
                (200, ready, True),
            ):
                response.status = status
                response.read.return_value = json.dumps(body).encode()
                self.assertEqual(gate.ready(WEB, SHA, DIGEST), expected)
            response.read.return_value = b"bad"
            self.assertFalse(gate.ready(WEB, SHA, DIGEST))
            client.getresponse.side_effect = ConnectionRefusedError()
            self.assertFalse(gate.ready(WEB, SHA, DIGEST))
            connect.assert_called_with(WEB_IP, 8000, timeout=5)
            client.request.assert_called_with(
                "GET", "/health/ready", headers={"Host": DEVELOPMENT_HOSTNAME}
            )
            self.assertEqual(client.close.call_count, 9)

    def test_worker_starts_once_only_after_ready(self):
        with (
            patch.object(gate, "ready", side_effect=[False, True]) as ready,
            patch.object(gate.time, "sleep") as sleep,
            patch.object(gate.os, "execv", side_effect=SystemExit(0)) as run,
            self.assertRaises(SystemExit) as exit_info,
        ):
            gate.main()
        self.assertEqual(exit_info.exception.code, 0)
        ready.assert_called_with(WEB, SHA, DIGEST)
        sleep.assert_called_once_with(5)
        run.assert_called_once_with("./entrypoint.sh", ["./entrypoint.sh", "worker"])

    def test_timeout_never_releases_worker(self):
        with (
            patch.object(gate, "ready", return_value=False),
            patch.object(gate.time, "monotonic", side_effect=[0, 10, 601]),
            patch.object(gate.time, "sleep"),
            patch.object(gate.os, "execv") as run,
            self.assertRaisesRegex(SystemExit, "did not become ready"),
        ):
            gate.main()
        run.assert_not_called()

    def test_invalid_identity_fails_before_network_or_jobs(self):
        for key, value in (
            ("COOLIFY_CONTAINER_NAME", "worker"),
            ("COOLIFY_CONTAINER_NAME", "worker-other-20261215T193100"),
            ("COOLIFY_RESOURCE_UUID", ""),
            ("SOURCE_SHA", "short"),
            ("IMAGE_DIGEST", ""),
        ):
            with (
                self.subTest(key=key),
                patch.dict(os.environ, {key: value}),
                patch.object(gate, "ready") as ready,
                self.assertRaises(SystemExit),
            ):
                gate.main()
            ready.assert_not_called()

    def test_entrypoint_runs_gate_without_django(self):
        root = Path(__file__).resolve().parents[2]
        result = subprocess.run(
            ["./entrypoint.sh", "staging-worker"],
            cwd=root,
            env={**os.environ, "COOLIFY_CONTAINER_NAME": "worker"},
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"Cannot identify the matching staging web container", result.stderr)
