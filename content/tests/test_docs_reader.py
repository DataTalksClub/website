from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from community_base.content_sync.models import ContentSource as EngineContentSource
from community_base.knowledge_base import sync as knowledge_base_sync
from community_base.knowledge_base.models import SECTION_DOCS, KnowledgeBasePage
from community_base.knowledge_base.sync import KnowledgeBaseSyncError
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings
from django.utils.html import escape as html_escape

from content.docs_presentation import (
    docs_body_without_primary_heading,
    docs_curriculum,
    docs_home_areas,
    docs_home_course_groups,
    docs_meta_description,
    docs_meta_title,
)
from content.docs_reader import (
    DOCS_ENGINE_SOURCE_SLUG,
    DOCS_ROOT_PATH,
    DOCS_SOURCE_REVISION,
    docs_asset_path,
    docs_assets,
    docs_breadcrumbs,
    docs_navigation_tree,
    docs_page,
    docs_pages,
    docs_parent,
    docs_sequential_navigation,
)
from content.docs_rendering import _prepare_markdown, render_docs_markdown


def stored_html(page: Mapping[str, Any] | None) -> str:
    """The HTML the sync rendered, which the page stores and the route serves.

    Documentation bodies are rendered once, when the sync writes the page, so
    what a reader is served is what the row holds rather than a fresh render.
    """

    assert page is not None
    return str(page["body_html"])


def _clear_docs_caches() -> None:
    """Forget the read model's per-state caches after writing rows directly."""

    from test_support.cache_clearing import clear_all_read_caches

    clear_all_read_caches()
    from content.docs_presentation import _cached_hub

    _cached_hub.cache_clear()


