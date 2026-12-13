"""Cohort pages stay ``noindex``; family, module and lesson pages stay indexable.

Pure unit cover for ``core.robots`` (intake 2e866577): the decision is a pure
function of route names and request/response marks, so this module is
``SimpleTestCase`` on purpose — the fast owner-behaviour gate runs it with no
test-DB setup.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase

from core.robots import (
    COHORT_ROBOTS_VALUE,
    is_cohort_route,
    keeps_noindex,
    mark_cohort_page,
    request_is_cohort_page,
)


def _match(url_name: str | None, namespace: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(url_name=url_name, namespace=namespace)


class CohortRouteTests(SimpleTestCase):
    def test_cohort_named_routes_are_cohort_pages(self) -> None:
        for url_name in (
            "cohort_homework",
            "cohort_project",
            "cohort_leaderboard",
            "cohort_dashboard",
            "cohort_stats",
        ):
            with self.subTest(url_name=url_name):
                self.assertTrue(is_cohort_route(_match(url_name)))

    def test_family_and_shared_routes_are_not_cohort_pages(self) -> None:
        # The bare two-segment ``cohort`` route also serves shared modules, so
        # the name alone does not qualify it: only the view's mark does.
        for url_name in (
            "cohort",
            "course_family",
            "course_list",
            "module",
            "lesson",
            "home",
            None,
            "",
        ):
            with self.subTest(url_name=url_name):
                self.assertFalse(is_cohort_route(_match(url_name)))

    def test_namespaced_routes_are_never_cohort_pages(self) -> None:
        self.assertFalse(is_cohort_route(_match("cohort_homework", namespace="studio")))

    def test_a_missing_match_is_not_a_cohort_page(self) -> None:
        self.assertFalse(is_cohort_route(None))


class CohortMarkTests(SimpleTestCase):
    def test_marked_request_and_response_keep_noindex(self) -> None:
        request, response = Mock(), Mock()
        mark_cohort_page(request, response)
        self.assertTrue(request_is_cohort_page(request))
        self.assertTrue(keeps_noindex(request, response))

    def test_marking_only_the_request_keeps_noindex(self) -> None:
        request = Mock()
        mark_cohort_page(request)
        self.assertTrue(request_is_cohort_page(request))
        self.assertTrue(keeps_noindex(request, Mock()))

    def test_an_unmarked_family_request_does_not_keep_noindex(self) -> None:
        request = SimpleNamespace(resolver_match=_match("course_family"))
        response = SimpleNamespace()
        self.assertFalse(request_is_cohort_page(request))
        self.assertFalse(keeps_noindex(request, response, _match("course_family")))

    def test_the_cohort_robots_value_passes_links_but_blocks_indexing(self) -> None:
        self.assertIn("noindex", COHORT_ROBOTS_VALUE)
        self.assertIn("follow", COHORT_ROBOTS_VALUE)
        self.assertNotIn("nofollow", COHORT_ROBOTS_VALUE)
