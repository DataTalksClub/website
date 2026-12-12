"""The inactive routing change for ``courses.datatalks.club`` keeps CMP's other work reachable."""

import contextlib
import re
from collections.abc import Sequence
from io import StringIO
from unittest import mock

import yaml
from django.test import TestCase, override_settings

from courses.models import Cohort, Course, RegistrationCampaign
from courses.services.courses_host_routing import (
    D25_EXCLUDED_COHORTS,
    CoursesHostRoutingError,
    render_traefik_config,
)
from scripts import render_courses_host_routing as render_script

CMP = "https-0-cmp-web-2567@docker"
SITE = "website-web@docker"


def render(
    *,
    cohort_slugs: Sequence[str] = ("de-zoomcamp-2026", "llm-zoomcamp-2026"),
    family_slugs: Sequence[str] = ("de-zoomcamp", "llm-zoomcamp"),
    campaign_slugs: Sequence[str] = ("de-zoomcamp",),
) -> str:
    return render_traefik_config(
        cohort_slugs=cohort_slugs,
        family_slugs=family_slugs,
        campaign_slugs=campaign_slugs,
        cmp_service=CMP,
        website_service=SITE,
    )


def regex_of(config: dict, router: str) -> re.Pattern[str]:
    rule = config["http"]["routers"][router]["rule"]
    match = re.search(r"PathRegexp\(`(.+?)`\)", rule)
    assert match is not None, router
    return re.compile(match.group(1))


class RoutingFileTests(TestCase):
    def setUp(self) -> None:
        self.config = yaml.safe_load(render())

    def test_the_d25_cohorts_are_pinned_to_cmp_above_everything_else(self) -> None:
        routers = self.config["http"]["routers"]
        pin = routers["courses-d25-stay-on-cmp"]
        self.assertEqual(pin["service"], CMP)
        self.assertGreater(
            pin["priority"], max(r["priority"] for k, r in routers.items() if r is not pin)
        )
        pattern = regex_of(self.config, "courses-d25-stay-on-cmp")
        for slug in D25_EXCLUDED_COHORTS:
            for path in (f"/{slug}", f"/{slug}/", f"/{slug}/homework/hw1?x=1".split("?")[0]):
                self.assertTrue(pattern.match(path), path)
        self.assertFalse(pattern.match("/ai-hero-2025-extra/x"))

    def test_only_listed_pages_go_to_the_site_and_everything_else_stays_on_cmp(self) -> None:
        pattern = regex_of(self.config, "courses-migrated-to-website")
        for path in (
            "/de-zoomcamp-2026/leaderboard",
            "/de-zoomcamp-2026/homework/hw1",
            "/de-zoomcamp/2026/dashboard",
            "/register/de-zoomcamp/",
            "/wrapped/2025/",
            "/wrapped/2025/42/",
        ):
            self.assertTrue(pattern.match(path), path)
        for path in (
            "/api/courses/x/homeworks/",
            "/accounts/google/login/callback/",
            "/admin/",
            "/register/confirm/abc123/",
            "/register/resend-confirmation/",
            "/register/other-campaign/",
            "/ai-hero-2025/leaderboard",
            "/ai-buildcamp-3/homework/hw1",
            "/unknown-course/leaderboard",
            "/de-zoomcamp-2026x/leaderboard",
        ):
            self.assertFalse(pattern.match(path), path)

    def test_the_root_goes_to_the_apex_catalogue_for_reads_only_keeping_the_query(self) -> None:
        router = self.config["http"]["routers"]["courses-root-to-apex"]
        self.assertIn("Method(`GET`)", router["rule"])
        self.assertNotIn("POST", router["rule"])
        middleware = self.config["http"]["middlewares"]["courses-root-to-apex-catalogue"]
        redirect = middleware["redirectRegex"]
        self.assertTrue(redirect["permanent"])
        for url, expected in {
            "https://courses.datatalks.club/": "https://datatalks.club/courses",
            "https://courses.datatalks.club/?utm_source=x": "https://datatalks.club/courses?utm_source=x",
        }.items():
            match = re.match(redirect["regex"], url)
            assert match is not None, url
            self.assertEqual(
                redirect["replacement"].replace("${1}", match.group(1) or ""), expected
            )
        self.assertIsNone(re.match(redirect["regex"], "https://courses.datatalks.club/api/"))

    def test_the_mailed_settings_footer_goes_to_the_apex_settings(self) -> None:
        routers = self.config["http"]["routers"]
        router = routers["courses-accounts-settings-to-apex"]
        self.assertEqual(router["service"], "noop@internal")
        self.assertEqual(router["middlewares"], ["courses-accounts-settings-to-apex"])
        self.assertLess(router["priority"], routers["courses-root-to-apex"]["priority"])
        self.assertGreater(router["priority"], routers["courses-migrated-to-website"]["priority"])
        pattern = regex_of(self.config, "courses-accounts-settings-to-apex")
        for path in (
            "/accounts/settings",
            "/accounts/settings/",
            "/accounts/settings/toggle/",
        ):
            self.assertTrue(pattern.match(path), path)
        for path in (
            "/accounts/",
            "/accounts/google/login/callback/",
            "/api/",
            "/",
        ):
            self.assertFalse(pattern.match(path), path)
        middleware = self.config["http"]["middlewares"]["courses-accounts-settings-to-apex"]
        redirect = middleware["redirectRegex"]
        self.assertTrue(redirect["permanent"])
        for url, expected in {
            "https://courses.datatalks.club/accounts/settings/": (
                "https://datatalks.club/accounts/settings/"
            ),
            "https://courses.datatalks.club/accounts/settings": (
                "https://datatalks.club/accounts/settings"
            ),
            "https://courses.datatalks.club/accounts/settings/toggle/?next=/": (
                "https://datatalks.club/accounts/settings/toggle/?next=/"
            ),
        }.items():
            match = re.match(redirect["regex"], url)
            assert match is not None, url
            self.assertEqual(
                redirect["replacement"]
                .replace("${1}", match.group(1) or "")
                .replace("${2}", match.group(2) or ""),
                expected,
            )
        self.assertIsNone(re.match(redirect["regex"], "https://courses.datatalks.club/accounts/"))

    def test_a_d25_slug_can_never_be_routed_to_the_site(self) -> None:
        for kind in ("cohort_slugs", "family_slugs"):
            with self.subTest(kind=kind), self.assertRaises(CoursesHostRoutingError):
                render(**{kind: ["ai-hero-2025"]})

    def test_confirmation_paths_and_an_empty_allowlist_are_refused(self) -> None:
        with self.assertRaises(CoursesHostRoutingError):
            render(campaign_slugs=["confirm"])
        with self.assertRaises(CoursesHostRoutingError):
            render(cohort_slugs=[], family_slugs=[], campaign_slugs=[])
        with self.assertRaises(CoursesHostRoutingError):
            render(cohort_slugs=["Bad Slug"])

    def test_removing_the_file_is_the_rollback_so_nothing_else_is_referenced(self) -> None:
        text = render()
        self.assertIn("ROLLBACK = delete the file", text)
        self.assertEqual(set(self.config), {"http"})
        self.assertEqual(set(self.config["http"]), {"middlewares", "routers"})


