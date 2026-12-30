from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from management_auth import rate_counters
from management_auth.models import APIPrincipal, APIRateAdmission
from management_auth.rate_limits import RateLimitExceeded, admit_management

HOUR_START = datetime(2026, 12, 30, 12, tzinfo=UTC)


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
                        cost_class=cost_class, cost=10, principal=self.principal, now=HOUR_START
                    )
                with self.assertRaises(RateLimitExceeded) as denied:
                    admit_management(
                        cost_class=cost_class, cost=1, principal=self.principal, now=HOUR_START
                    )
                self.assertEqual(denied.exception.retry_after, 60)

    def test_exempt_budgets_pass_the_minute_caps_and_stop_at_3000_per_hour(self) -> None:
        start = HOUR_START + timedelta(minutes=55)
        for cost_class in ("write", "read"):
            with self.subTest(cost_class=cost_class):
                # All 3,000 units fit inside one minute, including 100 times the old write cap.
                for _ in range(300):
                    admit_management(
                        cost_class=cost_class,
                        cost=10,
                        principal=self.principal,
                        rate_limit_exempt=True,
                        now=start,
                    )
                with self.assertRaises(RateLimitExceeded) as denied:
                    admit_management(
                        cost_class=cost_class,
                        cost=1,
                        principal=self.principal,
                        rate_limit_exempt=True,
                        now=start + timedelta(minutes=10),
                    )
                self.assertEqual(denied.exception.retry_after, 50 * 60)
                admit_management(
                    cost_class=cost_class,
                    cost=10,
                    principal=self.principal,
                    rate_limit_exempt=True,
                    now=start + timedelta(hours=1),
                )
                self.assertEqual(
                    APIRateAdmission.objects.filter(
                        principal=self.principal, cost_class=cost_class
                    ).count(),
                    301,
                )

    def test_exempt_admission_does_not_depend_on_the_cache(self) -> None:
        with patch.object(rate_counters, "reserve", side_effect=rate_counters.CounterUnavailable):
            admit_management(
                cost_class="write",
                cost=5,
                principal=self.principal,
                rate_limit_exempt=True,
                now=HOUR_START,
            )
        self.assertEqual(APIRateAdmission.objects.get(principal=self.principal).cost, 5)
