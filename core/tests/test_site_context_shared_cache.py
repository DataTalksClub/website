"""Site announcement and masthead navigation share one cross-worker tier (intake fd400b73).

Every HTML render reads both through ``core.context_processors.site_context``.
The process-local 5 s entry mostly expired between one Gunicorn worker's
requests, so each render refilled it from the primary database.  The shared
tier (``CACHES["default"]``, local Redis in production) now answers that
refill; a write must still reach every worker, and the shared entries must hold
only public, viewer-independent values.
"""

from __future__ import annotations

import pickle
import uuid

from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.test import TestCase

from core import navigation, site_settings
from core.navigation import (
    default_navigation_entries,
    public_primary_navigation,
    replace_site_navigation,
)
from core.site_settings import (
    ANNOUNCEMENT_ENABLED_KEY,
    ANNOUNCEMENT_MESSAGE_KEY,
    public_announcement,
    update_site_settings,
)
from core.ttl_cache import clear_all_ttl_caches


def _other_worker() -> None:
    """Drop only the process-local tier, as another worker (or 5 s later) sees it."""

    site_settings._ANNOUNCEMENT_CACHE.clear()
    navigation._NAVIGATION_CACHE.clear()


def _announce(message: str) -> None:
    update_site_settings(
        updates=[
            {"key": ANNOUNCEMENT_ENABLED_KEY, "value": True, "expected_revision": 0},
            {"key": ANNOUNCEMENT_MESSAGE_KEY, "value": message, "expected_revision": 0},
        ],
        source="studio",
        idempotency_key=str(uuid.uuid4()),
        actor_ref="user:114",
    )


def _relabel_first_entry(label: str) -> None:
    entries = [entry.as_dict() for entry in default_navigation_entries()]
    replace_site_navigation(
        entries=[{**entries[0], "label": label}, *entries[1:]],
        expected_revision=0,
        source="studio",
        idempotency_key=str(uuid.uuid4()),
        actor_ref="user:187",
    )


class SiteContextSharedTierTests(TestCase):
    def setUp(self) -> None:
        clear_all_ttl_caches()
        self.addCleanup(clear_all_ttl_caches)

    def test_an_expired_process_entry_is_refilled_from_the_shared_tier(self) -> None:
        announcement = public_announcement()
        entries = public_primary_navigation()
        _other_worker()
        with self.assertNumQueries(0):
            self.assertEqual(public_announcement(), announcement)
            self.assertEqual(public_primary_navigation(), entries)

    def test_a_settings_write_reaches_every_worker(self) -> None:
        self.assertIsNone(public_announcement())
        _announce("Maintenance tonight")
        _other_worker()
        self.assertEqual(public_announcement(), {"message": "Maintenance tonight"})

    def test_a_menu_write_reaches_every_worker(self) -> None:
        before = public_primary_navigation()
        _relabel_first_entry("Gatherings")
        _other_worker()
        after = public_primary_navigation()
        self.assertNotEqual(after, before)
        self.assertIn("Gatherings", [entry["label"] for entry in after])

    def test_a_committed_write_bumps_the_shared_tier_again(self) -> None:
        # A worker that refilled from pre-commit rows while the writer's
        # transaction was open must not keep that answer for the shared TTL.
        public_announcement()
        public_primary_navigation()
        with self.captureOnCommitCallbacks(execute=True):
            _announce("After commit")
            _relabel_first_entry("Committed")
        _other_worker()
        self.assertEqual(public_announcement(), {"message": "After commit"})
        self.assertIn("Committed", [entry["label"] for entry in public_primary_navigation()])

    def test_shared_entries_hold_no_per_user_content(self) -> None:
        _announce("Public notice")
        member = get_user_model().objects.create_user(
            username="sharedtier-member",
            email="sharedtier-member@example.com",
            password="unused-Pass-1234",
            first_name="Quillon",
        )
        self.client.force_login(member)
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Public notice")
        csrf = self.client.cookies["csrftoken"].value if "csrftoken" in self.client.cookies else ""

        backend = caches["default"]
        stored = [
            backend.get(site_settings._ANNOUNCEMENT_SHARED_CACHE._entry_key("default")),
            backend.get(navigation._NAVIGATION_SHARED_CACHE._entry_key("default")),
        ]
        self.assertTrue(all(entry is not None for entry in stored), stored)
        secrets = [member.email, member.username, member.first_name]
        if csrf:
            secrets.append(csrf)
        for entry in stored:
            raw = pickle.dumps(entry)
            for secret in secrets:
                self.assertNotIn(secret.encode(), raw)
            self.assertNotIn(b"WSGIRequest", raw)
            self.assertNotIn(b"SimpleLazyObject", raw)
