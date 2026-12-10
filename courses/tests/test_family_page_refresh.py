"""Background refresh of the course family pages (intake 8b1768de).

``/courses/<slug>`` re-rendered its anonymous page and rebuilt its shared
public half on visitors' requests every five minutes (count freshness and the
shared entry's TTL) and after every content write: 12-15 statements and up to
830 ms CPU on such a request.  ``core.public_page_refresh`` renews both in
the background instead.  These tests pin that a refresh leaves an anonymous
visit a page-cache hit and a signed-in visit with no build of its own, that
the refreshed page is the ordinary anonymous render, that each viewer keeps
their own state, and when a refresh is due.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from unittest.mock import patch

from django.core.management import get_commands
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core import page_cache, public_page_refresh
from core.db_router import _is_write_sql
from core.page_cache import PAGE_CACHE_TABLE, invalidate_anonymous_page_cache
from courses.models import RegistrationCampaign
from courses.tests import test_signed_in_shared_cache_family as shared_family_tests
from courses.views.family_primary_action import REGISTER, REGISTERED
from courses.views.registration_panel import SESSION_FLASH

_FAMILY_BUILD_TABLES = ("courses_project", "courses_sharedmodule", "courses_projectsubmission")


def _family_build_queries(queries) -> list[str]:
    return [
        query["sql"]
        for query in queries
        if PAGE_CACHE_TABLE not in query["sql"]
        and any(table in query["sql"] for table in _FAMILY_BUILD_TABLES)
    ]


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class FamilyPageRefreshTests(shared_family_tests.SignedInFamilySharedCacheTests):
    # Reuses the base fixture (family, cohort, campaign, an enrolled learner
    # and a visitor who is not); the base's own tests run in their module.
    locals().update(
        {
            name: None
            for name in dir(shared_family_tests.SignedInFamilySharedCacheTests)
            if name.startswith("test_")
        }
    )

    def test_refresh_makes_the_anonymous_visit_a_hit(self) -> None:
        result = public_page_refresh.refresh_once()

        self.assertTrue(result.refreshed)
        self.assertEqual(result.reason, "first")
        self.assertGreaterEqual(result.entries, 1)
        self.assertEqual(result.pages_failed, 0)
        self.client.logout()
        response = self.client.get(self.path)
        self.assertEqual(response.headers.get("X-Page-Cache"), "HIT")

    def test_refreshed_page_is_the_anonymous_render(self) -> None:
        self.client.logout()
        organic = self.client.get(self.path).content
        page_cache.reset_page_cache_state()

        public_page_refresh.refresh_once()
        served = self.client.get(self.path)

        self.assertEqual(served.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(
            shared_family_tests._TOKEN.sub(b"", served.content),
            shared_family_tests._TOKEN.sub(b"", organic),
        )

    def test_signed_in_visit_after_a_refresh_builds_nothing(self) -> None:
        public_page_refresh.refresh_once()
        for user in (self.learner, self.visitor):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                with CaptureQueriesContext(connection) as queries:
                    response = self.client.get(self.path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(_family_build_queries(queries), [])

    def test_each_viewer_keeps_their_own_state_after_a_refresh(self) -> None:
        public_page_refresh.refresh_once()
        self.assertEqual(self._get(self.learner).context["family_action"].kind, REGISTERED)
        self.assertEqual(self._get(self.visitor).context["family_action"].kind, REGISTER)
        anonymous = self._get(None)
        self.assertNotIn(self.learner.email.encode(), anonymous.content)
        self.assertNotIn(self.visitor.email.encode(), anonymous.content)

    def test_refresh_rebuilds_a_fresh_shared_half_and_restores_the_page(self) -> None:
        from courses.views import course_page_context

        public_page_refresh.refresh_once()
        builder = course_page_context._family_public_context
        with patch.object(
            course_page_context, "_family_public_context", side_effect=builder
        ) as build:
            result = public_page_refresh.refresh_once(force=True)
            # The visitor's request after the refresh does not build again.
            self._get(self.visitor)
        self.assertEqual(result.pages_stored, result.entries)
        # One build per family; the last entry is the /courses catalogue.
        self.assertEqual(build.call_count, result.entries - 1)
        self.client.logout()
        self.assertEqual(self.client.get(self.path).headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(self.client.get(reverse("course_list")).headers.get("X-Page-Cache"), "HIT")

    def test_a_refresh_is_due_on_age_generation_and_day_only(self) -> None:
        self.assertTrue(public_page_refresh.refresh_once().refreshed)
        self.assertFalse(public_page_refresh.refresh_once().refreshed)

        invalidate_anonymous_page_cache(reason="test")
        again = public_page_refresh.refresh_once()
        self.assertTrue(again.refreshed)
        self.assertEqual(again.reason, "generation")

        due = public_page_refresh.refresh_due
        state = {"generation": "g", "day": "2026-12-08", "at": 1000.0}
        self.assertEqual(due(state, generation="g", day="2026-12-08", now=1000.0 + 60), "")
        self.assertEqual(due(state, generation="g", day="2026-12-08", now=1000.0 + 120), "age")
        self.assertEqual(due(state, generation="g", day="2026-12-09", now=1001.0), "day")
        self.assertEqual(due(None, generation="g", day="2026-12-08", now=1001.0), "first")

    def test_a_held_claim_skips_the_refresh(self) -> None:
        page_cache._backend().add(public_page_refresh._claim_key(), 1.0, 60)
        self.assertFalse(public_page_refresh.refresh_once().refreshed)

    def test_one_claim_covers_every_release(self) -> None:
        """A refresher of another release holding the claim stops this one (intake 0f5c8c4d)."""
        with override_settings(SOURCE_SHA="1" * 40):
            other_claim = public_page_refresh._claim_key()
        self.assertEqual(other_claim, public_page_refresh._claim_key())
        page_cache._backend().add(other_claim, 1.0, 60)
        self.assertFalse(public_page_refresh.refresh_once().refreshed)

    def test_a_draining_release_yields_to_the_newer_one(self) -> None:
        """Once a newer release refreshed first, the old container's age refreshes stop."""
        with override_settings(SOURCE_SHA="1" * 40):
            self.assertEqual(public_page_refresh.refresh_once().reason, "first")
        with override_settings(SOURCE_SHA="2" * 40):
            self.assertEqual(public_page_refresh.refresh_once().reason, "first")
            self.assertEqual(page_cache._backend().get(public_page_refresh._owner_key()), "2" * 40)
        with (
            override_settings(SOURCE_SHA="1" * 40),
            patch.object(public_page_refresh, "REFRESH_AGE_SECONDS", 0),
        ):
            self.assertFalse(public_page_refresh.refresh_once().refreshed)
        with (
            override_settings(SOURCE_SHA="2" * 40),
            patch.object(public_page_refresh, "REFRESH_AGE_SECONDS", 0),
        ):
            again = public_page_refresh.refresh_once()
        self.assertTrue(again.refreshed)
        self.assertEqual(again.reason, "age")

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=False)
    def test_nothing_runs_while_the_page_cache_is_off(self) -> None:
        self.assertFalse(public_page_refresh.refresh_once().refreshed)

    def test_signed_in_page_reads_the_readers_registrations_once(self) -> None:
        """The newsletter question reuses the request's registration snapshot."""

        self._get(self.visitor)
        with CaptureQueriesContext(connection) as queries:
            self._get(self.visitor)
        reads = [
            query["sql"]
            for query in queries
            if 'FROM "courses_courseregistration"' in query["sql"] and "COUNT(" not in query["sql"]
        ]
        self.assertEqual(len(reads), 1, reads)

    def _writes_on_warm_get(self, user, before=None) -> list[str]:
        self.client.force_login(user)
        self.assertEqual(self.client.get(self.path).status_code, 200)
        if before is not None:
            before()
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(self.path).status_code, 200)
        # Test settings keep the shared tier in a database table; on prod it
        # is Redis, so its statements are not database writes.
        return [
            query["sql"]
            for query in queries
            if PAGE_CACHE_TABLE not in query["sql"] and _is_write_sql(query["sql"])
        ]

    def test_warm_signed_in_get_writes_nothing(self) -> None:
        """A plain signed-in visit sends no write, so no primary round trip.

        Any write on a GET moves the request's response-time work to the
        primary (the statement plus the read-your-own-writes WAL position,
        prod ``dbp_n=2``).
        """

        for user in (self.learner, self.visitor):
            with self.subTest(user=user.username):
                self.assertEqual(self._writes_on_warm_get(user), [])

    def test_only_a_pending_registration_flash_writes_the_session(self) -> None:
        """The redirect after a registration POST consumes its flash: one session save.

        This is the remaining ``dbp_n=2`` on signed-in family GETs on prod
        (one per registration POST), and it is the visitor's own write.
        """

        campaign = RegistrationCampaign.objects.get(slug="shared-family")

        def leave_a_flash() -> None:
            session = self.client.session
            session[SESSION_FLASH] = {str(campaign.pk): "registered"}
            session.save()

        writes = self._writes_on_warm_get(self.visitor, before=leave_a_flash)
        self.assertEqual(len(writes), 1, writes)
        self.assertIn('"django_session"', writes[0])
        self.assertNotIn(str(campaign.pk), self.client.session.get(SESSION_FLASH, {}))
        self.assertEqual(self._writes_on_warm_get(self.visitor), [])


class RefresherBootTests(SimpleTestCase):
    """gunicorn starts the refresher on production boots only."""

    @staticmethod
    def _config():
        root = Path(__file__).resolve().parents[2]
        spec = importlib.util.spec_from_file_location(
            "website_gunicorn_refresh", root / "gunicorn.conf.py"
        )
        assert spec is not None and spec.loader is not None
        config = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(config)
        return config

    def test_production_boot_runs_the_refresher_at_low_priority(self) -> None:
        config = self._config()
        with patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "website.settings.production"}):
            command = config._public_page_refresh_command()
        self.assertIsNotNone(command)
        self.assertEqual(command[1:3], ["manage.py", "refresh_public_pages"])
        self.assertIn("--nice", command)
        self.assertIn("refresh_public_pages", get_commands())

    def test_other_boots_and_the_switch_skip_it(self) -> None:
        config = self._config()
        with patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "website.settings.test"}):
            self.assertIsNone(config._public_page_refresh_command())
        with patch.dict(
            os.environ,
            {"DJANGO_SETTINGS_MODULE": "website.settings.production", "PAGE_CACHE_REFRESH": "off"},
        ):
            self.assertIsNone(config._public_page_refresh_command())
