"""Query budgets for the documentation hub and detail pages (speed/docs-pages-speed).

Prod live ``684f60b`` served ``GET /docs/<path:doc_path>`` to signed-in readers
at ``p50=1012 ms`` / ``p95=1566 ms`` (``db=196 ms / 3.25q``, ``cache=140 ms``,
``rnd=132 ms``) while the anonymous 24h baseline sat at ``p95=386 ms``. Each
render paid for, among others:

* two full-corpus scans per cold render (the state and the tree each read all
  ~105 bodies with their stored HTML, and the package hierarchy scanned them
  a third time through its own call),
* a full course-catalogue read on every hub render for a dozen-entry
  title-to-family drawing map,
* a full hub recomposition (subtree counts, one-line summaries) on every hub
  render, even though its inputs only move on a sync or a course change.

The fixes pinned here: one request-shared corpus scan serving both the state
and the tree (which now runs the package's own resolution over those rows
instead of scanning again), a request-memoized short-TTL slug map with
course-write invalidation, and a stamp/shape-keyed hub composition cache.
Counts are backend-independent (one ORM call is one query on SQLite and on
Postgres), so the budgets hold in CI and in production; wall-clock time is
measured from production logs, not asserted here.
"""

from __future__ import annotations

import re
from unittest import mock

from community_base.knowledge_base.models import SECTION_DOCS, KnowledgeBasePage
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from content import docs_presentation
from content.docs_reader import docs_navigation_tree
from content.tests.test_docs_reader import _clear_docs_caches
from core.home_content import course_catalog

DOCS_CORPUS_TABLE = "cb_knowledge_base_knowledgebasepage"


def _corpus_scans(ctx: CaptureQueriesContext) -> list[str]:
    """Full-corpus reads: the scan selects the stored bodies, the stamp does not."""

    return [
        query["sql"]
        for query in ctx
        if DOCS_CORPUS_TABLE in query["sql"] and "body_html" in query["sql"]
    ]


class DocsPageBudgetTests(TestCase):
    def _leaf_path(self) -> str:
        tree = docs_navigation_tree()
        return tree.documents[len(tree.documents) // 2].public_path.rstrip("/")

    def test_cold_home_scans_the_corpus_once(self) -> None:
        _clear_docs_caches()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/docs")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(_corpus_scans(ctx)),
            1,
            f"cold /docs scanned the corpus {len(_corpus_scans(ctx))}x",
        )

    def test_cold_detail_scans_the_corpus_once(self) -> None:
        _clear_docs_caches()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(self._leaf_path())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(_corpus_scans(ctx)),
            1,
            f"cold detail scanned the corpus {len(_corpus_scans(ctx))}x",
        )

    def test_cold_search_page_shares_one_scan_between_tree_and_state(self) -> None:
        # A `?q=` render reads both the tree (the page) and the state (the
        # search corpus): the request-memoized scan must serve both.
        _clear_docs_caches()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get("/docs", query_params={"q": "certificate"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(_corpus_scans(ctx)),
            1,
            f"cold search scanned the corpus {len(_corpus_scans(ctx))}x",
        )

    def test_warm_home_and_detail_stay_within_tight_budgets(self) -> None:
        leaf = self._leaf_path()
        _clear_docs_caches()
        self.assertEqual(self.client.get("/docs").status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get("/docs").status_code, 200)
        self.assertLessEqual(
            len(ctx), 2, f"warm /docs spent {len(ctx)}: {[q['sql'][:120] for q in ctx]}"
        )
        self.assertEqual(self.client.get(leaf).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(leaf).status_code, 200)
        self.assertLessEqual(
            len(ctx), 2, f"warm detail spent {len(ctx)}: {[q['sql'][:120] for q in ctx]}"
        )

    def test_signed_in_warm_renders_stay_within_budget(self) -> None:
        leaf = self._leaf_path()
        member = get_user_model().objects.create_user(
            username="docs-budget-member@example.invalid",
            email="docs-budget-member@example.invalid",
        )
        self.client.force_login(member)
        _clear_docs_caches()
        self.assertEqual(self.client.get("/docs").status_code, 200)
        self.assertEqual(self.client.get(leaf).status_code, 200)
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get("/docs").status_code, 200)
        # Session + account reads ride along; the docs work itself adds none.
        self.assertLessEqual(len(ctx), 4, f"signed-in warm /docs spent {len(ctx)}")
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(leaf).status_code, 200)
        self.assertLessEqual(len(ctx), 4, f"signed-in warm detail spent {len(ctx)}")

    def test_warm_hub_skips_the_catalogue_and_the_rebuild(self) -> None:
        _clear_docs_caches()
        self.assertEqual(self.client.get("/docs").status_code, 200)
        with (
            mock.patch(
                "core.home_content.course_catalog",
                wraps=course_catalog,
            ) as spy_catalog,
            mock.patch.object(
                docs_presentation, "_build_hub", wraps=docs_presentation._build_hub
            ) as spy_hub,
        ):
            self.assertEqual(self.client.get("/docs").status_code, 200)
        self.assertEqual(spy_catalog.call_count, 0)
        self.assertEqual(spy_hub.call_count, 0)

    def test_parent_cycle_is_still_refused(self) -> None:
        """The local tree build keeps the package's cycle refusal (same message)."""

        self.addCleanup(_clear_docs_caches)
        tree = docs_navigation_tree()
        self.assertTrue(tree.root.children)
        root_row = KnowledgeBasePage.objects.get(
            section=SECTION_DOCS, public_path=tree.root.public_path
        )
        child_row = KnowledgeBasePage.objects.filter(parent=root_row).first()
        self.assertIsNotNone(child_row)
        assert child_row is not None
        self.addCleanup(KnowledgeBasePage.objects.filter(pk=root_row.pk).update, parent_id=None)
        KnowledgeBasePage.objects.filter(pk=root_row.pk).update(parent_id=child_row.pk)
        _clear_docs_caches()
        with self.assertRaisesRegex(
            ImproperlyConfigured,
            f"Knowledge base hierarchy parent_cycle: "
            f"({re.escape(root_row.slug)}|{re.escape(child_row.slug)})",
        ):
            docs_navigation_tree()
