"""A wiki page links the guests and speakers its prose names, in a new tab."""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase

from content import wiki_content, wiki_person_links

ADRIAN = {
    "slug": "adrianbrudaru",
    "title": "Adrian Brudaru",
    "public_path": "/people/adrianbrudaru.html",
}
JEFF = {"slug": "jeffkatz", "title": "Jeff Katz", "public_path": "/people/jeffkatz.html"}
SLAWOMIR = {
    "slug": "slawomirtulski",
    "title": "Slawomir Tulski",
    "public_path": "/people/slawomirtulski.html",
}
# A profile with no episode or event: never linked from prose.
NOBODY = {"slug": "janedoe", "title": "Jane Doe", "public_path": "/people/janedoe.html"}
PEOPLE = (ADRIAN, JEFF, SLAWOMIR, NOBODY)

TRENDS = "/podcast/s20/e03-trends-in-modern-data-engineering"
CAREER = "/podcast/s23/e06-data-engineer-career-in-2026"
BOOTCAMP = "/podcast/s21/e01-bootcamp"
PODCASTS = (
    {"public_path": TRENDS, "title": "Modern Data Engineering", "guests": ["adrianbrudaru"]},
    {"public_path": CAREER, "title": "Data Engineer Career in 2026", "guests": ["slawomirtulski"]},
    {"public_path": BOOTCAMP, "title": "Bootcamp", "guests": ["jeffkatz"]},
)
RECORD = {
    "slug": "data-engineer-roadmap",
    "relations": [
        {"type": "podcast", "label": "Modern Data Engineering", "href": TRENDS},
        {"type": "citation", "label": "Career", "href": CAREER},
    ],
}

NEW_TAB = 'target="_blank" rel="noopener"'


def _paragraph(markdown: str) -> dict:
    return {"kind": "paragraph", "text": markdown, "markdown": markdown}


def _link(person: dict) -> str:
    return (
        f'<a class="app-link" href="{person["public_path"]}" {NEW_TAB}>{person["title"]}'
        '<span class="sr-only"> (opens in a new tab)</span></a>'
    )


class WikiPersonLinkTests(SimpleTestCase):
    def setUp(self) -> None:
        catalogue = wiki_person_links.catalogue
        for name, value in (
            ("chip_people_by_slug", {person["slug"]: person for person in PEOPLE}),
            ("chip_people_by_path", {person["public_path"]: person for person in PEOPLE}),
            ("podcasts", PODCASTS),
        ):
            patcher = mock.patch.object(catalogue, name, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("events.queries.published_event_records", return_value=())
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("events.queries.published_event_records_by_path", return_value={})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _render(self, *blocks: dict) -> wiki_person_links.WikiPersonLinks:
        return wiki_person_links.wiki_person_links(RECORD, list(blocks))

    def test_a_possessive_links_only_the_name(self) -> None:
        drawn = self._render(
            _paragraph(f"Adrian Brudaru's [Modern Data Engineering]({TRENDS}) covers Iceberg.")
        )

        html = drawn.body[0]["html"]
        self.assertTrue(html.startswith(_link(ADRIAN) + "&#x27;s "), html)
        self.assertEqual((drawn.structured, drawn.fallback), (1, 0))

    def test_every_owner_example_becomes_a_new_tab_link(self) -> None:
        drawn = self._render(
            _paragraph("Jeff Katz gives the junior-curriculum version of the same warning."),
            _paragraph(f"Slawomir Tulski makes the same point in [Career]({CAREER})."),
        )

        self.assertIn(_link(JEFF), drawn.body[0]["html"])
        self.assertIn(_link(SLAWOMIR), drawn.body[1]["html"])
        # Slawomir is a guest of a cited episode; Jeff only of another episode.
        self.assertEqual((drawn.structured, drawn.fallback), (1, 1))

    def test_only_the_first_mention_in_a_paragraph_links(self) -> None:
        drawn = self._render(_paragraph("Jeff Katz says this. Jeff Katz says it again."))

        self.assertEqual(drawn.body[0]["html"].count("<a "), 1)

    def test_a_person_the_paragraph_already_links_is_not_linked_twice(self) -> None:
        drawn = self._render(
            _paragraph("[Jeff Katz](/people/jeffkatz.html) teaches. Jeff Katz also hires.")
        )

        html = drawn.body[0]["html"]
        self.assertEqual(html.count("<a "), 1)
        # The source's own person link opens in a new tab too, and is not counted.
        self.assertIn(_link(JEFF), html)
        self.assertEqual(drawn.added, 0)

    def test_no_link_inside_an_existing_link_code_or_citation(self) -> None:
        drawn = wiki_person_links.wiki_person_links(
            RECORD,
            wiki_content.wiki_citations(
                [
                    _paragraph(
                        f"Read [Jeff Katz on bootcamps]({BOOTCAMP}) and run `Adrian Brudaru` "
                        f"as a query.[^Slawomir Tulski]({CAREER})"
                    )
                ]
            ).body,
        )

        html = drawn.body[0]["html"]
        self.assertNotIn("/people/", html)
        self.assertEqual(drawn.added, 0)

    def test_headings_are_never_linked(self) -> None:
        heading = {"kind": "heading", "level": 2, "id": "jeff", "text": "Jeff Katz"}

        drawn = self._render(heading)

        self.assertIs(drawn.body[0], heading)

    def test_a_name_without_a_credited_person_page_stays_plain(self) -> None:
        drawn = self._render(_paragraph("Jane Doe and John Smith agree with Brudaru."))

        self.assertNotIn("html", drawn.body[0])
        self.assertEqual(drawn.added, 0)

    def test_a_list_item_is_linked_like_a_paragraph(self) -> None:
        drawn = self._render({"kind": "list_item", "text": "Ask Adrian Brudaru first."})

        self.assertIn(_link(ADRIAN), drawn.body[0]["html"])

    def test_text_is_escaped_before_names_are_linked(self) -> None:
        drawn = self._render(_paragraph("<b>Jeff Katz</b> & friends"))

        html = drawn.body[0]["html"]
        self.assertIn("&lt;b&gt;" + _link(JEFF) + "&lt;/b&gt; &amp; friends", html)
