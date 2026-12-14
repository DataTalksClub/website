"""Shared Studio navigation/request cost budget (t4450u, residual t4449u).

Every Studio page authorizes its page capability and then re-checks every
navigable capability to build the sidebar. That shared work used to repeat
the full user + permission + staff-session round trip per sidebar entry
(100+ queries per page, one ``last_seen_at`` UPDATE per entry, and the first
UPDATE pinned the rest of the render to the primary). The shared components
are now memoized per request with the activity touch deferred to request
end and throttled (t4449u residual): the render stays read-only and a busy
session writes at most once per minute, so steady repeats are replica-only.
These tests pin the budget so a future sidebar capability or
context-processor addition cannot silently reintroduce per-entry round
trips.
"""

from __future__ import annotations

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from accounts.studio_roles import ROLE_PERMISSIONS
from accounts.studio_test_support import authenticated_studio_client, make_studio_user


def _shared_pages() -> list[tuple[str, str]]:
    return [
        ("home", reverse("studio:home")),
        ("audit-list", reverse("studio:audit-list")),
        ("navigation", reverse("studio:navigation")),
        ("settings", reverse("studio:settings")),
        ("sponsor-list", reverse("studio:sponsor-list")),
    ]


class StudioSharedNavigationCostTests(TestCase):
    def setUp(self) -> None:
        self.user = make_studio_user(
            username="studio-shared-cost", roles=tuple(sorted(ROLE_PERMISSIONS))
        )
        self.client = authenticated_studio_client(self.user)

    def test_shared_cost_is_small_and_flat_across_sections(self) -> None:
        # Warm process-local caches the way production workers are warm.
        for _, url in _shared_pages():
            self.assertEqual(self.client.get(url).status_code, 200)

        counts: dict[str, int] = {}
        for name, url in _shared_pages():
            with CaptureQueriesContext(connection) as ctx:
                response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            counts[name] = len(ctx)
            updates = [q for q in ctx if q["sql"].lstrip().upper().startswith("UPDATE")]
            # Throttled activity (t4449u residual): a fresh session's stamp
            # is current, so steady repeats write nothing and stay
            # replica-only; the render itself is read-only either way.
            self.assertEqual(len(updates), 0, f"{name}: {len(ctx)} queries")
        for name, count in counts.items():
            self.assertLessEqual(count, 16, f"{name}: {count} queries")

    def test_repeated_navigation_issues_stable_query_counts(self) -> None:
        url = reverse("studio:home")
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as first:
            self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as second:
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(len(first), len(second))
