from datetime import UTC, datetime

from django.test import TestCase

from management_auth import rate_counters
from management_auth.models import APIPrincipal
from management_auth.rate_limits import RateLimitExceeded, admit_management

MINUTE_START = datetime(2026, 12, 30, 12, tzinfo=UTC)


class PrincipalRateBudgetTests(TestCase):
    def setUp(self) -> None:
        rate_counters.clear_all()
        self.addCleanup(rate_counters.clear_all)
        self.principal = APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.SERVICE,
            name="Rate budget service",
            identity_snapshot="service:rate-budget",
        )

    def test_standard_budgets_are_120_read_and_30_write_per_minute(self) -> None:
        for cost_class, limit in (("read", 120), ("write", 30)):
            with self.subTest(cost_class=cost_class):
                for _ in range(limit // 10):
                    admit_management(
                        cost_class=cost_class, cost=10, principal=self.principal, now=MINUTE_START
                    )
                with self.assertRaises(RateLimitExceeded) as denied:
                    admit_management(
                        cost_class=cost_class, cost=1, principal=self.principal, now=MINUTE_START
                    )
                self.assertEqual(denied.exception.retry_after, 60)
