"""The CI-triggered content sync accepts only the content-sync workflow's OIDC token."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import jwt
import yaml
from community_base.content_sync.models import ContentSource, SyncLog, SyncStatus
from community_base.content_sync.orchestration import (
    sync_content_source as real_sync_content_source,
)
from community_base.jobs.models import JobIntent
from community_base.jobs.operations import run_due
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from content.models import SyncedDocument
from content_sync import ci_trigger

ROOT = Path(__file__).resolve().parents[2]
PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
CONFIG: dict[str, Any] = settings.CONTENT_SYNC_CI


def claims(**overrides):
    now = datetime.now(UTC)
    base = {
        "iss": ci_trigger.GITHUB_OIDC_ISSUER,
        "aud": CONFIG["audience"],
        "sub": "repo:DataTalksClub/website:ref:refs/heads/main",
        "iat": now,
        "nbf": now,
        "exp": now + timedelta(minutes=5),
        "repository": CONFIG["repository"],
        "repository_id": str(CONFIG["repository_id"]),
        "ref": "refs/heads/main",
        "workflow_ref": (
            "DataTalksClub/website/.github/workflows/content-sync.yml@refs/heads/main"
        ),
        "event_name": "schedule",
        "run_id": "123",
    }
    base.update(overrides)
    return {key: value for key, value in base.items() if value is not None}


def token(key=PRIVATE_KEY, **overrides):
    return jwt.encode(claims(**overrides), key, algorithm="RS256", headers={"kid": "k1"})


class CITriggerTests(TestCase):
    def setUp(self):
        self.source, _ = ContentSource.objects.update_or_create(
            slug="dtc-content",
            defaults={
                "repo_name": "DataTalksClub/content",
                "webhook_secret": "synthetic",
                "is_enabled": True,
                "last_synced_commit": "a" * 40,
                "last_sync_status": SyncStatus.SUCCESS,
            },
        )
        patcher = patch.object(ci_trigger, "signing_key", return_value=PRIVATE_KEY.public_key())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = reverse("content-sync-ci")

    def get(self, bearer, source="dtc-content"):
        return self.client.get(self.url, {"source": source}, HTTP_AUTHORIZATION=f"Bearer {bearer}")

    def post(self, bearer, body):
        return self.client.post(
            self.url,
            data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {bearer}",
        )

    def test_get_reports_sync_state(self):
        response = self.get(token())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["last_synced_commit"], "a" * 40)
        self.assertTrue(response.json()["enabled"])

    def test_refuses_tokens_not_from_the_content_sync_workflow(self):
        cases = {
            "missing_token": None,
            "invalid_token": token(key=OTHER_KEY),
            "unexpected_repository": token(repository="attacker/website"),
            "unexpected_repository_id": token(repository_id="1"),
            "unexpected_ref": token(ref="refs/heads/feature"),
            "unexpected_workflow_ref": token(
                workflow_ref="DataTalksClub/website/.github/workflows/ci.yml@refs/heads/main"
            ),
            "unexpected_event_name": token(event_name="pull_request"),
        }
        for code, bearer in cases.items():
            with self.subTest(code=code):
                if bearer is None:
                    response = self.client.get(self.url, {"source": "dtc-content"})
                else:
                    response = self.get(bearer)
                self.assertEqual(response.status_code, 401)
                self.assertEqual(response.json(), {"error": code})

    def test_refuses_wrong_audience_and_expired_tokens(self):
        expired = datetime.now(UTC) - timedelta(minutes=10)
        for bearer in (
            token(aud="https://example.com/"),
            token(exp=expired, iat=expired - timedelta(minutes=5), nbf=None),
        ):
            with self.subTest(bearer=bearer[-12:]):
                self.assertEqual(self.get(bearer).status_code, 401)

    def test_refuses_undeclared_source(self):
        # A declared content source the CI allowlist leaves out (intake
        # fbbab7f6: dtc-podwiki was published by hand for that reason).
        self.assertNotIn("dtc-main-site", CONFIG["sources"])
        response = self.get(token(), source="dtc-main-site")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {"error": "source_not_allowed"})

    def test_get_reports_dtc_docs_sync_state(self):
        ContentSource.objects.update_or_create(
            slug="dtc-docs",
            defaults={
                "repo_name": "DataTalksClub/docs",
                "webhook_secret": "synthetic",
                "is_enabled": True,
                "last_synced_commit": "b" * 40,
                "last_sync_status": SyncStatus.SUCCESS,
            },
        )
        response = self.get(token(), source="dtc-docs")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "dtc-docs")
        self.assertEqual(response.json()["last_synced_commit"], "b" * 40)

    def test_get_reports_dtc_podwiki_sync_state(self):
        ContentSource.objects.update_or_create(
            slug="dtc-podwiki",
            defaults={
                "repo_name": "DataTalksClub/podwiki",
                "webhook_secret": "synthetic",
                "is_enabled": True,
                "last_synced_commit": "c" * 40,
                "last_sync_status": SyncStatus.SUCCESS,
            },
        )
        response = self.get(token(), source="dtc-podwiki")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["source"], "dtc-podwiki")
        self.assertEqual(response.json()["last_synced_commit"], "c" * 40)

    def test_post_starts_the_sync_and_answers_at_once(self):
        with patch.object(ci_trigger, "start_sync") as start:
            response = self.post(
                token(event_name="workflow_dispatch"), {"source": "dtc-content", "force": True}
            )

        self.assertEqual(response.status_code, 202)
        start.assert_called_once_with(self.source.pk, True, None)
        self.assertIn("requested_at", response.json())

    def test_post_passes_the_workflow_resolved_commit_to_the_sync(self):
        with patch.object(ci_trigger, "start_sync") as start:
            response = self.post(
                token(), {"source": "dtc-content", "force": False, "commit": "c" * 40}
            )

        self.assertEqual(response.status_code, 202)
        start.assert_called_once_with(self.source.pk, False, "c" * 40)

    def test_post_rejects_a_malformed_commit(self):
        for commit in ("HEAD", "C" * 40, "c" * 39, 123):
            with self.subTest(commit=commit), patch.object(ci_trigger, "start_sync") as start:
                response = self.post(token(), {"source": "dtc-content", "commit": commit})
                self.assertEqual(response.status_code, 400)
                start.assert_not_called()

    def test_get_reports_the_latest_sync_log(self):
        SyncLog.objects.create(
            source=self.source, status=SyncStatus.FAILED, errors=["academy: bad field"]
        )

        latest = self.get(token()).json()["latest_sync"]

        self.assertEqual(latest["status"], "failed")
        self.assertEqual(latest["errors"], ["academy: bad field"])

    def test_run_sync_calls_the_engine_with_the_requested_force(self):
        with (
            patch.object(ci_trigger, "sync_content_source") as sync,
            patch.object(ci_trigger.connections, "close_all") as close_all,
        ):
            ci_trigger.run_sync(self.source.pk, False)

        sync.assert_called_once_with(self.source, force=False)
        close_all.assert_called_once_with()

    def test_run_sync_pins_the_posted_commit_only_while_the_engine_runs(self):
        seen = []

        def engine(source, *, force):
            seen.append(ci_trigger._pinned.commits.get(source.repo_name))

        with (
            patch.object(ci_trigger, "sync_content_source", side_effect=engine),
            patch.object(ci_trigger.connections, "close_all"),
        ):
            ci_trigger.run_sync(self.source.pk, False, "d" * 40)

        self.assertEqual(seen, ["d" * 40])
        self.assertNotIn("DataTalksClub/content", getattr(ci_trigger._pinned, "commits", {}))

    def test_a_failed_sync_logs_an_error_and_queues_an_ops_alert(self):
        """2026-12-09: GitHub 403s failed every sync for an hour with no alert."""

        failed = SyncLog.objects.create(
            source=self.source,
            status=SyncStatus.FAILED,
            errors=[{"error": "GitHub request failed with status 403 (rate limited)"}],
        )
        with (
            patch.object(ci_trigger, "sync_content_source", return_value=failed),
            patch.object(ci_trigger.connections, "close_all"),
            patch("core.operator_alerts.notify_operator_alert") as alert,
            self.assertLogs(ci_trigger.logger, level="ERROR") as logs,
        ):
            ci_trigger.run_sync(self.source.pk, False)

        alert.assert_called_once_with("content_sync_failed", {"sync_log_id": failed.pk})
        self.assertIn("rate limited", logs.output[0])

    def test_a_successful_sync_queues_no_alert(self):
        done = SyncLog.objects.create(source=self.source, status=SyncStatus.SKIPPED)
        with (
            patch.object(ci_trigger, "sync_content_source", return_value=done),
            patch.object(ci_trigger.connections, "close_all"),
            patch("core.operator_alerts.notify_operator_alert") as alert,
        ):
            ci_trigger.run_sync(self.source.pk, False)

        alert.assert_not_called()

    def _running_log(self, *, age_seconds, lock_age_seconds):
        from django.utils import timezone

        now = timezone.now()
        log = SyncLog.objects.create(source=self.source, status=SyncStatus.RUNNING)
        SyncLog.objects.filter(pk=log.pk).update(started_at=now - timedelta(seconds=age_seconds))
        ContentSource.objects.filter(pk=self.source.pk).update(
            sync_locked_at=None
            if lock_age_seconds is None
            else now - timedelta(seconds=lock_age_seconds)
        )
        return log

    def test_get_reaps_a_sync_whose_process_was_killed(self):
        """2026-12-07: a prod promote killed a sync; its log stayed running forever."""

        log = self._running_log(age_seconds=300, lock_age_seconds=200)

        latest = self.get(token()).json()["latest_sync"]

        self.assertEqual(latest["status"], "failed")
        self.assertTrue(latest["errors"][-1]["error"].startswith("interrupted:"))
        log.refresh_from_db()
        self.assertIsNotNone(log.finished_at)
        self.source.refresh_from_db()
        self.assertIsNone(self.source.sync_locked_at)
        self.assertEqual(self.source.last_sync_status, SyncStatus.FAILED)
        # The last fully synchronised commit is not forgotten.
        self.assertEqual(self.source.last_synced_commit, "a" * 40)

    def test_reap_leaves_a_heartbeating_or_fresh_sync_alone(self):
        cases: dict[str, dict[str, Any]] = {
            "fresh heartbeat": dict(age_seconds=300, lock_age_seconds=10),
            "just started": dict(age_seconds=10, lock_age_seconds=None),
        }
        for name, ages in cases.items():
            with self.subTest(name):
                SyncLog.objects.all().delete()
                log = self._running_log(**ages)

                self.assertEqual(ci_trigger.reap_interrupted_sync(self.source.pk), 0)
                log.refresh_from_db()
                self.assertEqual(log.status, SyncStatus.RUNNING)

    def test_run_sync_reaps_an_orphan_before_running(self):
        orphan = self._running_log(age_seconds=300, lock_age_seconds=None)

        with (
            patch.object(ci_trigger, "sync_content_source") as sync,
            patch.object(ci_trigger.connections, "close_all"),
        ):
            ci_trigger.run_sync(self.source.pk, False)

        sync.assert_called_once()
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, SyncStatus.FAILED)

    def test_heartbeat_refreshes_only_a_held_lock(self):
        from django.utils import timezone

        class OneBeat(threading.Event):
            """A stop event that lets exactly one heartbeat through."""

            def __init__(self):
                super().__init__()
                self.calls = 0

            def wait(self, timeout=None):
                self.calls += 1
                return self.calls > 1

        old = timezone.now() - timedelta(minutes=5)
        ContentSource.objects.filter(pk=self.source.pk).update(sync_locked_at=old)
        with patch.object(ci_trigger.connection, "close") as close:
            ci_trigger._heartbeat(self.source.pk, OneBeat())
        close.assert_called_once_with()
        self.source.refresh_from_db()
        self.assertGreater(self.source.sync_locked_at, old)

        # A released lock is never re-taken by a late heartbeat.
        ContentSource.objects.filter(pk=self.source.pk).update(sync_locked_at=None)
        with patch.object(ci_trigger.connection, "close"):
            ci_trigger._heartbeat(self.source.pk, OneBeat())
        self.source.refresh_from_db()
        self.assertIsNone(self.source.sync_locked_at)

    def test_heartbeat_keeps_the_worker_liveness_file_fresh_within_its_budget(self):
        """A long sync inline in jobs_worker must not page as a stalled worker.

        Intake 87c0ab49: a 98 s dtc-content sync left the loop's per-tick
        heartbeat 98 s old and the production monitor (90 s) failed. A sync
        hung past the budget must still let the file go stale.
        """

        def beats(count):
            class Beats(threading.Event):
                def __init__(self):
                    super().__init__()
                    self.calls = 0

                def wait(self, timeout=None):
                    self.calls += 1
                    return self.calls > count

            return Beats()

        with patch.object(ci_trigger.connection, "close"):
            with patch.object(ci_trigger, "touch_worker_heartbeat") as touch:
                ci_trigger._heartbeat(self.source.pk, beats(3))
            self.assertEqual(touch.call_count, 3)

            with (
                patch.object(ci_trigger, "WORKER_LIVENESS_BUDGET_SECONDS", 0),
                patch.object(ci_trigger, "touch_worker_heartbeat") as touch,
            ):
                ci_trigger._heartbeat(self.source.pk, beats(3))
            touch.assert_not_called()

    def test_worker_heartbeat_touch_failure_does_not_stop_the_lock_heartbeat(self):
        from django.utils import timezone

        class OneBeat(threading.Event):
            def __init__(self):
                super().__init__()
                self.calls = 0

            def wait(self, timeout=None):
                self.calls += 1
                return self.calls > 1

        old = timezone.now() - timedelta(minutes=5)
        ContentSource.objects.filter(pk=self.source.pk).update(sync_locked_at=old)
        with (
            patch.object(ci_trigger.connection, "close"),
            patch.object(ci_trigger, "touch_worker_heartbeat", side_effect=PermissionError),
        ):
            ci_trigger._heartbeat(self.source.pk, OneBeat())
        self.source.refresh_from_db()
        self.assertGreater(self.source.sync_locked_at, old)

    def test_post_rejects_malformed_force(self):
        response = self.post(token(), {"source": "dtc-content", "force": "yes"})

        self.assertEqual(response.status_code, 400)

    def test_start_sync_queues_a_worker_job_instead_of_a_web_thread(self):
        with patch.object(threading.Thread, "start", side_effect=AssertionError("web thread")):
            self.assertTrue(ci_trigger.start_sync(self.source.pk, True))
            self.assertTrue(ci_trigger.start_sync(self.source.pk, True, "c" * 40))

        intents = list(
            JobIntent.objects.filter(handler=ci_trigger.CONTENT_SYNC_HANDLER).order_by("created_at")
        )
        self.assertEqual(len(intents), 2)  # every request gets its own run
        first, second = intents
        # In the future, so the web process does not submit it to Relay.
        self.assertGreater(first.available_at, timezone.now())
        self.assertEqual(
            first.payload, {"source_id": str(self.source.pk), "force": True, "commit": ""}
        )
        self.assertEqual(second.payload["commit"], "c" * 40)

        JobIntent.objects.filter(pk__in=[first.pk, second.pk]).update(available_at=timezone.now())
        with patch.object(ci_trigger, "run_sync") as run:
            run_due(limit=10)
        self.assertEqual(
            [c.args for c in run.call_args_list],
            [(str(self.source.pk), True, None), (str(self.source.pk), True, "c" * 40)],
        )
        self.assertEqual(
            set(
                JobIntent.objects.filter(pk__in=[first.pk, second.pk]).values_list(
                    "status", flat=True
                )
            ),
            {JobIntent.Status.SUCCEEDED},
        )

    def test_post_queues_the_job_and_polling_is_unchanged(self):
        response = self.post(token(), {"source": "dtc-content", "force": False, "commit": "d" * 40})
        self.assertEqual(response.status_code, 202)
        requested_at = response.json()["requested_at"]
        self.assertTrue(JobIntent.objects.filter(handler=ci_trigger.CONTENT_SYNC_HANDLER).exists())
        # The worker's run writes a log after requested_at; GET reports it.
        SyncLog.objects.create(source=self.source, status=SyncStatus.RUNNING)
        latest = self.get(token()).json()["latest_sync"]
        self.assertEqual(latest["status"], SyncStatus.RUNNING)
        self.assertGreaterEqual(latest["started_at"], requested_at)

    def test_non_daemon_sync_keeps_immutable_checkout_alive_during_interpreter_shutdown(self):
        """A graceful worker exit must not run TemporaryDirectory atexit cleanup mid-sync."""

        script = (
            "import sys, tempfile, threading\n"
            "from pathlib import Path\n"
            "from community_base.content_sync.checkout import ImmutableCheckout\n"
            "with tempfile.TemporaryDirectory() as src:\n"
            "    root = Path(src)\n"
            "    (root / 'podcasts' / 's14').mkdir(parents=True)\n"
            "    (root / 'podcasts' / 's14' / 'e08-transcript.yaml').write_text('ok')\n"
            "    (root / 'slack.yaml').write_text('ok')\n"
            "    for idx in range(150):\n"
            "        (root / f'extra-{idx}.yaml').write_text('x' * 64)\n"
            "    entered = threading.Event()\n"
            "    snapshot_holder = []\n"
            "    def worker():\n"
            "        with ImmutableCheckout(root, commit_sha='a' * 40, max_files=300) as co:\n"
            "            snapshot_holder.append(co.root)\n"
            "            entered.set()\n"
            "            for _ in range(500):\n"
            "                assert co.read_bytes('podcasts/s14/e08-transcript.yaml') == b'ok'\n"
            "                assert co.read_bytes('slack.yaml') == b'ok'\n"
            "        assert not snapshot_holder[0].exists()\n"
            "        print('SYNC_OK', flush=True)\n"
            "    t = threading.Thread(target=worker, daemon=False)\n"
            "    t.start()\n"
            "    entered.wait(timeout=10)\n"
            "    sys.exit(0)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SYNC_OK", result.stdout)


def _sample_content_tree(root: Path) -> None:
    (root / "podcasts" / "s14").mkdir(parents=True, exist_ok=True)
    (root / "podcasts" / "s14" / "e08.yaml").write_bytes(
        b"slug: test-episode\n"
        b"legacy_path: /podcast/test-episode.html\n"
        b"title: A test episode\n"
        b"short: Test episode\n"
        b"description: A safe description.\n"
        b"season: 14\n"
        b"episode: 8\n"
        b"dateadded: '2024-05-01'\n"
        b"guests:\n"
        b"- fixture-guest\n"
        b"ids:\n"
        b"  youtube: abc12345678\n"
        b"links:\n"
        b"  youtube: https://www.youtube.com/watch?v=abc12345678\n"
        b"transcript: e08-transcript.yaml\n"
    )
    (root / "podcasts" / "s14" / "e08-transcript.yaml").write_bytes(
        b"podcast: test-episode\n"
        b"segments:\n"
        b"- who: Alexey\n"
        b"  line: Hello and welcome.\n"
        b"  sec: 0\n"
        b"  time: '00:00:00'\n"
    )
    (root / "slack.yaml").write_bytes(
        b"title: Synthetic Slack\n"
        b"lead: A synthetic lead.\n"
        b"proof: A synthetic proof.\n"
        b"benefits_intro: A synthetic intro.\n"
        b"benefits:\n"
        b"- title: Ask\n"
        b"  body: Ask a question.\n"
        b"  channels:\n"
        b'  - "#synthetic-general"\n'
        b"start_here: Say hi.\n"
        b"steps:\n"
        b"- {title: One, body: First.}\n"
        b"- {title: Two, body: Second.}\n"
        b"- {title: Three, body: Third.}\n"
        b"faq:\n"
        b"- {question: Is it free, answer: Yes.}\n"
        b"close_title: Join\n"
        b"close_text: Request access.\n"
    )


def _run_sync_thread(source_id) -> threading.Thread:
    """Two worker processes running the same source at once."""

    thread = threading.Thread(target=ci_trigger.run_sync, args=(source_id, True, None))
    thread.start()
    return thread


class OverlappingSyncRegressionTests(TransactionTestCase):
    def test_overlapping_syncs_of_same_source_serialize_and_never_fail_missing_files(self):
        source, _ = ContentSource.objects.update_or_create(
            slug="dtc-content",
            defaults={
                "repo_name": "DataTalksClub/content",
                "webhook_secret": "synthetic",
                "is_enabled": True,
                "sync_locked_at": None,
                "sync_requested": False,
            },
        )
        SyncLog.objects.filter(source=source).delete()
        SyncedDocument.objects.filter(source=source).delete()

        with tempfile.TemporaryDirectory(prefix="dtc-content-race-test-") as tmp:
            repo_dir = Path(tmp)
            _sample_content_tree(repo_dir)

            first_entered = threading.Event()
            second_waiting = threading.Event()
            release_first = threading.Event()
            state_lock = threading.Lock()
            active = 0
            max_concurrent = 0
            lock_requests = 0
            logs: list[SyncLog] = []
            real_source_lock = ci_trigger._source_lock

            def observed_source_lock(source_id):
                nonlocal lock_requests
                lock = real_source_lock(source_id)
                with state_lock:
                    lock_requests += 1
                    if lock_requests == 2:
                        second_waiting.set()
                return lock

            def wrapped_sync(target_source, *, force=False):
                nonlocal active, max_concurrent
                with state_lock:
                    active += 1
                    max_concurrent = max(max_concurrent, active)
                    call_number = len(logs) + active
                try:
                    if call_number == 1:
                        first_entered.set()
                        release_first.wait(timeout=5)
                    log = real_sync_content_source(target_source, repo_dir=repo_dir, force=force)
                    with state_lock:
                        logs.append(log)
                    return log
                finally:
                    with state_lock:
                        active -= 1

            with (
                patch.object(ci_trigger, "_source_lock", side_effect=observed_source_lock),
                patch.object(ci_trigger, "sync_content_source", side_effect=wrapped_sync),
            ):
                first = _run_sync_thread(source.pk)
                self.assertTrue(first_entered.wait(timeout=5))
                second = _run_sync_thread(source.pk)
                self.assertTrue(second_waiting.wait(timeout=5))
                release_first.set()
                first.join(timeout=15)
                second.join(timeout=15)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(max_concurrent, 1)
        self.assertEqual(len(logs), 2)
        for log in logs:
            self.assertEqual(log.status, SyncStatus.SUCCESS, log.errors)
            self.assertEqual(log.errors, [])
        self.assertTrue(
            SyncedDocument.objects.filter(
                source=source, content_kind="podcast", stable_key="test-episode"
            ).exists()
        )
        self.assertTrue(
            SyncedDocument.objects.filter(
                source=source, content_kind="slack_page", stable_key="slack"
            ).exists()
        )
        source.refresh_from_db()
        self.assertIsNone(source.sync_locked_at)


class WorkflowContractTests(TestCase):
    def test_workflow_matches_the_endpoint_contract(self):
        path = ROOT / CONFIG["workflow_path"]
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = workflow[True]  # YAML 1.1 reads the `on` key as True.

        self.assertEqual(set(triggers), set(CONFIG["events"]))
        self.assertEqual(workflow["permissions"], {"contents": "read", "id-token": "write"})
        matrix_sources = {
            entry["source"] for entry in workflow["jobs"]["sync"]["strategy"]["matrix"]["include"]
        }
        self.assertEqual(matrix_sources, set(CONFIG["sources"]))
        text = path.read_text(encoding="utf-8")
        self.assertIn(CONFIG["audience"], text)
        self.assertNotIn("secrets.", text)
        # A sync killed by a deploy is re-requested, not waited out (t1044u).
        marker = ci_trigger.INTERRUPTED_ERROR.split(" ", 1)[0]
        self.assertIn(f'startswith("{marker}")', text)
        self.assertIn("request_sync", text)
        # The workflow resolves HEAD with its own token and posts it, so the
        # sync spends nothing from production's anonymous GitHub budget.
        self.assertIn("commit: $commit", text)

    def test_workflow_syncs_the_allowed_sources_in_order_with_the_wiki_last(self):
        # The wiki's graph and search corpus resolve podcast, book and people
        # paths from the rows the other sources wrote, so it syncs after them.
        workflow = yaml.safe_load((ROOT / CONFIG["workflow_path"]).read_text(encoding="utf-8"))
        sync = workflow["jobs"]["sync"]
        matrix = [entry["source"] for entry in sync["strategy"]["matrix"]["include"]]

        self.assertEqual(matrix, list(CONFIG["sources"]))
        self.assertEqual(matrix[-1], "dtc-podwiki")
        self.assertEqual(sync["strategy"]["max-parallel"], 1)


class FakeResponse:
    def __init__(self, status_code=200, chunks=(b"archive",)):
        self.status_code = status_code
        self.chunks = chunks
        self.closed = False

    def iter_content(self, chunk_size):
        yield from self.chunks

    def json(self):
        return {"sha": "e" * 40}

    def close(self):
        self.closed = True


class FakeSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url))
        if url.endswith("/info/refs?service=git-upload-pack"):
            sha = "e" * 40
            payload = (
                "001e# service=git-upload-pack\n"
                f"0000015a{sha} HEAD\0symref=HEAD:refs/heads/main\n"
                f"003f{sha} refs/heads/main\n0000"
            ).encode()
            return FakeResponse(status_code=self.response.status_code, chunks=(payload,))
        return self.response


class PinnedCommitGitHubClientTests(TestCase):
    """A CI-posted commit syncs with no GitHub REST API call at all (intake 64022d5c)."""

    REPO = "DataTalksClub/content"

    def github(self, response):
        session = FakeSession(response)
        return ci_trigger.PinnedCommitGitHubClient(session=session), session

    def test_the_engine_looks_up_the_pinned_commit_client(self):
        from community_base.content_sync import github

        self.assertIs(github.GitHubClient, ci_trigger.PinnedCommitGitHubClient)

    def test_pinned_sync_resolves_and_downloads_without_the_rest_api(self):
        response = FakeResponse(chunks=(b"abc", b"", b"def"))
        client, session = self.github(response)
        with tempfile.TemporaryDirectory() as tmp, ci_trigger.pinned_commit(self.REPO, "f" * 40):
            commit = client.resolve_commit(self.REPO)
            destination = Path(tmp) / "source.tar.gz"
            client.download_archive(self.REPO, commit, destination)
            data = destination.read_bytes()

        self.assertEqual(commit, "f" * 40)
        self.assertEqual(data, b"abcdef")
        self.assertEqual(
            session.calls,
            [("GET", f"https://codeload.github.com/{self.REPO}/tar.gz/{'f' * 40}")],
        )
        self.assertTrue(response.closed)

    def test_codeload_refusal_names_its_status(self):
        client, _ = self.github(FakeResponse(status_code=404))
        with (
            tempfile.TemporaryDirectory() as tmp,
            ci_trigger.pinned_commit(self.REPO, "f" * 40),
            self.assertRaisesRegex(Exception, "GitHub archive request failed with status 404"),
        ):
            client.download_archive(self.REPO, "f" * 40, Path(tmp) / "a.tar.gz")

    def test_archive_size_limit_still_applies(self):
        client, _ = self.github(FakeResponse(chunks=(b"x" * 10,)))
        client.max_archive_bytes = 5
        with (
            tempfile.TemporaryDirectory() as tmp,
            ci_trigger.pinned_commit(self.REPO, "f" * 40),
            self.assertRaisesRegex(Exception, "size limit"),
        ):
            client.download_archive(self.REPO, "f" * 40, Path(tmp) / "a.tar.gz")

    def test_without_a_pin_the_engine_client_behaviour_is_unchanged(self):
        client, session = self.github(FakeResponse())

        self.assertEqual(client.resolve_commit(self.REPO), "e" * 40)
        self.assertIn(
            session.calls,
            (
                [("GET", f"https://github.com/{self.REPO}.git/info/refs?service=git-upload-pack")],
                [("GET", f"https://api.github.com/repos/{self.REPO}/commits/HEAD")],
            ),
        )

    def test_a_pin_for_another_repository_or_commit_is_ignored(self):
        client, session = self.github(FakeResponse())
        with (
            tempfile.TemporaryDirectory() as tmp,
            ci_trigger.pinned_commit("DataTalksClub/faq", "f" * 40),
        ):
            self.assertEqual(client.resolve_commit(self.REPO), "e" * 40)
            client.download_archive(self.REPO, "1" * 40, Path(tmp) / "a.tar.gz")

        self.assertIn(
            [url for _, url in session.calls],
            (
                [
                    f"https://github.com/{self.REPO}.git/info/refs?service=git-upload-pack",
                    f"https://codeload.github.com/{self.REPO}/tar.gz/{'1' * 40}",
                ],
                [
                    f"https://api.github.com/repos/{self.REPO}/commits/HEAD",
                    f"https://api.github.com/repos/{self.REPO}/tarball/{'1' * 40}",
                ],
            ),
        )


class GitHubSigningKeyCacheTests(TestCase):
    """JWKS comes from the shared cache after the first fetch (intake cc786590)."""

    def setUp(self):
        from django.core.cache import cache

        cache.delete(ci_trigger.JWKS_CACHE_KEY)
        self.addCleanup(cache.delete, ci_trigger.JWKS_CACHE_KEY)
        ci_trigger._last_jwks_fetch = None
        self.addCleanup(setattr, ci_trigger, "_last_jwks_fetch", None)
        ci_trigger._local_jwks = None
        self.addCleanup(setattr, ci_trigger, "_local_jwks", None)

    @staticmethod
    def jwks(*pairs):
        keys = []
        for kid, key in pairs:
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
            keys.append({**jwk, "kid": kid, "use": "sig", "alg": "RS256"})
        return {"keys": keys}

    def fetches(self, body):
        response = type(
            "Response",
            (),
            {"raise_for_status": lambda self: None, "json": lambda self: body},
        )()
        return patch.object(ci_trigger.requests, "get", return_value=response)

    def test_first_fetch_fills_the_shared_cache_and_later_reads_skip_github(self):
        with self.fetches(self.jwks(("k1", PRIVATE_KEY))) as fetched:
            claims = ci_trigger.verify_token(token())
            self.assertEqual(claims["repository"], CONFIG["repository"])
            self.assertEqual(fetched.call_count, 1)
            # Another worker process: nothing in memory, the cache answers.
            ci_trigger._last_jwks_fetch = None
            ci_trigger._local_jwks = None
            ci_trigger.verify_token(token())
            ci_trigger.verify_token(token())
            self.assertEqual(fetched.call_count, 1)

    @patch.object(ci_trigger.time, "monotonic")
    def test_rotated_key_refetches_once_then_unknown_ids_are_refused_without_fetching(self, clock):
        clock.return_value = 10.0
        with self.fetches(self.jwks(("k1", PRIVATE_KEY))):
            ci_trigger.verify_token(token())
        rotated = jwt.encode(claims(), OTHER_KEY, algorithm="RS256", headers={"kid": "k2"})
        # A newly started worker can refresh a stale shared key set even early after boot.
        ci_trigger._last_jwks_fetch = None
        with self.fetches(self.jwks(("k1", PRIVATE_KEY), ("k2", OTHER_KEY))) as fetched:
            ci_trigger.verify_token(rotated)
            self.assertEqual(fetched.call_count, 1)
            bogus = jwt.encode(claims(), OTHER_KEY, algorithm="RS256", headers={"kid": "zz"})
            with self.assertRaises(ci_trigger.CITokenError) as caught:
                ci_trigger.verify_token(bogus)
            self.assertEqual(caught.exception.code, "signing_key_unavailable")
            self.assertEqual(fetched.call_count, 1)

    def test_github_outage_refuses_the_token(self):
        with patch.object(
            ci_trigger.requests, "get", side_effect=ci_trigger.requests.ConnectionError("down")
        ):
            with self.assertRaises(ci_trigger.CITokenError) as caught:
                ci_trigger.verify_token(token())
        self.assertEqual(caught.exception.code, "signing_key_unavailable")

    def test_hot_verification_reuses_the_parsed_key_until_expiry(self):
        """A warm worker only consults the shared set after the local key expires."""

        with self.fetches(self.jwks(("k1", PRIVATE_KEY))):
            ci_trigger.verify_token(token())
        reads = []

        real_get = cache.get

        def counting_get(key, *args, **kwargs):
            if key == ci_trigger.JWKS_CACHE_KEY:
                reads.append(key)
            return real_get(key, *args, **kwargs)

        with patch.object(cache, "get", counting_get):
            ci_trigger.verify_token(token())
            self.assertEqual(reads, [])
            with patch.object(
                ci_trigger.time,
                "monotonic",
                return_value=ci_trigger.time.monotonic() + ci_trigger.JWKS_LOCAL_SECONDS + 1,
            ):
                ci_trigger.verify_token(token())
        self.assertEqual(reads, [ci_trigger.JWKS_CACHE_KEY])


class CITriggerQueryBudgetTests(TestCase):
    """``GET /api/content-sync/ci/`` loads the source and latest log in one read."""

    def setUp(self):
        self.source, _ = ContentSource.objects.update_or_create(
            slug="dtc-content",
            defaults={
                "repo_name": "DataTalksClub/content",
                "webhook_secret": "synthetic",
                "is_enabled": True,
            },
        )
        patcher = patch.object(ci_trigger, "signing_key", return_value=PRIVATE_KEY.public_key())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = reverse("content-sync-ci")

    def get(self):
        return self.client.get(
            self.url, {"source": "dtc-content"}, HTTP_AUTHORIZATION=f"Bearer {token()}"
        )

    def measured_get(self):
        # Warm once so the measurement is the steady state, then count.
        self.assertEqual(self.get().status_code, 200)
        with CaptureQueriesContext(connection) as queries:
            response = self.get()
        self.assertEqual(response.status_code, 200)
        return response, len(queries)

    def test_steady_get_is_one_statement(self):
        SyncLog.objects.create(source=self.source, status=SyncStatus.SUCCESS)

        _, statements = self.measured_get()

        self.assertEqual(statements, 1)

    def test_fresh_running_log_skips_the_reap_without_extra_statements(self):
        log = SyncLog.objects.create(source=self.source, status=SyncStatus.RUNNING)

        _, statements = self.measured_get()

        self.assertEqual(statements, 1)
        log.refresh_from_db()
        self.assertEqual(log.status, SyncStatus.RUNNING)

    def test_stale_running_newest_still_reaps_through_the_view(self):
        log = SyncLog.objects.create(source=self.source, status=SyncStatus.RUNNING)
        stale = timezone.now() - timedelta(seconds=ci_trigger.STALE_AFTER_SECONDS + 10)
        SyncLog.objects.filter(pk=log.pk).update(started_at=stale)

        response = self.get()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["latest_sync"]["status"], "failed")
        log.refresh_from_db()
        self.assertEqual(log.status, SyncStatus.FAILED)


class CITriggerStandbyRoutingTests(TestCase):
    """Status polls read only the standby, including during a long running sync.

    Prod (14 Dec 2026, 30 min): ``GET /api/content-sync/ci/`` averaged 3.4 SQL
    with 1.8 on the primary, p95 1776 ms.  dtc-content syncs run ~160 s at
    p50 and the workflow polls every 10 s; each poll past 90 s ran the reap's
    no-op compare-and-swap UPDATE on the primary, re-read there, and set the
    read-your-own-writes pin (one more primary WAL lookup).  The heartbeat the
    standby already returns now settles a live run without the primary.
    """

    def setUp(self):
        self.source, _ = ContentSource.objects.update_or_create(
            slug="dtc-content",
            defaults={
                "repo_name": "DataTalksClub/content",
                "webhook_secret": "synthetic",
                "is_enabled": True,
                "sync_locked_at": None,
            },
        )
        patcher = patch.object(ci_trigger, "signing_key", return_value=PRIVATE_KEY.public_key())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.url = reverse("content-sync-ci")

    @contextmanager
    def standby_routing(self):
        """Run the production router with a standby; record where each statement would go.

        The test database has one alias, so every statement still executes on
        it; the spy records the alias production would pick.  Reads the router
        sends to ``replica`` are standby reads, everything else (writes, reads
        after a write or inside a transaction the request opened) is primary.
        """

        from django.db import router

        from core import db_router

        routed: dict[str, list[str]] = {"replica": [], "primary": []}
        outer_atomic_depth = len(connection.atomic_blocks)

        class SpyRouter(db_router.PrimaryReplicaRouter):
            def db_for_read(self, model, **hints):
                reads_standby = (
                    db_router._use_replica.get()
                    and not db_router._wrote_in_request.get()
                    and len(connection.atomic_blocks) <= outer_atomic_depth
                )
                routed["replica" if reads_standby else "primary"].append(
                    f"read:{model._meta.label_lower}"
                )
                return "default"

            def db_for_write(self, model, **hints):
                routed["primary"].append(f"write:{model._meta.label_lower}")
                return "default"

        databases = {**settings.DATABASES, "replica": {}}
        with (
            patch.dict(router.__dict__, {"routers": [SpyRouter()]}),
            patch.object(db_router.settings, "DATABASES", databases),
            patch.object(db_router, "primary_wal_lsn", return_value=None) as wal,
        ):
            yield routed
        routed["primary_wal_lookups"] = [str(call) for call in wal.mock_calls]

    def poll(self, *, warm=True):
        # Warm once (URL resolver, lazy imports), then measure the steady
        # poll; a poll that is expected to reap must be the first one.
        if warm:
            self.client.get(
                self.url, {"source": "dtc-content"}, HTTP_AUTHORIZATION=f"Bearer {token()}"
            )
        with (
            CaptureQueriesContext(connection) as queries,
            self.standby_routing() as routed,
        ):
            response = self.client.get(
                self.url, {"source": "dtc-content"}, HTTP_AUTHORIZATION=f"Bearer {token()}"
            )
        self.assertEqual(response.status_code, 200)
        return response, routed, len(queries)

    def running_log(self, *, age_seconds, lock_age_seconds):
        now = timezone.now()
        log = SyncLog.objects.create(source=self.source, status=SyncStatus.RUNNING)
        SyncLog.objects.filter(pk=log.pk).update(started_at=now - timedelta(seconds=age_seconds))
        ContentSource.objects.filter(pk=self.source.pk).update(
            sync_locked_at=None
            if lock_age_seconds is None
            else now - timedelta(seconds=lock_age_seconds)
        )
        return log

    def assert_standby_only(self, response, routed, statements):
        self.assertEqual(statements, 1)
        self.assertEqual(routed["primary"], [])
        self.assertEqual(routed["primary_wal_lookups"], [])
        self.assertEqual(len(routed["replica"]), 1)
        # Nothing was written, so the CI client is not pinned to the primary.
        self.assertNotIn("_dtc_rw", response.cookies)

    def test_idle_source_poll_is_one_standby_statement(self):
        SyncLog.objects.create(source=self.source, status=SyncStatus.SUCCESS)

        response, routed, statements = self.poll()

        self.assert_standby_only(response, routed, statements)
        self.assertEqual(response.json()["latest_sync"]["status"], "success")

    def test_long_running_sync_with_live_heartbeat_polls_only_the_standby(self):
        """The prod case: a 160 s dtc-content sync polled past the 90 s mark."""

        log = self.running_log(age_seconds=160, lock_age_seconds=5)

        with patch.object(ci_trigger, "reap_interrupted_sync") as reap:
            response, routed, statements = self.poll()

        reap.assert_not_called()
        self.assert_standby_only(response, routed, statements)
        self.assertEqual(response.json()["latest_sync"]["status"], "running")
        log.refresh_from_db()
        self.assertEqual(log.status, SyncStatus.RUNNING)

    def test_long_running_sync_without_patching_the_reap_stays_on_the_standby(self):
        self.running_log(age_seconds=600, lock_age_seconds=ci_trigger.HEARTBEAT_SECONDS)

        response, routed, statements = self.poll()

        self.assert_standby_only(response, routed, statements)

    def test_stale_heartbeat_still_reaps_on_the_primary(self):
        """Freshness: an orphaned run is still failed by the very next poll."""

        for name, lock_age in {"stale lock": 200, "no lock": None}.items():
            with self.subTest(name):
                SyncLog.objects.all().delete()
                log = self.running_log(age_seconds=300, lock_age_seconds=lock_age)

                response, routed, _ = self.poll(warm=False)

                latest = response.json()["latest_sync"]
                self.assertEqual(latest["status"], "failed")
                self.assertTrue(latest["errors"][-1]["error"].startswith("interrupted:"))
                self.assertIn("write:cb_content_sync.contentsource", routed["primary"])
                log.refresh_from_db()
                self.assertEqual(log.status, SyncStatus.FAILED)

    def test_reap_that_finds_a_live_lock_on_the_primary_skips_the_re_read(self):
        # The standby showed a stale lock, the primary's compare-and-swap kept
        # the run (a heartbeat landed in between): nothing changed, no re-read.
        self.running_log(age_seconds=300, lock_age_seconds=200)

        with patch.object(ci_trigger, "reap_interrupted_sync", return_value=0) as reap:
            response, routed, statements = self.poll(warm=False)

        reap.assert_called_once_with(self.source.pk)
        self.assertEqual(statements, 1)
        self.assertEqual(routed["primary"], [])
        self.assertEqual(response.json()["latest_sync"]["status"], "running")

    def test_a_fresh_sync_never_consults_the_heartbeat_or_the_primary(self):
        self.running_log(age_seconds=10, lock_age_seconds=None)

        with patch.object(ci_trigger, "reap_interrupted_sync") as reap:
            response, routed, statements = self.poll()

        reap.assert_not_called()
        self.assert_standby_only(response, routed, statements)
