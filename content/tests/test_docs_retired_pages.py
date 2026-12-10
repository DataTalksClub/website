"""Retired documentation pages answer with one permanent hop to their successor.

The Course Management Platform guide in DataTalksClub/docs was merged into the
Zoomcamp Logistics pages; its eight old ``/docs/`` addresses keep working.
"""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase

from content.legacy_redirects import DOCS_RETIRED_PAGES, docs_retired_target

RETIRED = {
    "/docs/courses/course-management-platform/": "/docs/courses/zoomcamp-logistics/",
    "/docs/courses/course-management-platform/homework/": (
        "/docs/courses/zoomcamp-logistics/homework/#how-to-submit"
    ),
    "/docs/courses/course-management-platform/projects/": (
        "/docs/courses/zoomcamp-logistics/project/#how-to-submit"
    ),
    "/docs/courses/course-management-platform/peer-review/": (
        "/docs/courses/zoomcamp-logistics/peer-review/#how-to-review"
    ),
    "/docs/courses/course-management-platform/leaderboard/": (
        "/docs/courses/zoomcamp-logistics/leaderboard/#where-to-find-it"
    ),
    "/docs/courses/course-management-platform/dashboard/": (
        "/docs/courses/zoomcamp-logistics/leaderboard/#cohort-dashboard"
    ),
    "/docs/courses/course-management-platform/learning-in-public/": (
        "/docs/courses/zoomcamp-logistics/learning-in-public/"
    ),
    "/docs/courses/course-management-platform/contributing/": ("/docs/courses/zoomcamp-logistics/"),
}


class DocsRetiredPageTests(SimpleTestCase):
    def test_the_table_holds_exactly_the_eight_retired_platform_pages(self) -> None:
        self.assertEqual(len(DOCS_RETIRED_PAGES), 8)
        for path, target in RETIRED.items():
            self.assertEqual(docs_retired_target(path.removeprefix("/docs/")), target)

    def test_a_retired_page_redirects_once_and_permanently(self) -> None:
        with mock.patch("content.review_views.published_docs_page", return_value=None):
            for path, target in RETIRED.items():
                response = self.client.get(path)
                self.assertEqual(response.status_code, 301, path)
                self.assertEqual(response["Location"], target, path)
                self.assertIsNone(docs_retired_target(target.split("#")[0].removeprefix("/docs/")))