class RenderCommandTests(TestCase):
    def test_the_command_reads_slugs_and_never_lists_a_d25_cohort(self) -> None:
        Cohort.objects.create(title="DE 2026", slug="de-zoomcamp-2026", visible=True)
        Cohort.objects.create(title="Hero", slug="ai-hero-2025", visible=True)
        ai_family = Course.objects.create(
            title="AI Dev Tools", slug="ai-dev-tools-zoomcamp", visible=True
        )
        Cohort.objects.create(
            course=ai_family,
            identifier="2025",
            year=2025,
            title="AI Dev Tools 2025",
            slug="ai-dev-tools-zoomcamp-2025",
            visible=True,
        )
        Cohort.objects.create(
            course=ai_family,
            identifier="2026",
            year=2026,
            title="AI Dev Tools 2026",
            slug="ai-dev-tools-zoomcamp-2026",
            visible=False,
        )
        RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="DE",
            current_course=Cohort.objects.get(slug="de-zoomcamp-2026"),
        )
        RegistrationCampaign.objects.create(slug="waitlist-only", title="Waitlist only")
        RegistrationCampaign.objects.create(
            slug="closed-campaign",
            title="Closed",
            is_active=False,
            current_course=Cohort.objects.get(slug="de-zoomcamp-2026"),
        )
        RegistrationCampaign.objects.create(
            slug="hero-stays",
            title="Hero",
            current_course=Cohort.objects.get(slug="ai-hero-2025"),
        )
        out = StringIO()
        with contextlib.redirect_stdout(out):
            # configure_target would re-point settings; the test database is already selected.
            with mock.patch("scripts.render_courses_host_routing.configure_target"):
                render_script.main(["--database", "x.sqlite3", "--website-service", SITE])

        config = yaml.safe_load(out.getvalue())
        pattern = regex_of(config, "courses-migrated-to-website")
        self.assertTrue(pattern.match("/de-zoomcamp-2026/leaderboard"))
        self.assertFalse(pattern.match("/ai-hero-2025/leaderboard"))
        self.assertTrue(pattern.match("/ai-dev-tools-2025/leaderboard"))
        self.assertTrue(pattern.match("/ai-dev-tools/2025/homework/hw1"))
        self.assertFalse(pattern.match("/ai-dev-tools-2026/leaderboard"))
        self.assertTrue(pattern.match("/register/de-zoomcamp/"))
        self.assertTrue(pattern.match("/register/waitlist-only/"))
        self.assertFalse(pattern.match("/register/closed-campaign/"))
        self.assertFalse(pattern.match("/register/hero-stays/"))


class LegacyHostMiddlewareTests(TestCase):
    HOST = "courses.datatalks.club"

    def routing_settings(self, enabled: bool) -> override_settings:
        return override_settings(
            ALLOWED_HOSTS=["courses.datatalks.club", "testserver"],
            CMP_BASE_URL="https://courses.datatalks.club",
            ACCOUNT_CANONICAL_ORIGIN="https://datatalks.club",
            LEGACY_COURSES_HOST_ROUTING_ENABLED=enabled,
        )

    def test_it_is_inert_by_default(self) -> None:
        with self.routing_settings(False):
            response = self.client.get("/", HTTP_HOST=self.HOST)
        self.assertNotEqual(response.status_code, 301)

    def test_enabled_it_sends_the_root_read_to_the_apex_catalogue_with_its_query(self) -> None:
        with self.routing_settings(True):
            response = self.client.get("/?utm_source=x", HTTP_HOST=self.HOST)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response.headers["Location"], "https://datatalks.club/courses?utm_source=x"
        )

    def test_enabled_it_leaves_other_hosts_other_paths_and_writes_alone(self) -> None:
        with self.routing_settings(True):
            self.assertNotEqual(self.client.get("/").status_code, 301)
            self.assertNotEqual(self.client.get("/api/", HTTP_HOST=self.HOST).status_code, 301)
            self.assertNotEqual(self.client.post("/", HTTP_HOST=self.HOST).status_code, 301)
