"""Routing contracts for the retired courses hostname."""

import re
from contextlib import redirect_stdout
from io import StringIO
from unittest import mock
from urllib.parse import urlsplit

import yaml
from django.test import SimpleTestCase, TestCase, override_settings

from courses.models import Cohort, Course, RegistrationCampaign
from courses.services.cmp_content_import import SKIPPED_COHORTS
from courses.services.courses_host_routing import (
    CoursesHostRoutingError,
    render_traefik_config,
)
from scripts import render_courses_host_routing as render_script

HOST = "courses.datatalks.club"
APEX = "https://datatalks.club"
LOOKUP = "/_retired-courses"


def render() -> str:
    return render_traefik_config(
        cohort_slugs=["de-zoomcamp-2027", *SKIPPED_COHORTS],
        family_slugs=["de-zoomcamp"],
        campaign_slugs=["de-zoomcamp", "confirm"],
    )


def destination(config: dict, url: str) -> str | None:
    """Apply the rendered middleware in router order, as Traefik does."""
    parsed = urlsplit(url)
    assert parsed.hostname is not None
    rule = f"Host(`{parsed.hostname.rstrip('.')}`)"
    for router in config["http"]["routers"].values():
        if parsed.scheme not in router["entryPoints"] or router["rule"] != rule:
            continue
        for middleware in router["middlewares"]:
            redirect = config["http"]["middlewares"][middleware]["redirectRegex"]
            match = re.fullmatch(redirect["regex"], url)
            if match:
                replacement = re.sub(r"\$\{(\d+)\}", r"\\g<\1>", redirect["replacement"])
                return match.expand(replacement)
    return None


class RoutingFileTests(SimpleTestCase):
    def test_proxy_redirects_are_host_scoped_permanent_and_have_no_backend(self) -> None:
        config = yaml.safe_load(render())
        for router in config["http"]["routers"].values():
            self.assertEqual(router["service"], "noop@internal")
            self.assertGreater(router["priority"], 110)
        for middleware in config["http"]["middlewares"].values():
            self.assertTrue(middleware["redirectRegex"]["permanent"])
        self.assertIsNone(destination(config, f"https://dev.{HOST}/"))
        self.assertIsNone(destination(config, APEX + "/"))

    def test_proxy_redirect_table(self) -> None:
        config = yaml.safe_load(render())
        self.assertEqual(
            destination(config, f"http://{HOST}/register/de-zoomcamp/?src=a%2Fb"),
            f"https://{HOST}/register/de-zoomcamp/?src=a%2Fb",
        )
        self.assertEqual(destination(config, f"http://{HOST.upper()}:80/"), f"https://{HOST}/")
        self.assertEqual(destination(config, f"https://{HOST.upper()}:443/"), APEX + "/courses")
        self.assertEqual(destination(config, f"https://{HOST}./"), APEX + "/courses")
        for path, target in {
            "/?src=x": "/courses?src=x",
            "/de-zoomcamp-2027/": LOOKUP + "/de-zoomcamp-2027/",
            "/de-zoomcamp-2027?src=x": LOOKUP + "/de-zoomcamp-2027?src=x",
            "/de-zoomcamp-2027/calendar.ics": LOOKUP + "/de-zoomcamp-2027/calendar.ics",
            "/de-zoomcamp/2027/homework/abc?x=y": LOOKUP + "/de-zoomcamp/2027/homework/abc?x=y",
            "/register/de-zoomcamp/": LOOKUP + "/register/de-zoomcamp/",
            "/register/confirm/invalid-example/": "/courses/register/confirm/invalid-example/",
            "/register/resend-confirmation": LOOKUP + "/register/resend-confirmation",
            "/register/fix-email/": LOOKUP + "/register/fix-email/",
            "/accounts/login/?next=%2Fcourses": "/accounts/login/?next=%2Fcourses",
            "/accounts/settings/timezone?x=y": "/accounts/settings/timezone/?x=y",
            "/accounts/settings/missing/": "/courses",
            "/accounts/unsubscribe/example-fixture/": "/unsubscribe/example-fixture",
            "/accounts/unsubscribe/no/": "/courses",
            "/accounts/removed/?sensitive=value": "/courses",
            "/api/health/": LOOKUP + "/api/health/",
            "/admin/": "/studio",
            "/admin/removed/": "/courses",
            "/certificates/old.pdf": LOOKUP + "/certificates/old.pdf",
            "/wrapped/2025/": LOOKUP + "/wrapped/2025/",
            "/removed/path/": "/courses",
            **{f"/{slug}/leaderboard": "/courses" for slug in SKIPPED_COHORTS},
        }.items():
            with self.subTest(path=path):
                self.assertEqual(destination(config, f"https://{HOST}{path}"), APEX + target)

    def test_empty_course_inventory_still_redirects_and_invalid_slugs_are_refused(self) -> None:
        config = yaml.safe_load(
            render_traefik_config(cohort_slugs=[], family_slugs=[], campaign_slugs=[])
        )
        self.assertEqual(destination(config, f"https://{HOST}/missing"), APEX + "/courses")
        with self.assertRaises(CoursesHostRoutingError):
            render_traefik_config(cohort_slugs=["Bad Slug"], family_slugs=[], campaign_slugs=[])


