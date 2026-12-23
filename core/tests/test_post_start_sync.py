from pathlib import Path
from unittest import TestCase

from core import post_start_sync

ROOT = Path(__file__).resolve().parents[2]


class PostStartSyncTests(TestCase):
    def _run(self, answers, *, environ=None, codes=None, wait_seconds=600.0):
        clock = {"now": 0.0}
        calls: list[list[str]] = []
        answers = list(answers)

        def sleep(seconds):
            clock["now"] += seconds

        def call(command):
            calls.append(list(command))
            return (codes or {}).get(command[-1], 0)

        post_start_sync.run(
            is_serving=lambda: answers.pop(0) if answers else True,
            call=call,
            sleep=sleep,
            monotonic=lambda: clock["now"],
            environ=environ or {},
            wait_seconds=wait_seconds,
        )
        return calls, clock["now"]

    def test_syncs_run_only_after_web_answers_in_original_order(self):
        calls, waited = self._run([False, False, True])
        self.assertEqual(waited, 2.0)
        self.assertEqual(
            calls,
            [
                ["python", "manage.py", "sync_relay_schedules"],
                ["python", "manage.py", "import_mail_templates"],
                ["python", "manage.py", "backfill_cb_certificates"],
            ],
        )

    def test_staging_skips_the_schedule_sync(self):
        calls, _ = self._run([True], environ={"RELAY_SYNC_SCHEDULES": "false"})
        self.assertEqual(
            calls,
            [
                ["python", "manage.py", "import_mail_templates"],
                ["python", "manage.py", "backfill_cb_certificates"],
            ],
        )

    def test_failed_sync_does_not_stop_the_next_one(self):
        calls, _ = self._run([True], codes={"sync_relay_schedules": 1})
        self.assertEqual(len(calls), 3)

    def test_syncs_still_run_when_web_never_answers(self):
        calls, waited = self._run([False] * 100, wait_seconds=5.0)
        self.assertEqual(waited, 5.0)
        self.assertEqual(len(calls), 3)

    def test_entrypoint_starts_sync_in_background_before_serving(self):
        entrypoint = (ROOT / "entrypoint.sh").read_text()
        self.assertNotIn("python manage.py import_mail_templates", entrypoint)
        self.assertNotIn("python manage.py sync_relay_schedules", entrypoint)
        self.assertIn("python -m core.post_start_sync &\n", entrypoint)
        self.assertLess(
            entrypoint.index("manage.py web_bootstrap"),
            entrypoint.index("python -m core.post_start_sync &"),
        )
        self.assertLess(
            entrypoint.index("python -m core.post_start_sync &"),
            entrypoint.index("exec gunicorn"),
        )
