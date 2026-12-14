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
import logging
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from django.core.management import get_commands
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from core import page_cache, page_refresh_process, public_page_refresh
from core.db_router import _is_write_sql
from core.page_cache import PAGE_CACHE_TABLE, invalidate_anonymous_page_cache
from core.views import anonymous_home_sections
from courses.models import RegistrationCampaign
from courses.tests import test_signed_in_shared_cache_family as shared_family_tests
from courses.views.family_primary_action import REGISTER, REGISTERED
from courses.views.registration_panel import (
    FLASH_ACK_COOKIE,
    FLASH_CONFIRMED,
    SESSION_FLASH,
    flash_entry,
)

_FAMILY_BUILD_TABLES = ("courses_project", "courses_sharedmodule", "courses_projectsubmission")


def _family_build_queries(queries) -> list[str]:
    return [
        query["sql"]
        for query in queries
        if PAGE_CACHE_TABLE not in query["sql"]
        and "student_id" not in query["sql"]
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

    def test_homepage_is_prewarmed_and_renewed_in_place(self) -> None:
        self.client.logout()
        public_page_refresh.refresh_once()
        before = self.client.get("/")
        self.assertEqual(before.headers.get("X-Page-Cache"), "HIT")
        key = page_cache.lookup_key(before.wsgi_request)
        backend = page_cache._backend()
        original_time = backend.get(key)["stored_at"]

        def render_with_existing_entry():
            self.assertEqual(backend.get(key)["stored_at"], original_time)
            return anonymous_home_sections()

        with patch("core.views.anonymous_home_sections", side_effect=render_with_existing_entry):
            renewed = public_page_refresh.refresh_once(force=True)

        self.assertEqual(renewed.pages_failed, 0)
        after = self.client.get("/")
        self.assertEqual(after.headers.get("X-Page-Cache"), "HIT")
        self.assertGreater(backend.get(key)["stored_at"], original_time)
        self.assertEqual(after.content, before.content)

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
                # The first visit builds the learner's own shared value (the
                # refresher only warms the public half); the repeat builds no
                # public half of its own.
                self.assertEqual(self.client.get(self.path).status_code, 200)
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
        # One build per family, plus the homepage and /courses entries.
        self.assertEqual(build.call_count, result.entries - 2)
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
        # The learner's registrations come from the shared value: no
        # registration row is read on a warm render.
        self.assertEqual(reads, [], reads)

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

    def test_a_pending_registration_flash_shows_once_without_a_session_write(self) -> None:
        """The redirect after a confirm link shows its flash once and writes nothing.

        Popping the flash was the remaining ``dbp_n=2`` on signed-in family
        GETs on prod (an ``UPDATE django_session`` plus the pin's WAL
        position, intake 61a4d1af).  The page now marks the flash seen in a
        cookie instead of saving the session.
        """

        campaign = RegistrationCampaign.objects.get(slug="shared-family")

        def leave_a_flash() -> None:
            session = self.client.session
            session[SESSION_FLASH] = {str(campaign.pk): flash_entry(FLASH_CONFIRMED)}
            session.save()

        self.assertEqual(self._writes_on_warm_get(self.visitor, before=leave_a_flash), [])
        self.assertIn(FLASH_ACK_COOKIE, self.client.cookies)
        # The flash is still stored, but it was shown: the next visit has none.
        self.assertIn(str(campaign.pk), self.client.session.get(SESSION_FLASH, {}))
        again = self.client.get(self.path)
        self.assertEqual(again.context["registration_flash"], "")
        self.assertEqual(self._writes_on_warm_get(self.visitor), [])

    def test_the_flash_reaches_the_page_on_its_first_get(self) -> None:
        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        self.client.force_login(self.visitor)
        session = self.client.session
        session[SESSION_FLASH] = {str(campaign.pk): flash_entry(FLASH_CONFIRMED)}
        session.save()
        first = self.client.get(self.path)
        self.assertEqual(first.context["registration_flash"], FLASH_CONFIRMED)
        self.assertEqual(self.client.get(self.path).context["registration_flash"], "")
        # A new flash (a second confirm) has a new id, so it shows again.
        session = self.client.session
        session[SESSION_FLASH] = {str(campaign.pk): flash_entry(FLASH_CONFIRMED)}
        session.save()
        self.assertEqual(self.client.get(self.path).context["registration_flash"], FLASH_CONFIRMED)

    def test_a_legacy_session_flash_is_still_consumed(self) -> None:
        """A flash stored before the ack cookie (a plain string) pops as before."""

        campaign = RegistrationCampaign.objects.get(slug="shared-family")
        self.client.force_login(self.visitor)
        session = self.client.session
        session[SESSION_FLASH] = {str(campaign.pk): FLASH_CONFIRMED}
        session.save()
        self.assertEqual(self.client.get(self.path).context["registration_flash"], FLASH_CONFIRMED)
        self.assertNotIn(str(campaign.pk), self.client.session.get(SESSION_FLASH, {}))


class RefresherBootTests(SimpleTestCase):
    """The production worker starts the site's one refresher; web replicas do not (e232976d)."""

    PRODUCTION = {"DJANGO_SETTINGS_MODULE": "website.settings.production"}
    WORKER = {"DJANGO_SETTINGS_MODULE": "website.settings.worker"}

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

    def test_worker_runs_the_refresher_at_low_priority_by_default(self) -> None:
        command = page_refresh_process.refresh_command("worker", self.WORKER)
        self.assertIsNotNone(command)
        assert command is not None
        self.assertEqual(command[1:3], ["manage.py", "refresh_public_pages"])
        self.assertIn("--nice", command)
        self.assertIn("refresh_public_pages", get_commands())
        # It renders pages exactly as the web does: production settings.
        env = page_refresh_process.child_environment(self.WORKER)
        self.assertEqual(env["DJANGO_SETTINGS_MODULE"], "website.settings.production")

    def test_production_web_boot_does_not_start_one(self) -> None:
        config = self._config()
        with patch.dict(os.environ, self.PRODUCTION):
            os.environ.pop("PAGE_CACHE_REFRESH", None)
            self.assertIsNone(config._public_page_refresh_command())
        self.assertIsNone(page_refresh_process.refresh_command("web", self.PRODUCTION))

    def test_web_can_still_be_chosen(self) -> None:
        config = self._config()
        with patch.dict(os.environ, {**self.PRODUCTION, "PAGE_CACHE_REFRESH": "web"}):
            self.assertIsNotNone(config._public_page_refresh_command())
        self.assertIsNone(
            page_refresh_process.refresh_command(
                "worker", {**self.WORKER, "PAGE_CACHE_REFRESH": "web"}
            )
        )

    def test_other_boots_and_the_switch_skip_it(self) -> None:
        for environ in (
            {"DJANGO_SETTINGS_MODULE": "website.settings.test"},
            {**self.WORKER, "PAGE_CACHE_REFRESH": "false"},
            {**self.WORKER, "PAGE_CACHE_REFRESH": "off"},
        ):
            with self.subTest(environ=environ):
                self.assertIsNone(page_refresh_process.refresh_command("worker", environ))
        # A worker container never takes the web's role and vice versa.
        self.assertIsNone(page_refresh_process.refresh_command("web", self.WORKER))
        self.assertIsNone(page_refresh_process.refresh_command("worker", self.PRODUCTION))

    def test_a_refresher_that_exits_is_started_again(self) -> None:
        runs: list[dict] = []
        sleeps: list[float] = []
        environments = iter([None, {"VERSION": "v1"}, {"VERSION": "v1"}, {"VERSION": "v1"}])

        def run(command, **kwargs):
            runs.append(kwargs)
            if len(runs) == 2:
                raise OSError("boom")
            return subprocess.CompletedProcess(command, 1)

        with self.assertLogs("test.refresh", level="INFO") as logs:
            page_refresh_process.supervise(
                ["refresh"],
                process="worker",
                logger=logging.getLogger("test.refresh"),
                environment=lambda: next(environments),
                run=run,
                sleep=sleeps.append,
                keep_going=lambda: len(runs) < 3,
            )
        # It waited once for a web environment, then ran three times.
        self.assertEqual(len(runs), 3)
        self.assertEqual(sleeps, [page_refresh_process.RESTART_SECONDS] * 4)
        self.assertEqual(runs[0]["env"], {"VERSION": "v1"})
        self.assertEqual(len([x for x in logs.output if "refresh_waiting process=worker" in x]), 1)
        starts = [line for line in logs.output if "refresh_start process=worker" in line]
        self.assertEqual(len(starts), 3)

    def test_worker_renders_with_the_web_environment_of_its_fingerprint(self) -> None:
        """Release identity, cutover and hosts come from the web boot, not the worker's env."""

        store: dict[str, str] = {}

        class FakeRedis:
            def set(self, key, value, ex=None):
                self.ex = ex
                store[key] = value

            def get(self, key):
                return store.get(key)

        def factory(environ):
            return FakeRedis() if environ.get("CACHE_REDIS_URL") else None

        web = {
            **self.PRODUCTION,
            "CACHE_REDIS_URL": "redis://website-redis:6379/0",
            "DEPLOY_EXPECTED_DATABASE": "website",
            "VERSION": "20261210-000000-aaaaaaa",
            "SOURCE_SHA": "a" * 40,
            "IMAGE_DIGEST": "sha256:" + "b" * 64,
            "DTC_APEX_CUTOVER": "true",
            "DJANGO_ALLOWED_HOSTS": "datatalks.club,origin.example",
            "SECRET_KEY": "never-published",
        }
        worker = {
            **self.WORKER,
            "CACHE_REDIS_URL": "redis://website-redis:6379/0",
            "DEPLOY_EXPECTED_DATABASE": "website",
            "VERSION": "20261203-000000-ccccccc",
            "SOURCE_SHA": "c" * 40,
            "DJANGO_ALLOWED_HOSTS": "origin.example",
            "SECRET_KEY": "worker-secret",
        }

        def worker_env(fingerprint: str, environ: dict = worker):
            return page_refresh_process.worker_environment(
                environ, compute_fingerprint=lambda: fingerprint, client_factory=factory
            )

        # Nothing published yet: the worker waits.
        self.assertIsNone(worker_env("f1"))
        # The worker never publishes; a production web boot does.
        self.assertFalse(
            page_refresh_process.publish_web_environment("f1", worker, client_factory=factory)
        )
        self.assertTrue(
            page_refresh_process.publish_web_environment("f1", web, client_factory=factory)
        )
        self.assertNotIn("never-published", "".join(store.values()))

        env = worker_env("f1")
        assert env is not None
        self.assertEqual(env["DJANGO_SETTINGS_MODULE"], "website.settings.production")
        self.assertEqual(env["VERSION"], web["VERSION"])
        self.assertEqual(env["SOURCE_SHA"], web["SOURCE_SHA"])
        self.assertEqual(env["IMAGE_DIGEST"], web["IMAGE_DIGEST"])
        self.assertEqual(env["DTC_APEX_CUTOVER"], "true")
        self.assertEqual(env["DJANGO_ALLOWED_HOSTS"], web["DJANGO_ALLOWED_HOSTS"])
        self.assertEqual(env["DTC_RENDER_FINGERPRINT"], "f1")
        self.assertEqual(env["SECRET_KEY"], "worker-secret")
        # Another fingerprint (other templates) or database renders nothing.
        self.assertIsNone(worker_env("f2"))
        self.assertIsNone(worker_env("f1", {**worker, "DEPLOY_EXPECTED_DATABASE": "website_dev"}))

    def test_web_boot_publishes_its_render_environment(self) -> None:
        config = self._config()
        with (
            patch.dict(os.environ, self.PRODUCTION),
            patch("core.render_fingerprint.compute", return_value="fp1"),
            patch.object(page_refresh_process, "publish_web_environment") as publish,
        ):
            os.environ.pop("DTC_RENDER_FINGERPRINT", None)
            config.on_starting(None)
            os.environ.pop("DTC_RENDER_FINGERPRINT", None)
        publish.assert_called_once_with("fp1")

    def test_jobs_worker_starts_the_refresher_on_every_boot(self) -> None:
        """A restarted worker container starts it again with ``jobs_worker``."""

        from core.management.commands.jobs_worker import Command

        with (
            patch.object(page_refresh_process, "start") as start,
            patch("core.management.commands.jobs_worker.touch_worker_heartbeat"),
            patch("core.management.commands.jobs_worker.dispatch_due_schedules"),
            patch("core.management.commands.jobs_worker.call_command"),
            patch("core.management.commands.jobs_worker.close_old_connections"),
            patch("core.management.commands.jobs_worker.time.sleep", side_effect=SystemExit(0)),
        ):
            with self.assertRaises(SystemExit):
                Command().handle(check=False)
        start.assert_called_once()
        self.assertEqual(start.call_args.args, ("worker",))
