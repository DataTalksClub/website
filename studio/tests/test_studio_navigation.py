"""Regression tests for capability-driven Studio navigation (intake 4a32dad2).

Studio navigation reverses each capability's ``studio_route`` with no
arguments. A detail capability whose route needs a URL argument
(``events.series.detail`` -> ``studio:event-series-detail``) made every Studio
page 500 with NoReverseMatch.
"""

from __future__ import annotations

from django.test import SimpleTestCase, TestCase
from django.urls import NoReverseMatch, reverse

from accounts.studio_roles import ROLE_PERMISSIONS
from accounts.studio_test_support import authenticated_studio_client, make_studio_user
from core.models import AuditEvent
from management_auth.models import APIPrincipal
from management_registry import CAPABILITY_REGISTRY
from studio.views import (
    _COURSES_KEY,
    _NAVIGATION_EXCLUDED_CAPABILITIES,
    _NAVIGATION_LABELS,
    _is_navigation_capability,
)


class StudioNavigationRoutesTests(SimpleTestCase):
    def test_every_navigation_capability_route_reverses_without_arguments(self) -> None:
        checked = 0
        for capability in CAPABILITY_REGISTRY:
            if not _is_navigation_capability(capability):
                continue
            checked += 1
            with self.subTest(capability=capability.key, route=capability.studio.route):
                try:
                    reverse(capability.studio.route)
                except NoReverseMatch as error:
                    self.fail(
                        f"{capability.key} is shown in Studio navigation but "
                        f"{capability.studio.route} needs URL arguments ({error}); "
                        "add it to _NAVIGATION_EXCLUDED_CAPABILITIES"
                    )
        self.assertGreater(checked, 0)

    def test_event_series_detail_is_not_navigation(self) -> None:
        capability = CAPABILITY_REGISTRY.get("events.series.detail")
        assert capability is not None
        self.assertFalse(_is_navigation_capability(capability))

    def test_every_navigation_capability_has_a_written_label(self) -> None:
        # A capability without a label used to show its API description
        # ("Compare Dapier-reported Slack joins, ...") as the link text.
        navigable = {c.key for c in CAPABILITY_REGISTRY if _is_navigation_capability(c)}
        self.assertEqual(navigable, set(_NAVIGATION_LABELS) - {_COURSES_KEY})

    def test_exclusions_name_registered_capabilities(self) -> None:
        registered = {capability.key for capability in CAPABILITY_REGISTRY}
        self.assertEqual(set(), set(_NAVIGATION_EXCLUDED_CAPABILITIES) - registered)


class StudioPagesRenderWithFullNavigationTests(TestCase):
    def setUp(self) -> None:
        self.user = make_studio_user(
            username="studio-all-roles", roles=tuple(sorted(ROLE_PERMISSIONS))
        )
        self.client = authenticated_studio_client(self.user)

    def test_home_audit_list_and_audit_detail_render(self) -> None:
        event = AuditEvent.objects.create(
            actor_ref="user:fixture",
            action="tests.navigation.read",
            outcome=AuditEvent.Outcome.SUCCEEDED,
            target_type="fixture.record",
            request_id="request-4a32",
            correlation_id="correlation-4a32",
            changes={},
        )
        for url in (
            reverse("studio:home"),
            reverse("studio:audit-list"),
            reverse("studio:audit-detail", args=(event.pk,)),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                # The section list is on the home page; other pages link back to it.
                section = (
                    "studio:event-identity-list" if url == reverse("studio:home") else "studio:home"
                )
                self.assertContains(response, f'href="{reverse(section)}"')

    def test_every_home_link_opens_a_page(self) -> None:
        # The home listed JSON endpoints and a route that answers 400 without
        # an application id. The credentials page also needs an API principal.
        APIPrincipal.objects.create(
            kind=APIPrincipal.Kind.HUMAN,
            name="Studio all roles",
            identity_snapshot=f"user:{self.user.pk}",
            user=self.user,
        )
        home = self.client.get(reverse("studio:home"))
        for entry in home.context["studio_navigation"]:
            with self.subTest(entry=entry["key"]):
                response = self.client.get(reverse(entry["route"]))
                self.assertLess(response.status_code, 400)
                self.assertIn("text/html", response.headers["Content-Type"])
