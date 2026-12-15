"""The worker fires allowlisted schedules where Relay does not host them."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from community_base.jobs.dispatch import hash_key
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import registered_schedules
from django.db import connection, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

import accounts.newsletter_jobs  # noqa: F401  (registers the newsletter schedules)
from core.worker_schedules import cron_matches, dispatch_due_schedules, latest_fire

RECONCILE = "accounts.newsletter-reconcile"
HEALTH = "accounts.newsletter-sync-health"


def at(hour, minute, day=7):
    return datetime(2026, 12, day, hour, minute, 20, tzinfo=UTC)


class CronTests(SimpleTestCase):
    def test_fields(self):
        self.assertTrue(cron_matches("30 4 * * *", at(4, 30)))
        self.assertFalse(cron_matches("30 4 * * *", at(4, 31)))
        self.assertTrue(cron_matches("*/15 * * * *", at(13, 45)))
        self.assertFalse(cron_matches("*/15 * * * *", at(13, 46)))
        self.assertTrue(cron_matches("0 9 * * 1", at(9, 0)))  # 2026-12-07 is a Monday
        self.assertFalse(cron_matches("0 9 * * 0", at(9, 0)))
        self.assertTrue(cron_matches("5,10-12 1 * * *", at(1, 11)))

    def test_latest_fire_catches_up_within_the_window_only(self):
        self.assertEqual(latest_fire("30 4 * * *", at(5, 10)), at(4, 30).replace(second=0))
        self.assertIsNone(latest_fire("30 4 * * *", at(5, 31)))
        self.assertEqual(latest_fire("*/15 * * * *", at(13, 52)), at(13, 45).replace(second=0))

    def test_registered_newsletter_schedules_parse(self):
        names = {item.name: item for item in registered_schedules()}
        for name in (RECONCILE, HEALTH):
            latest_fire(names[name].cron, at(12, 0), timedelta(days=1))


@override_settings(RELAY_SYNC_SCHEDULES=False, WORKER_LOCAL_SCHEDULES=(RECONCILE, HEALTH))
class DispatchTests(TestCase):
    def _run(self, now):
        # Record the intents without running the handlers inline (sync backend).
        with patch("community_base.jobs.dispatch._best_effort_submit"):
            return dispatch_due_schedules(now)

    def test_each_fire_queues_one_job_once(self):
        self.assertEqual(self._run(at(4, 31)), 2)  # reconcile 04:30 + health 04:30
        self.assertEqual(self._run(at(4, 33)), 0)  # same fires: deduplicated
        self.assertEqual(self._run(at(4, 46)), 1)  # next health fire only
        handlers = sorted(JobIntent.objects.values_list("handler", flat=True))
        self.assertEqual(
            handlers,
            sorted(
                [
                    "accounts.newsletter_reconcile",
                    "accounts.newsletter_sync_health",
                    "accounts.newsletter_sync_health",
                ]
            ),
        )
        self.assertTrue(
            JobIntent.objects.filter(
                key_hash=hash_key(f"local-schedule:{RECONCILE}:20261207T0430Z")
            ).exists()
        )

    def test_unlisted_schedules_never_fire(self):
        with override_settings(WORKER_LOCAL_SCHEDULES=(HEALTH,)):
            self._run(at(4, 31))
        self.assertEqual(
            list(JobIntent.objects.values_list("handler", flat=True)),
            ["accounts.newsletter_sync_health"],
        )

    @override_settings(RELAY_SYNC_SCHEDULES=True)
    def test_nothing_fires_where_relay_hosts_the_schedules(self):
        self.assertEqual(self._run(at(4, 31)), 0)
        self.assertFalse(JobIntent.objects.exists())


@override_settings(RELAY_SYNC_SCHEDULES=False, WORKER_LOCAL_SCHEDULES=(RECONCILE, HEALTH))
class CommittedFireTests(TransactionTestCase):
    def _run(self, now: datetime, committed_fires: dict[str, datetime]) -> int:
        with patch("community_base.jobs.dispatch._best_effort_submit"):
            return dispatch_due_schedules(now, committed_fires=committed_fires)

    def test_worker_skips_known_fires_but_checks_new_fires_against_the_database(self):
        committed_fires: dict[str, datetime] = {}
        self.assertEqual(self._run(at(4, 31), committed_fires), 2)

        with self.assertNumQueries(0):
            self.assertEqual(self._run(at(4, 33), committed_fires), 0)

        new_worker_fires: dict[str, datetime] = {}
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self._run(at(4, 33), new_worker_fires), 0)
        lookups = [
            query["sql"]
            for query in queries
            if query["sql"].startswith("SELECT") and JobIntent._meta.db_table in query["sql"]
        ]
        self.assertEqual(len(lookups), 2)
        self.assertEqual(new_worker_fires, committed_fires)
        self.assertEqual(self._run(at(4, 46), committed_fires), 1)

    def test_rolled_back_fires_remain_eligible(self):
        committed_fires: dict[str, datetime] = {}
        with transaction.atomic():
            self.assertEqual(self._run(at(4, 31), committed_fires), 2)
            self.assertEqual(committed_fires, {})
            transaction.set_rollback(True)

        self.assertEqual(committed_fires, {})
        self.assertFalse(JobIntent.objects.exists())
        self.assertEqual(self._run(at(4, 32), committed_fires), 2)