class DocsReadModelTests(TestCase):
    def test_the_published_documentation_is_complete_and_addressable(self) -> None:
        pages = docs_pages()
        self.assertTrue(pages)
        self.assertEqual(docs_navigation_tree().root.public_path, DOCS_ROOT_PATH)
        # Which revision the pages came from is the ingest's business, checked
        # when the reviewed file is imported. What matters here is that every
        # published page has its own address.
        self.assertEqual(
            len({page["public_path"] for page in pages}),
            len(pages),
        )
        page = docs_page("/docs/courses/ai-dev-tools-zoomcamp/getting-started/")
        if page is None:
            self.fail("getting-started page is missing")
        self.assertEqual(page["parent_path"], "/docs/courses/ai-dev-tools-zoomcamp/")

    def test_docs_home_and_detail_emit_source_content_and_canonicals(self) -> None:
        home = self.client.get("/docs")
        self.assertEqual(home.status_code, 200)
        self.assertNotIn("Location", home.headers)
        self.assertContains(home, '<link rel="canonical" href="https://datatalks.club/docs">')
        self.assertContains(home, '<meta property="og:url" content="https://datatalks.club/docs">')
        self.assertContains(home, "DataTalks.Club Docs")
        self.assertContains(home, "/docs/courses/")

        detail_path = "/docs/courses/ai-dev-tools-zoomcamp/getting-started"
        detail = self.client.get(detail_path)
        self.assertEqual(detail.status_code, 200)
        self.assertContains(
            detail,
            f'<link rel="canonical" href="https://datatalks.club{detail_path}">',
        )
        self.assertContains(detail, "For the cross-course onboarding")
        self.assertContains(detail, 'id="getting-started"')
        self.assertContains(detail, 'id="star-the-github-repository"')
        self.assertContains(detail, 'href="/docs/courses/zoomcamp-logistics/joining"')
        self.assertNotContains(detail, "3f23e006ffdaa498bbc69697408853b6f5eb37dc")
        self.assertNotContains(detail, "Search documentation on GitHub")

    def test_docs_stamp_and_chrome_share_one_cache_read(self) -> None:
        from unittest.mock import patch

        from django.core.cache import caches

        from content.docs_reader import _DOCS_STAMP_CACHE
        from core.navigation import _NAVIGATION_CACHE
        from core.site_settings import _ANNOUNCEMENT_CACHE

        path = "/docs/courses/ai-dev-tools-zoomcamp/getting-started"
        self.assertEqual(self.client.get(path).status_code, 200)
        for cache in (_DOCS_STAMP_CACHE, _NAVIGATION_CACHE, _ANNOUNCEMENT_CACHE):
            cache.clear()
        backend = caches["default"]
        with patch.object(backend, "get_many", wraps=backend.get_many) as cache_read:
            response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        cache_read.assert_called_once()
        keys = cache_read.call_args.args[0]
        self.assertIn("sttl:docs-sync-stamp:generation", keys)
        self.assertIn("sttl:site-announcement:generation", keys)
        self.assertIn("sttl:site-primary-navigation:generation", keys)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_docs_reuses_the_body_and_still_renders_the_signed_in_shell(self) -> None:
        from django.contrib.auth import get_user_model

        from content import review_views
        from content.templatetags.docs_fragments import _FRAGMENTS
        from core.page_cache import KNOWLEDGE_BASE_FAMILY, invalidate_anonymous_page_cache

        path = "/docs/courses/ai-dev-tools-zoomcamp/getting-started"
        user = get_user_model().objects.create_user(
            username="docs-reader", email="docs-reader@example.invalid"
        )
        for clear in (review_views._cached_docs_detail.cache_clear, _FRAGMENTS.clear):
            clear()
            self.addCleanup(clear)
        with patch.object(
            review_views, "_read_docs_detail", wraps=review_views._read_docs_detail
        ) as read:
            anonymous = self.client.get(path)
            self.client.force_login(user)
            with patch.object(_FRAGMENTS, "set", wraps=_FRAGMENTS.set) as write_fragment:
                signed_in = self.client.get(path)
            read.assert_called_once_with(f"{path}/")
            write_fragment.assert_not_called()
            invalidate_anonymous_page_cache(family=KNOWLEDGE_BASE_FAMILY)
            self.assertContains(self.client.get(path), 'id="getting-started"')
            self.assertEqual(read.call_count, 2)
        self.assertContains(anonymous, 'id="getting-started"')
        self.assertContains(signed_in, 'id="getting-started"')
        self.assertNotContains(anonymous, 'data-authenticated="true"')
        self.assertContains(signed_in, 'data-authenticated="true"')

    def test_docs_shared_stamp_changes_after_a_page_write(self) -> None:
        from content.docs_reader import _DOCS_STAMP_CACHE, docs_sync_stamp

        stamp = docs_sync_stamp()
        _DOCS_STAMP_CACHE.clear()
        with self.assertNumQueries(0):
            self.assertEqual(docs_sync_stamp(), stamp)

        page = KnowledgeBasePage.objects.filter(section=SECTION_DOCS, source__is_enabled=True)
        page = page.latest("updated_at")
        with self.captureOnCommitCallbacks(execute=True):
            page.save()
        self.assertNotEqual(docs_sync_stamp(), stamp)

    def test_docs_titles_disambiguate_same_named_pages_across_course_families(self) -> None:
        # F3: every course family publishes its own "Getting Started" page, so the
        # plain page title alone is not a unique <title> -- the immediate parent
        # must distinguish them.
        aidt_getting_started = docs_page("/docs/courses/ai-dev-tools-zoomcamp/getting-started/")
        ml_getting_started = docs_page("/docs/courses/ml-zoomcamp/getting-started/")
        self.assertIsNotNone(aidt_getting_started)
        self.assertIsNotNone(ml_getting_started)
        assert aidt_getting_started is not None
        assert ml_getting_started is not None
        aidt_title = docs_meta_title(aidt_getting_started)
        ml_title = docs_meta_title(ml_getting_started)
        self.assertNotEqual(aidt_title, ml_title)
        self.assertIn("Getting Started", aidt_title)
        self.assertIn("Getting Started", ml_title)
        self.assertIn("·", aidt_title)
        self.assertIn("·", ml_title)
        self.assertIn("AI Dev Tools Zoomcamp", aidt_title)
        self.assertIn("Machine Learning Zoomcamp", ml_title)

        aidt_response = self.client.get("/docs/courses/ai-dev-tools-zoomcamp/getting-started")
        ml_response = self.client.get("/docs/courses/ml-zoomcamp/getting-started")
        self.assertContains(aidt_response, html_escape(aidt_title))
        self.assertContains(ml_response, html_escape(ml_title))

        # Top-level pages carry no ambiguous sibling, so they keep the plain form.
        general = docs_page("/docs/general/")
        self.assertIsNotNone(general)
        assert general is not None
        self.assertEqual(docs_meta_title(general), "General — DataTalks.Club Documentation")

    def test_docs_pages_without_a_source_description_get_a_real_derived_one(self) -> None:
        # F4: most pages carry no source `description` (88 of 106 in the real synced
        # corpus), so the fallback used to be the identical generic sentence on all
        # of them. It must instead be derived from that page's own first paragraph.
        # Every page in this reference fixture carries a source description, so the
        # "no description" branch is exercised directly against the derivation
        # function rather than against a real route.
        undescribed_document = {"description": ""}
        rendered_body = (
            "<p>How the DataTalks.Club community works and how our free courses run: "
            "guidelines, Slack, course logistics, setup guides and activity formats "
            "for everyone who joins, well past the usual meta description length so "
            "truncation is exercised too.</p>"
        )
        description = docs_meta_description(undescribed_document, rendered_body)
        self.assertNotEqual(description, "DataTalks.Club documentation.")
        self.assertTrue(description)
        self.assertLessEqual(len(description), 161)  # 160 chars plus a trailing ellipsis
        self.assertTrue(rendered_body.startswith(f"<p>{description.removesuffix('…')}"))

        # A body with no real paragraph at all still gets a safe, real default.
        self.assertEqual(
            docs_meta_description(undescribed_document, ""), "DataTalks.Club documentation."
        )

        # A page with a source description keeps it verbatim, body notwithstanding.
        described = next(page for page in docs_pages() if page.get("description"))
        self.assertEqual(
            docs_meta_description(described, "<p>irrelevant</p>"),
            described["description"],
        )

        # And the real route for such a page renders that same derived value.
        general = docs_page("/docs/general/")
        self.assertIsNotNone(general)
        assert general is not None
        rendered = stored_html(general)
        _heading_id, rendered_body = docs_body_without_primary_heading(rendered)
        expected = docs_meta_description(general, rendered_body)
        response = self.client.get(str(general["public_path"]).rstrip("/"))
        self.assertContains(
            response,
            f'<meta name="description" content="{html_escape(expected)}">',
        )

    def test_tree_is_complete_and_its_siblings_keep_the_source_order(self) -> None:
        pages = docs_pages()
        tree = docs_navigation_tree()
        self.assertEqual(tree.root.public_path, DOCS_ROOT_PATH)
        # The hierarchy is the shared app's stored parent links, so it does not
        # depend on the order the pages are read back in: every published page
        # is in the tree exactly once.
        self.assertEqual(
            sorted(item.public_path for item in tree.preorder),
            sorted(page["public_path"] for page in pages),
        )
        self.assertEqual(len(tree.preorder), len(pages))
        for item in tree.preorder:
            expected = sorted(
                item.children,
                key=lambda child: (
                    int(child.page.get("nav_order") or 0),
                    child.title.casefold(),
                    child.public_path,
                ),
            )
            self.assertEqual(list(item.children), expected)

    def test_a_published_page_outside_the_root_is_refused_not_half_shown(self) -> None:
        """A second root is a broken corpus, and the read model says so."""

        self.addCleanup(_clear_docs_caches)
        stray = KnowledgeBasePage.objects.filter(section=SECTION_DOCS).exclude(
            public_path=DOCS_ROOT_PATH
        )[0]
        KnowledgeBasePage.objects.filter(pk=stray.pk).update(parent=None)
        _clear_docs_caches()

        with self.assertRaisesRegex(ImproperlyConfigured, r"Docs navigation orphan: [^\n]{1,160}$"):
            docs_navigation_tree()

    def test_the_stored_hierarchy_refuses_a_parent_the_corpus_does_not_hold(self) -> None:
        """The parent link is the package's, and it is resolved, not guessed."""

        source = EngineContentSource.objects.get(slug=DOCS_ENGINE_SOURCE_SLUG)
        with self.assertRaises(KnowledgeBaseSyncError):
            knowledge_base_sync.upsert_page(
                source,
                section=SECTION_DOCS,
                slug="courses/not-a-page/child",
                title="Child",
                parent_slug="courses/not-a-page",
                public_path="/docs/courses/not-a-page/child/",
                commit_sha="0" * 40,
                source_path="courses/not-a-page/child.md",
                checksum="0" * 64,
            )

    def test_landing_groups_come_from_the_source_hierarchy(self) -> None:
        tree = docs_navigation_tree()
        families, support = docs_home_course_groups(tree)
        areas = docs_home_areas(tree)

        self.assertEqual([item.title for item in areas], ["General", "Activities"])
        self.assertTrue(families)
        courses = tree.by_path["/docs/courses/"]
        self.assertEqual(
            sorted(item.public_path for item in (*families, *support)),
            sorted(item.public_path for item in courses.children),
        )
        # What the hub *draws* from these groups -- which of them become
        # illustrated cards, which become rows, and how much of the corpus that
        # puts one click away -- is the hub's own contract, in
        # `content/tests/test_docs_pages.py`.  The bound this test used to assert
        # (fewer than thirty links on the landing page) was the defect that
        # redesign removed: the hub reached 21 of 105 pages.

    def test_every_document_remains_reachable_by_hierarchical_drill_down(self) -> None:
        tree = docs_navigation_tree()
        home_destinations = {item.public_path for item in tree.root.children}
        for item in tree.documents:
            current = item
            while current.page.get("parent_path") not in (None, DOCS_ROOT_PATH):
                current = tree.by_path[str(current.page["parent_path"])]
            with self.subTest(public_path=item.public_path):
                self.assertIn(current.public_path, home_destinations)

    def test_root_only_corpus_has_explicit_empty_state_without_empty_nav(self) -> None:
        # The hub reads the database, so the corpus is emptied down to its root
        # page the way a first sync would leave it rather than by patching.
        self.addCleanup(_clear_docs_caches)
        KnowledgeBasePage.objects.filter(section=SECTION_DOCS).exclude(
            public_path=DOCS_ROOT_PATH
        ).delete()
        _clear_docs_caches()

        response = self.client.get(DOCS_ROOT_PATH.rstrip("/"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "DataTalks.Club Docs")
        self.assertContains(response, "No documentation sections are available yet.")
        self.assertNotContains(response, 'aria-label="Documentation sections"')

    def test_detail_context_uses_parent_and_depth_first_previous_next(self) -> None:
        tree = docs_navigation_tree()
        first = tree.documents[0]
        middle = tree.documents[len(tree.documents) // 2]
        last = tree.documents[-1]
        for index, item in enumerate((first, middle, last)):
            page = dict(item.page)
            previous, following = docs_sequential_navigation(page)
            with self.subTest(public_path=item.public_path):
                self.assertEqual(
                    previous and previous["public_path"],
                    None
                    if index == 0
                    else tree.documents[tree.documents.index(item) - 1].public_path,
                )
                self.assertEqual(
                    following and following["public_path"],
                    None
                    if item is last
                    else tree.documents[tree.documents.index(item) + 1].public_path,
                )
                response = self.client.get(item.public_path.rstrip("/"))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["docs_parent"], docs_parent(page))
                self.assertEqual(response.context["docs_previous"], previous)
                self.assertEqual(response.context["docs_next"], following)

    def test_detail_marks_current_once_in_the_rail_and_not_in_the_trail(self) -> None:
        path = "/docs/courses/ai-dev-tools-zoomcamp/getting-started"
        response = self.client.get(path)
        html = response.content.decode("utf-8").split("</head>", 1)[1]
        breadcrumb = html.split('aria-label="Breadcrumb"', 1)[1].split("</nav>", 1)[0]
        rail = html.split('id="docs-rail"', 1)[1].split("</nav>", 1)[0]
        # The trail stops at the parent; the h1 below names the page.
        self.assertEqual(breadcrumb.count('aria-current="page"'), 0)
        self.assertEqual(rail.count('aria-current="page"'), 1)
        self.assertIn(f'href="{path}"', rail)

    def test_public_docs_do_not_render_repository_utility_actions(self) -> None:
        for path in (DOCS_ROOT_PATH, "/docs/general/guidelines/ai-usage/"):
            page = docs_page(path)
            if page is None:
                self.fail(f"published Docs page is missing: {path}")
            response = self.client.get(path.rstrip("/"))
            self.assertNotContains(response, "Search documentation on GitHub")
            self.assertNotContains(response, DOCS_SOURCE_REVISION)

    def test_curriculum_presentation_preserves_the_source_learning_flow(self) -> None:
        page = docs_page("/docs/courses/ml-zoomcamp/curriculum/")
        self.assertIsNotNone(page)
        rendered = stored_html(page)
        heading_id, body = docs_body_without_primary_heading(rendered)
        curriculum = docs_curriculum(body)
        self.assertEqual(heading_id, "curriculum")
        self.assertIsNotNone(curriculum)
        assert curriculum is not None
        self.assertEqual(curriculum.items[0].marker, "01")
        self.assertEqual(curriculum.items[6].marker, "07")
        self.assertEqual(curriculum.items[-1].marker, "Project")
        self.assertIn("Module 1: Introduction", curriculum.items[0].title_html)
        self.assertEqual(curriculum.items[0].title_text, "Module 1: Introduction")
        self.assertEqual(
            curriculum.items[0].destination,
            "https://github.com/DataTalksClub/machine-learning-zoomcamp/tree/main/01-intro",
        )
        self.assertIsNone(curriculum.items[6].destination)
        self.assertIn("Setup, basic Python", curriculum.items[0].details_html)
        self.assertIn('id="learning-philosophy"', curriculum.remainder_html)

        response = self.client.get(str((page or {})["public_path"]).rstrip("/"))
        self.assertContains(
            response,
            'href="https://github.com/DataTalksClub/machine-learning-zoomcamp/tree/main/01-intro"',
            count=1,
        )
        for anchor in ("curriculum", "modules", "learning-philosophy", "pace", "cohort-changes"):
            self.assertContains(response, f'id="{anchor}"', count=1)

    def test_curriculum_item_with_a_nested_link_never_wraps_in_an_outer_anchor(self) -> None:
        """A details list that links out on its own -- for example the Data
        Engineering Zoomcamp curriculum's Final Project module, which points
        readers to its own project page -- must never sit inside the card's
        outer ``<a>``. HTML forbids a nested anchor; a browser reparents the
        inner one, splitting one module into several visual boxes.
        """
        source = (
            "# Curriculum\n\n"
            "## Modules\n\n"
            "[Module 1: Containerization]"
            "(https://github.com/DataTalksClub/data-engineering-zoomcamp/tree/main/01-docker-terraform)\n\n"
            "- Docker and Postgres.\n\n"
            "[Final Project](https://github.com/DataTalksClub/data-engineering-zoomcamp/tree/main/projects)\n\n"
            "- Three weeks at the end of the cohort.\n"
            "- See the [Project page](/docs/courses/data-engineering-zoomcamp/project/).\n\n"
            "## Cohort changes\n\n"
            "Notes.\n"
        )
        rendered, _headings = render_docs_markdown(source)
        _heading_id, body = docs_body_without_primary_heading(rendered)
        curriculum = docs_curriculum(body)
        self.assertIsNotNone(curriculum)
        assert curriculum is not None
        self.assertEqual(len(curriculum.items), 2)
        module, final_project = curriculum.items
        self.assertEqual(
            module.destination,
            "https://github.com/DataTalksClub/data-engineering-zoomcamp/tree/main/01-docker-terraform",
        )
        # The nested link inside the details forces this item to render as a
        # static (non-anchor) card, but the inline link itself stays intact.
        self.assertIsNone(final_project.destination)
        self.assertNotIn("<a", final_project.title_html)
        self.assertIn(
            'href="/docs/courses/data-engineering-zoomcamp/project/"', final_project.details_html
        )

    def test_route_alias_unknown_search_and_query_behavior_remain_bounded(self) -> None:
        alias = self.client.get("/docs/", query_params={"source": "test"})
        self.assertEqual(alias.status_code, 301)
        self.assertEqual(alias.headers["Location"], "/docs?source=test")
        self.assertEqual(self.client.get("/docs/search").status_code, 404)
        self.assertEqual(self.client.get("/docs/not-a-projected-page/").status_code, 404)
        queried = self.client.get("/docs", query_params={"q": "unchanged"})
        self.assertEqual(queried.status_code, 200)
        self.assertContains(queried, '<link rel="canonical" href="https://datatalks.club/docs">')

    def test_every_projected_page_is_a_no_slash_public_page(self) -> None:
        for page in docs_pages():
            public_path = str(page["public_path"]).rstrip("/")
            with self.subTest(public_path=public_path):
                response = self.client.get(public_path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response,
                    f'<link rel="canonical" href="https://datatalks.club{public_path}">',
                )

    def test_navigation_breadcrumbs_follow_source_hierarchy(self) -> None:
        page = docs_page("/docs/general/guidelines/ai-usage/")
        self.assertIsNotNone(page)
        breadcrumbs = docs_breadcrumbs(page or {})
        self.assertEqual(
            [(item["title"], item["public_path"]) for item in breadcrumbs],
            [
                ("Documentation", "/docs/"),
                ("General", "/docs/general/"),
                ("Community Guidelines", "/docs/general/guidelines/"),
            ],
        )

    def test_markdown_renderer_rewrites_liquid_and_sanitizes_html(self) -> None:
        html, headings = render_docs_markdown(
            "# One heading\n\n"
            "## One heading\n\n"
            "[guide]({{ '/courses/ml-zoomcamp/' | relative_url }})\n\n"
            "<script>alert('no')</script><a href=\"javascript:alert(1)\">bad</a>"
        )
        self.assertEqual([item["id"] for item in headings], ["one-heading", "one-heading-1"])
        self.assertIn('href="/docs/courses/ml-zoomcamp/"', html)
        self.assertNotIn("<script", html.lower())
        self.assertNotIn("javascript:", html.lower())
        self.assertNotRegex(html, re.compile(r"on\w+\s*=", re.IGNORECASE))

    def test_render_time_link_allowlist_preserves_fragments_and_external_links(self) -> None:
        source = (
            "[events](/events.html?utm_source=docs#upcoming) "
            "[events](https://datatalks.club/events.html?utm_source=docs#upcoming) "
            "[empty](/events.html?#) "
            "[podcast](/podcast.html#episodes) "
            "[podcast](https://datatalks.club/podcast.html?season=3#latest) "
            "[books](/books.html?sort=recent) "
            "[books](https://datatalks.club/books.html#archive) "
            "[slack](/slack.html?source=docs#join) "
            "[guidelines](https://datatalks.club/slack/guidelines.html#rules) "
            "[newsletter](/newsletter.html?utm_source=docs#weekly) "
            "[newsletter](https://datatalks.club/newsletter.html#weekly) "
            "[Luma](https://luma.com/dtc-events) "
            "[channel](https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA)"
        )
        prepared = _prepare_markdown(source)
        self.assertEqual(
            prepared,
            (
                "[events](/events?utm_source=docs#upcoming) "
                "[events](/events?utm_source=docs#upcoming) "
                "[empty](/events?#) "
                "[podcast](/podcast#episodes) "
                "[podcast](/podcast?season=3#latest) "
                "[books](/books?sort=recent) "
                "[books](/books#archive) "
                "[slack](/slack?source=docs#join) "
                "[guidelines](/slack#rules) "
                "newsletter newsletter "
                "[our events page](/events) "
                "[channel](/slack)"
            ),
        )
        self.assertNotIn("newsletter.html", prepared)
        self.assertNotIn("luma.com", prepared)

    def test_community_workspace_slack_links_rewrite_to_the_slack_hub(self) -> None:
        """Workspace deep links become plain ``/slack``; their query and fragment are dropped."""

        source = (
            "[channel](https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA) "
            "[thread](https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA/thread_ts=161?x=1#p1) "
            "[workspace root](https://app.slack.com/client/T01ATQK62F8) "
            "[archive]"
            "(https://datatalks-club.slack.com/archives/C06L1RTF10F/p1690?src=docs#anchor) "
            "[any archive path](https://datatalks-club.slack.com/C06L1RTF10F)"
        )
        prepared = _prepare_markdown(source)
        self.assertEqual(
            prepared,
            (
                "[channel](/slack) "
                "[thread](/slack) "
                "[workspace root](/slack) "
                "[archive](/slack) "
                "[any archive path](/slack)"
            ),
        )

    def test_absolute_canonical_slack_links_normalize_with_query_and_fragment(self) -> None:
        prepared = _prepare_markdown(
            "[community](https://datatalks.club/slack) "
            "[tagged](https://datatalks.club/slack?utm_source=docs#join) "
            "[relative stays relative](/slack?utm_source=docs#join)"
        )
        self.assertEqual(
            prepared,
            (
                "[community](/slack) "
                "[tagged](/slack?utm_source=docs#join) "
                "[relative stays relative](/slack?utm_source=docs#join)"
            ),
        )

    def test_non_community_slack_links_stay_byte_for_byte(self) -> None:
        source = (
            "[how to join a channel](https://slack.com/help/articles/205239967-Join-a-channel) "
            "[threads](https://slack.com/help/articles/115000769927-Use-threads-"
            "to-organize-discussions-) "
            "[another workspace](https://app.slack.com/client/T0OTHERTEAM/C0288NJ5XSA) "
            "[another workspace archives]"
            "(https://another-community.slack.com/archives/C06L1RTF10F) "
            "[docs about slack]({{ '/general/slack/' | relative_url }}) "
            "[plain docs link](https://datatalks.club/docs/general/slack/)"
        )
        prepared = _prepare_markdown(source)
        self.assertEqual(
            prepared,
            (
                "[how to join a channel](https://slack.com/help/articles/205239967-Join-a-channel) "
                "[threads](https://slack.com/help/articles/115000769927-Use-threads-"
                "to-organize-discussions-) "
                "[another workspace](https://app.slack.com/client/T0OTHERTEAM/C0288NJ5XSA) "
                "[another workspace archives]"
                "(https://another-community.slack.com/archives/C06L1RTF10F) "
                "[docs about slack](/docs/general/slack/) "
                "[plain docs link](https://datatalks.club/docs/general/slack/)"
            ),
        )

    def test_link_rewrites_do_not_touch_markdown_outside_intended_spans(self) -> None:
        source = (
            "Literal /events.html and https://datatalks.club/slack.html stay unchanged.\n\n"
            "`[events](/events.html)` and `[Luma](https://luma.com/dtc-events)` stay unchanged.\n\n"
            "[external](https://example.com/events.html) and "
            "[other host](https://www.datatalks.club/events.html) stay unchanged.\n\n"
            "Literal https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA and "
            "https://datatalks-club.slack.com/archives/C06L1RTF10F stay unchanged.\n\n"
            "`[channel](https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA)` stays unchanged.\n\n"
            "```\n[channel](https://app.slack.com/client/T01ATQK62F8/C0288NJ5XSA)\n```"
        )
        self.assertEqual(_prepare_markdown(source), source)

    def test_rendered_activity_pages_use_canonical_hubs_and_targeted_events_cta(self) -> None:
        expected_hubs = {
            "/docs/activities/": ("/events",),
            "/docs/activities/podcast/": ("/podcast", "/events"),
            "/docs/activities/webinars/": ("/events",),
            "/docs/activities/workshops/": ("/events",),
            "/docs/activities/book-of-the-week/": ("/books", "/slack"),
        }
        for public_path, destinations in expected_hubs.items():
            with self.subTest(public_path=public_path):
                page = docs_page(public_path)
                self.assertIsNotNone(page)
                rendered = stored_html(page)
                for destination in destinations:
                    self.assertIn(f'href="{destination}', rendered)
                self.assertNotRegex(
                    rendered,
                    r'href="(?:https://datatalks\.club)?/(?:events|podcast|books)\.html',
                )
        activities = stored_html(docs_page("/docs/activities/"))
        self.assertIn('href="/events"', activities)
        self.assertNotIn("luma.com", activities.lower())
        self.assertNotIn(">Luma<", activities)
        workshops = stored_html(docs_page("/docs/activities/workshops/"))
        self.assertIn("via Luma", workshops)

    def test_all_affected_docs_pages_apply_slack_and_newsletter_exceptions(self) -> None:
        newsletter_pages = {
            "/docs/courses/llm-zoomcamp/resources/": "DataTalks.Club newsletter",
            "/docs/courses/ml-zoomcamp/resources/": "DataTalks.Club Newsletter",
            "/docs/courses/zoomcamp-logistics/email/": "DataTalks.Club newsletter",
        }
        for public_path, heading_copy in newsletter_pages.items():
            with self.subTest(public_path=public_path):
                page = docs_page(public_path)
                self.assertIsNotNone(page)
                rendered = stored_html(page)
                self.assertIn(heading_copy, rendered)
                self.assertNotRegex(rendered, r'href="[^" ]*newsletter\.html')
        ml_resources = stored_html(docs_page("/docs/courses/ml-zoomcamp/resources/"))
        self.assertIn('href="https://datatalksclub.github.io/newsletter/', ml_resources)

        for page in docs_pages():
            if not re.search(r"/slack(?:/guidelines)?\.html", str(page["body"])):
                continue
            with self.subTest(public_path=page["public_path"]):
                rendered = stored_html(page)
                self.assertNotRegex(
                    rendered,
                    r'href="(?:https://datatalks\.club)?/slack(?:/guidelines)?\.html',
                )
                self.assertIn('href="/slack', rendered)

    def test_every_workspace_link_on_the_sixteen_affected_pages_renders_as_slack(self) -> None:
        """The 32 distinct workspace URLs (72 occurrences) all land on the canonical hub."""

        workspace_destination = re.compile(
            r"\]\(\s*(?:<)?https://(?:app\.slack\.com|datatalks-club\.slack\.com)/"
        )
        affected = 0
        for page in docs_pages():
            rendered = stored_html(page)
            with self.subTest(public_path=page["public_path"]):
                self.assertNotRegex(rendered, r'href="[^"]*app\.slack\.com')
                self.assertNotRegex(rendered, r'href="[^"]*datatalks-club\.slack\.com')
            if workspace_destination.search(str(page["body"])):
                affected += 1
                with self.subTest(affected=page["public_path"]):
                    self.assertIn('href="/slack"', rendered)
        self.assertGreater(affected, 0)

    def test_absolute_canonical_slack_destinations_render_root_relative(self) -> None:
        canonical_absolute = re.compile(r"\]\(\s*(?:<)?https://datatalks\.club/slack(?![\w./-])")
        affected = [page for page in docs_pages() if canonical_absolute.search(str(page["body"]))]
        self.assertGreater(len(affected), 0)
        for page in affected:
            with self.subTest(public_path=page["public_path"]):
                rendered = stored_html(page)
                self.assertNotRegex(rendered, r'href="https://(?:www\.)?datatalks\.club/slack[?"]')
                self.assertIn('href="/slack"', rendered)

    def test_slack_product_documentation_citations_stay_external(self) -> None:
        help_destination = re.compile(r"\]\(\s*(?:<)?(https://slack\.com/help/[^\s)>]+)")
        citations: dict[str, set[str]] = {}
        for page in docs_pages():
            for match in help_destination.finditer(str(page["body"])):
                citations.setdefault(page["public_path"], set()).add(match.group(1))
        self.assertGreater(len(citations), 0)
        for public_path, urls in citations.items():
            with self.subTest(public_path=public_path):
                rendered = stored_html(docs_page(public_path))
                for url in urls:
                    self.assertIn(f'href="{url}"', rendered)

    def test_rendering_leaves_every_stored_body_unchanged(self) -> None:
        """Rendering is a read. A renderer that edited its source would drift."""

        before = {page["public_path"]: (page["body"], page["body_sha256"]) for page in docs_pages()}

        for page in docs_pages():
            render_docs_markdown(str(page["body"]))

        after = {page["public_path"]: (page["body"], page["body_sha256"]) for page in docs_pages()}
        self.assertEqual(after, before)
        for body, digest in after.values():
            self.assertEqual(hashlib.sha256(body.encode("utf-8")).hexdigest(), digest)

    def test_legacy_theme_assets_redirect_to_their_exact_archive_address(self) -> None:
        asset = "/docs/assets/css/just-the-docs-default.css"
        response = self.client.get(asset)

        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], f"https://datatalksclub.github.io{asset}")
        self.assertEqual(
            self.client.get("/docs/assets/css/not-an-archived-style.css").status_code, 404
        )

    def test_referenced_assets_are_served_only_from_the_pinned_allowlist(self) -> None:
        asset = docs_assets()[0]
        public_path = asset["public_path"]
        with patch.object(Path, "read_bytes") as read_bytes:
            response = self.client.get(public_path)
        read_bytes.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Content-Type"], asset["content_type"])
        payload = b"".join(response.streaming_content)  # type: ignore[attr-defined]
        self.assertEqual(len(payload), asset["size"])
        self.assertEqual(response.headers["Cache-Control"], "public, max-age=86400")
        resolved = docs_asset_path(public_path.removeprefix("/docs/assets/"))
        if resolved is None:
            self.fail("published asset did not resolve")
        self.assertEqual(resolved[1], asset["content_type"])

        for path in (
            "/docs/assets/images/not-referenced.png",
            "/docs/assets/../docs_assets",
            "/docs/assets/images/brand-assets/../../../../content/docs_reader.py",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)
