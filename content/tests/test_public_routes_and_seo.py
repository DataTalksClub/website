from __future__ import annotations

import json
import re
from unittest import mock
from urllib.parse import urlsplit
from xml.etree import ElementTree

from django.test import TestCase, override_settings

from content import catalogue, wiki_reader
from content.docs_reader import docs_page, docs_pages
from content.public_routes import public_paths
from content.sitemap_contract import EXPECTED_SITEMAP_LOCATIONS
from courses.models import Course
from events.queries import published_event_records

from .pagination_support import catalogue_body

SITEMAP_NAMESPACE = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
#: The sitemap's only entries that are not pages: the Academy's public overview
#: PDFs (decision of 28 November 2026: citable by search).  A file has no head
#: for a canonical link, so it is checked as a public PDF instead.
ACADEMY_OVERVIEW_PDFS = frozenset(
    {
        "/academy/ai-engineering/overview.pdf",
        "/academy/ai-engineering/overview-de.pdf",
        "/academy/agentic-engineering/overview.pdf",
        "/academy/agentic-engineering/overview-de.pdf",
    }
)


class PublicRouteAndSeoTests(TestCase):
    maxDiff = None

    def test_removed_podcast_records_are_absent_from_the_published_catalogue(self) -> None:
        removed_slugs = {
            "_s12e08",
            "_theme-park-crowd-modeling-to-tesla-full-stack-data-engineering",
        }
        removed_aliases = {slug.removeprefix("_") for slug in removed_slugs}

        self.assertTrue(
            removed_slugs.isdisjoint({episode["slug"] for episode in catalogue.podcasts()})
        )
        # The editorial_route_migration singleton was a one-time fact about the
        # reviewed catalogue's redirect graph, read only from the now-retired
        # ContentDocument mechanism (see content/tests/
        # test_editorial_route_migration_contract.py for the full account);
        # nothing populates it since import_public_content.py was deleted, so
        # there is nothing left here to check it against.

        graph = catalogue.wiki_graph()
        removed_node_ids = {f"podcast:{alias}" for alias in removed_aliases}
        self.assertFalse(removed_node_ids.intersection({node["id"] for node in graph["nodes"]}))
        self.assertFalse(
            any(
                link["source"] in removed_node_ids or link["target"] in removed_node_ids
                for link in graph["links"]
            )
        )

        search_documents = catalogue.wiki_search()["docs"]
        self.assertFalse(
            any(
                alias in str(document.get(field, ""))
                for document in search_documents
                for alias in removed_aliases
                for field in ("episode_slug", "graph_id", "url", "related_terms")
            )
        )

    def test_docs_and_faq_roots_preserve_trailing_slash_contract(self) -> None:
        roots = (("/docs", "/docs/"), ("/faq", "/faq/"))
        query = "utm_source=oncall%2Btest&x=a%2Fb&blank="
        canonical_inventory = set(public_paths())

        for final_path, alias_path in roots:
            with self.subTest(final_path=final_path):
                self.assertIn(final_path, canonical_inventory)
                self.assertNotIn(alias_path, canonical_inventory)

                final = self.client.get(f"{final_path}?{query}", follow=False)
                self.assertEqual(final.status_code, 200)
                self.assertNotIn("Location", final.headers)
                self.assertEqual(final.headers["X-Robots-Tag"], "noindex, nofollow")
                self.assertContains(
                    final,
                    f'<link rel="canonical" href="https://datatalks.club{final_path}">',
                    count=1,
                )
                self.assertContains(
                    final,
                    f'<meta property="og:url" content="https://datatalks.club{final_path}">',
                    count=1,
                )
                self.assertNotRegex(
                    final.content.decode(), rf'href="https://datatalks.club{alias_path}(?:"|[?#])'
                )
                self.assertNotRegex(final.content.decode(), rf'href="{alias_path}(?:"|[?#])')
                self.assertEqual(self.client.head(final_path).status_code, 200)
                self.assertEqual(self.client.post(final_path).status_code, 405)

                alias = self.client.get(f"{alias_path}?{query}", follow=False)
                self.assertEqual(alias.status_code, 301)
                self.assertEqual(alias.headers["Location"], f"{final_path}?{query}")
                self.assertEqual(alias.headers["X-Robots-Tag"], "noindex, nofollow")
                head = self.client.head(f"{alias_path}?{query}", follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head.headers["Location"], f"{final_path}?{query}")
                self.assertEqual(self.client.post(alias_path).status_code, 405)

        faq_home = self.client.get("/courses/ai-dev-tools-zoomcamp/faq")
        match = re.search(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            faq_home.content.decode(),
            re.DOTALL,
        )
        if match is None:
            self.fail("Course FAQ home does not emit JSON-LD")
        graph = json.loads(match.group(1))["@graph"]
        breadcrumb = next(item for item in graph if item["@type"] == "BreadcrumbList")
        self.assertEqual(breadcrumb["itemListElement"][1]["item"], "https://datatalks.club/faq")
        self.assertEqual(
            [element["item"] for element in breadcrumb["itemListElement"]],
            [
                "https://datatalks.club/",
                "https://datatalks.club/faq",
                "https://datatalks.club/courses/ai-dev-tools-zoomcamp/faq",
            ],
        )

        faq_module = self.client.get("/courses/ai-dev-tools-zoomcamp/faq/synthetic-section-5")
        self.assertEqual(faq_module.status_code, 200)
        module_match = re.search(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            faq_module.content.decode(),
            re.DOTALL,
        )
        if module_match is None:
            self.fail("Course FAQ module does not emit JSON-LD")
        module_graph = json.loads(module_match.group(1))["@graph"]
        module_breadcrumb = next(item for item in module_graph if item["@type"] == "BreadcrumbList")
        self.assertEqual(
            [element["item"] for element in module_breadcrumb["itemListElement"]],
            [
                "https://datatalks.club/",
                "https://datatalks.club/faq",
                "https://datatalks.club/courses/ai-dev-tools-zoomcamp/faq",
                "https://datatalks.club/courses/ai-dev-tools-zoomcamp/faq/synthetic-section-5",
            ],
        )

        for section, root in (("docs", "/docs"), ("faq", "/faq")):
            with self.subTest(section=section):
                response = self.client.get(f"/sitemaps/{section}.xml")
                self.assertEqual(response.status_code, 200)
                document = ElementTree.fromstring(response.content)
                locations = [
                    node.text or "" for node in document.findall("s:url/s:loc", SITEMAP_NAMESPACE)
                ]
                self.assertEqual(locations.count(f"https://datatalks.club{root}"), 1)
                self.assertNotIn(f"https://datatalks.club{root}/", locations)

    def test_docs_sitemap_enumerates_every_synced_docs_page(self) -> None:
        """F1: the docs sitemap lists the whole published tree, not a fixed sample.

        A hand-picked pair of URLs drifts silently as pages are added, renamed
        or retired; the read model docs pages are synced from is the only
        source that cannot fall out of date with the tree it describes.
        """

        expected_paths = {str(page["public_path"]).rstrip("/") for page in docs_pages()}
        self.assertGreater(len(expected_paths), 2)

        response = self.client.get("/sitemaps/docs.xml")
        self.assertEqual(response.status_code, 200)
        document = ElementTree.fromstring(response.content)
        locations = {node.text or "" for node in document.findall("s:url/s:loc", SITEMAP_NAMESPACE)}
        self.assertEqual(locations, {f"https://datatalks.club{path}" for path in expected_paths})

    def test_faq_sitemap_enumerates_the_hub_every_home_and_every_module(self) -> None:
        """F2: the FAQ sitemap lists the hub, each course home and each module page.

        The read model the sitemap draws is the single source: a hand-picked
        pair of homes drifts as courses gain or lose FAQ documents.
        """

        from content.faq_data import faq_courses

        expected_paths = {"/faq"}
        for course in faq_courses():
            expected_paths.add(course["public_path"])
            expected_paths.update(section["path"] for section in course["sections"])
        self.assertGreater(len(expected_paths), 2)

        response = self.client.get("/sitemaps/faq.xml")
        self.assertEqual(response.status_code, 200)
        document = ElementTree.fromstring(response.content)
        locations = [node.text or "" for node in document.findall("s:url/s:loc", SITEMAP_NAMESPACE)]
        self.assertEqual(locations.count("https://datatalks.club/faq"), 1)
        self.assertNotIn("https://datatalks.club/faq/", locations)
        self.assertEqual(
            set(locations), {f"https://datatalks.club{path}" for path in expected_paths}
        )
        first_course = faq_courses()[0]
        self.assertIn(f"https://datatalks.club{first_course['public_path']}", set(locations))
        self.assertIn(
            f"https://datatalks.club{first_course['sections'][0]['path']}", set(locations)
        )

    def test_explicit_hub_redirects_are_permanent_one_hop_and_query_preserving(self) -> None:
        redirects = {
            "/articles.html": "/blog",
            "/blog/": "/blog",
            "/podcast.html": "/podcast",
            "/podcast/": "/podcast",
            "/books.html": "/books",
            "/books/": "/books",
            "/events.html": "/events",
            "/events/": "/events",
            "/courses/": "/courses",
            "/wiki/": "/wiki",
        }
        for source, target in redirects.items():
            with self.subTest(source=source):
                query = "x=%2F&x=&q=A+B&q=A%20B"
                response = self.client.get(f"{source}?{query}", follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], f"{target}?{query}")
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
                head = self.client.head(f"{source}?{query}", follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head.headers["Location"], f"{target}?{query}")
                self.assertEqual(self.client.post(source).status_code, 405)
                final = self.client.get(target, follow=False)
                self.assertEqual(final.status_code, 200)
                self.assertNotIn("Location", final.headers)

    def test_unknown_paths_are_unredirected_404s(self) -> None:
        response = self.client.get("/not-a-public-route", follow=False)
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("Location", response.headers)

    def test_podwiki_routes_permanently_redirect_to_wiki(self) -> None:
        cases = (
            ("/podwiki", "/wiki"),
            ("/podwiki/", "/wiki"),
            ("/podwiki/wiki/", "/wiki"),
            ("/podwiki/wiki/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/%77iki/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/course-wiki/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/special-pages/", "/wiki/special-pages"),
            ("/podwiki/special-pages/guides/", "/wiki/special-pages/guides"),
            ("/podwiki/special-pages/unknown/", "/wiki/special-pages"),
            ("/podwiki/graph/", "/wiki/graph"),
            ("/podwiki/graph.html", "/wiki/graph"),
            ("/podwiki/guides/", "/wiki/special-pages/guides"),
            ("/podwiki/guides-page/", "/wiki/special-pages/guides"),
            ("/podwiki/comparisons/", "/wiki/special-pages/comparisons"),
            ("/podwiki/comparisons-page/", "/wiki/special-pages/comparisons"),
            ("/podwiki/roadmaps-page/", "/wiki/special-pages/roadmaps"),
            ("/podwiki/how-tos/", "/wiki/special-pages/how-tos"),
            ("/podwiki/how-tos-page/", "/wiki/special-pages/how-tos"),
            ("/podwiki/guides/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/comparisons/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/roadmaps/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/how-tos/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/transitions/a-a-testing/", "/wiki/a-a-testing"),
            ("/podwiki/podcasts/synthetic-episode-one/", "/podcast/s20/e06-synthetic-episode-one"),
            ("/podwiki/people/synthetic-one/", "/people/synthetic-one.html"),
            ("/podwiki/books/synthetic-book-mixed/", "/books/synthetic-book-mixed.html"),
            ("/podwiki/search/", "/wiki"),
        )
        for source, target in cases:
            with self.subTest(source=source):
                response = self.client.get(f"{source}?q=1", follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], f"{target}?q=1")
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
                head = self.client.head(f"{source}?q=1", follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head.headers["Location"], f"{target}?q=1")
                self.assertEqual(self.client.post(source).status_code, 405)
                sensitive = self.client.get(f"{source}?preview_token=secret", follow=False)
                self.assertEqual(sensitive.status_code, 400)
                self.assertNotIn("Location", sensitive.headers)
                final = self.client.get(target, follow=False)
                self.assertEqual(final.status_code, 200)
                self.assertNotIn("Location", final.headers)

    def test_podwiki_retired_pages_without_equivalents_are_real_404s(self) -> None:
        """A retired ``/podwiki/*`` page with no equivalent is a real 404.

        The generic ``/wiki`` hub is a hub, not an equivalent, so it is never
        returned for a page the database does not publish -- the response stays
        honestly countable instead of falsely passing as parity.
        """

        for source in (
            "/podwiki/course-wiki/retired-course-page/",
            "/podwiki/wiki/retired-wiki-page/",
            "/podwiki/guides/retired-guide/",
            "/podwiki/podcasts/retired-episode/",
            "/podwiki/people/retired-person/",
            "/podwiki/books/retired-book/",
            "/podwiki/404.html",
            "/podwiki/skills/unlisted-skill/SKILL/",
        ):
            with self.subTest(source=source):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, f"{source}?q=1", follow=False)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn("Location", response.headers)
                self.assertEqual(self.client.post(source).status_code, 405)

    def test_podwiki_archive_only_pages_redirect_to_their_archive_page(self) -> None:
        """A page only the companion archive holds redirects to that archive page.

        The archive canonicalizes each such page to itself, so the redirect is
        one hop and never circular.  The archive host takes no query from this
        site, and a path the synced inventory does not name stays a real 404.
        """

        origin = "https://datatalksclub.github.io/podwiki"
        for source, target in (
            ("/podwiki/course-wiki/synthetic-archive-note/", "course-wiki/synthetic-archive-note/"),
            ("/podwiki/course-wiki/synthetic-archive-note", "course-wiki/synthetic-archive-note/"),
            ("/podwiki/skills/synthetic-skill/SKILL/", "skills/synthetic-skill/SKILL/"),
        ):
            with self.subTest(source=source):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, f"{source}?q=1", follow=False)
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], f"{origin}/{target}")
                self.assertEqual(self.client.post(source).status_code, 405)
                sensitive = self.client.get(f"{source}?preview_token=secret", follow=False)
                self.assertEqual(sensitive.status_code, 400)
        for unlisted in (
            "/podwiki/course-wiki/synthetic-archive-note/extra/",
            "/podwiki/skills/synthetic-skill/",
            "/podwiki/skills/synthetic-skill/OTHER/",
        ):
            with self.subTest(unlisted=unlisted):
                self.assertEqual(self.client.get(unlisted, follow=False).status_code, 404)

    def test_podwiki_archived_note_wins_over_a_same_slug_native_page(self) -> None:
        """The archived note is the exact article; a same-slug wiki page is another document."""

        listed = {
            "archive_origin": "https://datatalksclub.github.io/podwiki",
            "course_wiki": ["a-a-testing"],
            "pages": [],
        }
        with mock.patch.object(catalogue, "wiki_course_archive", return_value=listed):
            response = self.client.get("/podwiki/course-wiki/a-a-testing/", follow=False)
        self.assertEqual(
            response.headers["Location"],
            "https://datatalksclub.github.io/podwiki/course-wiki/a-a-testing/",
        )

    def test_podwiki_course_wiki_family_redirects_to_the_family_page(self) -> None:
        """A retired ``course-wiki`` family page redirects to its family."""

        family = Course.objects.create(
            slug="synthetic-family-course",
            title="Synthetic Family Course",
            visible=True,
        )
        self.addCleanup(family.delete)
        source = "/podwiki/course-wiki/synthetic-family-course/"
        target = "/courses/synthetic-family-course"
        response = self.client.get(f"{source}?q=1", follow=False)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], f"{target}?q=1")

        hidden = Course.objects.create(
            slug="hidden-family-course",
            title="Hidden Family Course",
            visible=False,
        )
        self.addCleanup(hidden.delete)
        self.assertEqual(
            self.client.get("/podwiki/course-wiki/hidden-family-course/", follow=False).status_code,
            404,
        )

    def test_people_hub_and_legacy_redirects_are_live(self) -> None:
        response = self.client.get("/people", follow=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '<link rel="canonical" href="https://datatalks.club/people">')
        self.assertContains(response, '<h1 class="page-title" id="collection-heading">People</h1>')
        for path in ("/people/", "/people.html"):
            with self.subTest(path=path):
                for method in (self.client.get, self.client.head):
                    redirect = method(path, follow=False)
                    self.assertEqual(redirect.status_code, 301)
                    self.assertEqual(redirect["Location"], "/people")
        canonical_inventory = set(public_paths())
        self.assertIn("/people", canonical_inventory)
        self.assertTrue(set(catalogue.people_by_path()).issubset(canonical_inventory))

    def test_legacy_static_301_redirects_are_one_hop(self) -> None:
        redirects = (
            ("/courses.html", "/courses"),
            ("/articles", "/blog"),
            ("/articles/", "/blog"),
            ("/slack/guidelines", "/docs/general/guidelines"),
            ("/slack/guidelines/", "/docs/general/guidelines"),
            ("/slack/guidelines.html", "/docs/general/guidelines"),
            ("/tools", "/wiki"),
            ("/tools/", "/wiki"),
            ("/tools/modelstore.html", "/wiki"),
            ("/tools/obsei.html", "/wiki"),
            ("/conferences", "/events/past"),
            ("/conferences/", "/events/past"),
            ("/conferences/2021-feb.html", "/events/past"),
            ("/conferences/2021-summer-marathon.html", "/events/past"),
            ("/support", "/slack"),
            ("/support/", "/slack"),
        )
        for source, target in redirects:
            with self.subTest(source=source):
                response = self.client.get(source, follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], target)
                queried = self.client.get(f"{source}?utm_source=audit", follow=False)
                self.assertEqual(queried.status_code, 301)
                self.assertEqual(queried["Location"], f"{target}?utm_source=audit")

    def test_projected_courses_do_not_claim_database_backed_course_routes(self) -> None:
        projected_paths = {record["public_path"] for record in catalogue.courses()}
        self.assertTrue(projected_paths)
        self.assertTrue(projected_paths.isdisjoint(public_paths()))
        for path in projected_paths:
            with self.subTest(path=path):
                response = self.client.get(path, follow=False)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response.headers)
                self.assertNotContains(response, 'rel="canonical"', status_code=404)

    def test_all_events_have_internal_details_and_resolved_people(self) -> None:
        home = self.client.get("/").content.decode()
        hub = self.client.get("/events").content.decode()
        archive = catalogue_body(self.client, "/events/past")
        for body in (home, hub):
            self.assertNotRegex(body, r'href="https://(?:luma\.com|lu\.ma)')
            self.assertNotIn(" · workshop", body.casefold())
        self.assertNotRegex(archive, r'href="https://(?:luma\.com|lu\.ma)')
        self.assertNotIn(" · workshop", archive.casefold())
        people_paths = {person["public_path"] for person in catalogue.people()}
        for event in published_event_records():
            with self.subTest(event=event["slug"]):
                self.assertIn(f'href="{event["public_path"]}"', hub + archive)
                response = self.client.get(event["public_path"])
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                for speaker in event["speakers"]:
                    self.assertIn(speaker["public_path"], people_paths)
                    self.assertIn(f'href="{speaker["public_path"]}"', body)
                for link in event["links"]:
                    self.assertIn(f'href="{link["url"]}"', body)
                    self.assertIn("opens in a new tab", body)

    def test_all_podcast_guest_links_resolve_to_person_details(self) -> None:
        guest_profiles = [
            guest for podcast in catalogue.podcasts() for guest in podcast["guest_profiles"]
        ]
        unresolved_guests = [guest for guest in guest_profiles if not guest["public_path"]]
        self.assertEqual(unresolved_guests, [])
        for podcast in catalogue.podcasts():
            response = self.client.get(podcast["public_path"])
            self.assertEqual(response.status_code, 200)
            body = response.content.decode()
            for guest in podcast["guest_profiles"]:
                if guest["public_path"]:
                    self.assertIn(f'href="{guest["public_path"]}"', body)
                    self.assertEqual(self.client.get(guest["public_path"]).status_code, 200)
                else:
                    self.assertNotIn(f'href="{guest["public_path"]}"', body)

    def test_all_person_details_are_available_and_lead_back_to_the_people_index(self) -> None:
        self.assertNotIn("_template", catalogue.people_by_slug())
        for person in catalogue.people():
            response = self.client.get(person["public_path"])
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'alt="Portrait of ', count=1)
            # /people is a real index; the breadcrumb trail is the one way back to it.
            self.assertContains(response, 'href="/people"', count=1)

    def test_representative_details_emit_valid_type_specific_json_ld(self) -> None:
        paths_and_types = [
            (catalogue.articles()[0]["public_path"], "BlogPosting"),
            (catalogue.podcasts()[0]["public_path"], "PodcastEpisode"),
            (catalogue.books()[0]["public_path"], "Book"),
            (catalogue.people()[0]["public_path"], "Person"),
            (wiki_reader.wiki_pages()[0]["public_path"], "Article"),
        ]
        # Events are covered only when one is published: their content has no
        # importer yet, so an empty catalogue is the expected state rather than
        # something this test should fail over.
        events = published_event_records()
        if events:
            paths_and_types.append((events[0]["public_path"], "Event"))
        for path, expected_type in paths_and_types:
            with self.subTest(path=path):
                response = self.client.get(path)
                body = response.content.decode()
                match = re.search(
                    r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
                    body,
                    re.DOTALL,
                )
                if match is None:
                    self.fail(f"{path} does not emit JSON-LD")
                payload = json.loads(match.group(1))
                self.assertIn(expected_type, {item.get("@type") for item in payload["@graph"]})
                self.assertIn("BreadcrumbList", {item.get("@type") for item in payload["@graph"]})
                self.assertContains(
                    response,
                    f'<link rel="canonical" href="https://datatalks.club{path}">',
                    count=1,
                )
                self.assertContains(response, 'property="og:url"')
                self.assertContains(response, 'name="twitter:title"')

    def test_review_backed_public_details_do_not_render_source_provenance(self) -> None:
        """A public page says what it is, never where it was built from."""

        blocked = {
            "Checked source",
            "View source on GitHub",
            "This page is maintained on",
        }
        for path in (
            "/courses/ai-dev-tools-zoomcamp/faq",
            "/slack",
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                for value in blocked:
                    self.assertNotIn(value, body)

    def test_docs_details_do_not_expose_repository_utility_actions(self) -> None:
        page = docs_page("/docs/courses/ai-dev-tools-zoomcamp/getting-started/")
        self.assertIsNotNone(page)
        assert page is not None

        response = self.client.get(str(page["public_path"]).rstrip("/"))

        self.assertEqual(response.status_code, 200)
        # The one repository link a documentation page does offer: the way to
        # correct the page you are reading.  It is a reader's action, not the
        # source-provenance chrome the rest of this test bans -- no revision, no
        # "checked source", no repository search.
        self.assertContains(response, f'href="{page["edit_url"]}"')
        self.assertContains(response, "Edit this page on GitHub")
        self.assertNotContains(response, "Search documentation on GitHub")
        self.assertNotContains(response, "Checked source")
        self.assertNotContains(response, "View source on GitHub")
        self.assertNotContains(response, "This page is maintained on")

    def test_every_section_sitemap_entry_is_a_unique_canonical_public_200(self) -> None:
        from academy.tests.content import publish

        # Academy is synced content of its own, published here from its synthetic tree.
        publish()
        root = self.client.get("/sitemap.xml")
        self.assertEqual(root.status_code, 200)
        index = ElementTree.fromstring(root.content)
        sitemap_locations: list[str] = [
            node.text or "" for node in index.findall("s:sitemap/s:loc", SITEMAP_NAMESPACE)
        ]
        self.assertEqual(
            sitemap_locations,
            list(EXPECTED_SITEMAP_LOCATIONS),
        )
        seen: set[str] = set()
        for location in sitemap_locations:
            section_path = urlsplit(location).path
            section = self.client.get(section_path)
            self.assertEqual(section.status_code, 200)
            document = ElementTree.fromstring(section.content)
            for url_node in document.findall("s:url", SITEMAP_NAMESPACE):
                public_url = url_node.findtext("s:loc", namespaces=SITEMAP_NAMESPACE)
                self.assertIsNotNone(public_url)
                parsed = urlsplit(public_url or "")
                self.assertEqual((parsed.scheme, parsed.netloc), ("https", "datatalks.club"))
                self.assertFalse(parsed.query or parsed.fragment)
                self.assertNotIn("/podwiki", parsed.path)
                self.assertNotIn(parsed.path, seen)
                seen.add(parsed.path)
                response = self.client.get(parsed.path, follow=False)
                self.assertEqual(response.status_code, 200, parsed.path)
                self.assertNotIn("Location", response.headers)
                if parsed.path in ACADEMY_OVERVIEW_PDFS:
                    self.assertEqual(response["Content-Type"], "application/pdf", parsed.path)
                    continue
                self.assertContains(
                    response,
                    f'<link rel="canonical" href="{public_url}">',
                    count=1,
                )
        expected = {
            path for path in {record["public_path"]: record for record in published_event_records()}
        }
        expected.update(path for path in catalogue.people_by_path())
        self.assertTrue(expected.issubset(seen))
        self.assertIn("/people", seen)

    @override_settings(NOINDEX=False)
    def test_no_sitemap_entry_renders_noindex(self) -> None:
        # A URL Google is asked to index must never answer ``noindex``: the
        # apex lifts the environment header for public pages, but a
        # view- or template-level ``noindex`` (hidden series, cohort page,
        # query-scoped FAQ results, private form) survives the lift and lands
        # the URL in Search Console under "Excluded by 'noindex' tag".  This
        # walks the whole sitemap the way a crawler would and fails on the
        # first entry that renders one.
        from academy.tests.content import publish

        publish()
        root = self.client.get("/sitemap.xml")
        self.assertEqual(root.status_code, 200)
        index = ElementTree.fromstring(root.content)
        sitemap_locations: list[str] = [
            node.text or "" for node in index.findall("s:sitemap/s:loc", SITEMAP_NAMESPACE)
        ]
        self.assertEqual(
            sitemap_locations,
            list(EXPECTED_SITEMAP_LOCATIONS),
        )
        checked = 0
        for location in sitemap_locations:
            section_path = urlsplit(location).path
            section = self.client.get(section_path)
            self.assertEqual(section.status_code, 200)
            document = ElementTree.fromstring(section.content)
            for url_node in document.findall("s:url", SITEMAP_NAMESPACE):
                public_url = url_node.findtext("s:loc", namespaces=SITEMAP_NAMESPACE)
                self.assertIsNotNone(public_url)
                parsed = urlsplit(public_url or "")
                response = self.client.get(parsed.path, follow=False)
                self.assertEqual(response.status_code, 200, parsed.path)
                self.assertNotIn(
                    "noindex",
                    response.headers.get("X-Robots-Tag", "").lower(),
                    parsed.path,
                )
                if parsed.path in ACADEMY_OVERVIEW_PDFS:
                    continue
                body = response.content.decode()
                self.assertIsNone(
                    re.search(
                        r'<meta[^>]+name=["\']robots["\'][^>]*noindex',
                        body,
                        re.IGNORECASE,
                    ),
                    parsed.path,
                )
                checked += 1
        self.assertGreater(checked, 0)