class RenderCommandTests(TestCase):
    def test_the_command_reads_visible_aliases_and_active_campaigns(self) -> None:
        family = Course.objects.create(
            title="AI Dev Tools", slug="ai-dev-tools-zoomcamp", visible=True
        )
        cohort = Cohort.objects.create(
            course=family,
            identifier="2025",
            year=2025,
            slug="ai-dev-tools-zoomcamp-2025",
            visible=True,
        )
        Cohort.objects.create(
            course=family, identifier="2026", slug="ai-dev-tools-zoomcamp-2026", visible=False
        )
        retired = Cohort.objects.create(title="Hero", slug="ai-hero-2025", visible=True)
        RegistrationCampaign.objects.create(slug="open", title="Open", current_course=cohort)
        RegistrationCampaign.objects.create(slug="waitlist-only", title="Waitlist only")
        RegistrationCampaign.objects.create(slug="closed", title="Closed", is_active=False)
        RegistrationCampaign.objects.create(slug="hero", title="Hero", current_course=retired)

        out = StringIO()
        with redirect_stdout(out), mock.patch.object(render_script, "configure_target"):
            render_script.main(["--database", "x.sqlite3"])

        config = yaml.safe_load(out.getvalue())
        for path in (
            "/ai-dev-tools-2025/leaderboard",
            "/ai-dev-tools/2025/homework/hw1",
            "/register/open/",
            "/register/waitlist-only/",
        ):
            self.assertEqual(destination(config, f"https://{HOST}{path}"), APEX + LOOKUP + path)
        for path in (
            "/ai-dev-tools-2026/leaderboard",
            "/ai-hero-2025/",
            "/register/closed/",
            "/register/hero/",
        ):
            self.assertEqual(destination(config, f"https://{HOST}{path}"), APEX + "/courses")


class ApexLookupTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        family = Course.objects.create(title="Data Engineering", slug="de-zoomcamp", visible=True)
        Cohort.objects.create(
            course=family, identifier="2027", slug="de-zoomcamp-2027", visible=True
        )

    def test_apex_reuses_course_aliases_and_resolves_native_api_paths(self) -> None:
        for path, expected in {
            "/de-zoomcamp-2027/": "/courses/de-zoomcamp",
            "/courses/de-zoomcamp-2027/": "/courses/de-zoomcamp",
            "/de-zoomcamp-2027/calendar.ics": "/courses/de-zoomcamp-2027/calendar.ics",
            "/de-zoomcamp/2027/leaderboard?src=x": "/courses/de-zoomcamp/2027/leaderboard?src=x",
            "/api/health/": "/api/health/",
            "/api/health/live": "/health/live",
        }.items():
            with self.subTest(path=path):
                self.assertRedirects(
                    self.client.get(LOOKUP + path), expected, 301, fetch_redirect_response=False
                )

    def test_apex_sends_missing_targets_to_catalogue_without_leaking_queries(self) -> None:
        for path in (
            "/api/removed/?secret=fixture",
            "/de-zoomcamp-2027/no-such-page/",
            "/de-zoomcamp/2027/homework/unknown",
            "/de-zoomcamp-2027/project/unknown",
            "/de-zoomcamp/2099/leaderboard",
            "/register/no-such-campaign/",
            "/wrapped/no-such-page/",
            "/register/resend-confirmation/",
            "/certificates/old.pdf",
            "/certificates/de-zoomcamp/%C2%B2/example.pdf",
            "/ai-hero-2025/leaderboard",
        ):
            with self.subTest(path=path):
                self.assertRedirects(
                    self.client.get(LOOKUP + path), "/courses", 301, fetch_redirect_response=False
                )

    def test_apex_preserves_the_method_on_existing_course_alias_posts(self) -> None:
        for path in ("/de-zoomcamp/2027/leaderboard", "/register/fix-email/"):
            with self.subTest(path=path):
                response = self.client.post(LOOKUP + path)
                self.assertEqual(response.status_code, 308)
                self.assertEqual(response.headers["Location"], "/courses" + path)

    @override_settings(
        ALLOWED_HOSTS=[HOST],
        CMP_BASE_URL=f"https://{HOST}",
        ACCOUNT_CANONICAL_ORIGIN=APEX,
        LEGACY_COURSES_HOST_ROUTING_ENABLED=True,
    )
    def test_existing_direct_legacy_host_root_redirect(self) -> None:
        response = self.client.get("/?src=x", HTTP_HOST=HOST)
        self.assertRedirects(response, APEX + "/courses?src=x", 301, fetch_redirect_response=False)
