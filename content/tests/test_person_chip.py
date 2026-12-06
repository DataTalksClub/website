"""One person, drawn the same way everywhere they are credited.

Two promises are held here.  The first is the shared chip itself: whatever names
a person — a projected author or guest credit, an event speaker, a composed
podcast guest — resolves to the same four facts, and each of them degrades on its
own rather than dropping the credit.

The second is the books archive, which is what sent this work: a book's authors
were a list of raw source keys, so the book page printed "By nikolaysmorchkov"
as plain unlinked text, the archive rows showed no author at all, and the page's
own structured data offered those keys to search engines as author *names*.
"""

from __future__ import annotations

import json
import re
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.utils.html import escape

from content import catalogue
from content.person_chip import person_chip, person_chips
from content.podcast_content import episode_view
from events.queries import published_event_records

# The book the owner reported: one author, who has a profile and a portrait.
REPORTED_BOOK = "synthetic-book-one"
# A book crediting two authors the community never hosted alongside one it did.
MIXED_BOOK = "synthetic-book-mixed"


def _book(slug: str) -> dict[str, Any]:
    """The published book a test names, which the catalogue must hold."""

    record = catalogue.book(slug)
    assert record is not None, slug
    return record


def _match(pattern: str, body: str, group: int) -> str:
    found = re.search(pattern, body, re.S)
    assert found is not None, pattern
    return found.group(group)


class PersonChipResolutionTests(TestCase):
    def test_a_credit_with_a_key_gains_the_name_link_and_portrait_of_that_person(self) -> None:
        person = catalogue.people_by_slug()["synthetic-one"]

        chip = person_chip(
            {"key": "synthetic-one", "name": "Synthetic Author One", "public_path": ""}
        )

        self.assertEqual(chip.name, "Synthetic Author One")
        self.assertEqual(chip.image_path, person["image_path"])
        self.assertTrue(chip.media_available)

    def test_a_credit_with_only_a_profile_path_still_finds_its_portrait(self) -> None:
        """A composed value — a podcast `Guest` — carries no source key."""

        person = catalogue.people_by_slug()["synthetic-one"]

        chip = person_chip({"name": person["title"], "public_path": person["public_path"]})

        self.assertEqual(chip.public_path, person["public_path"])
        self.assertEqual(chip.image_path, person["image_path"])

    def test_a_credit_the_people_records_cannot_place_keeps_its_name_and_nothing_else(
        self,
    ) -> None:
        chip = person_chip({"key": "", "name": "Sara Robinson", "public_path": ""})

        self.assertEqual(chip.name, "Sara Robinson")
        self.assertEqual(chip.public_path, "")
        self.assertEqual(chip.image_path, "")
        self.assertFalse(chip.media_available)

    def test_a_nameless_credit_and_an_off_site_link_are_refused(self) -> None:
        with self.assertRaises(ImproperlyConfigured):
            person_chip({"key": "synthetic-one", "name": "", "public_path": ""})
        with self.assertRaises(ImproperlyConfigured):
            person_chip({"name": "Someone", "public_path": "https://example.com/"})

    def test_every_projected_credit_on_the_site_resolves_to_a_named_chip(self) -> None:
        """Nothing that names a person may reach a reader as a bare source key."""

        slugs = set(catalogue.people_by_slug())
        credits = [
            *(
                credit
                for record in (*catalogue.articles(), *catalogue.books())
                for credit in record["author_profiles"]
            ),
            *(credit for record in catalogue.podcasts() for credit in record["guest_profiles"]),
            *(speaker for event in published_event_records() for speaker in event["speakers"]),
        ]

        for chip in person_chips(credits):
            self.assertTrue(chip.name)
            self.assertNotIn(chip.name, slugs)
            if chip.public_path:
                self.assertTrue(chip.public_path.startswith("/people/"))


class BookAuthorResolutionTests(TestCase):
    def test_every_book_author_becomes_a_name_and_keeps_its_profile_when_there_is_one(
        self,
    ) -> None:
        people = catalogue.people_by_slug()

        for book in catalogue.books():
            with self.subTest(slug=book["slug"]):
                self.assertEqual(len(book["author_profiles"]), len(book["authors"]))
                for author, credit in zip(book["authors"], book["author_profiles"], strict=True):
                    person = people.get(author)
                    if person is None:
                        # A co-author the community never hosted: the source
                        # writes their name out, and it stays a name.
                        self.assertEqual(credit["name"], author)
                        self.assertEqual(credit["public_path"], "")
                    else:
                        self.assertEqual(credit["name"], person["title"])
                        self.assertEqual(credit["public_path"], person["public_path"])
                        self.assertNotEqual(credit["name"], author)

    def test_the_unresolved_book_authors_are_a_named_inventory_not_a_surprise(self) -> None:
        people = catalogue.people_by_slug()

        unresolved = sorted(
            {
                author
                for book in catalogue.books()
                for author in book["authors"]
                if author not in people
            }
        )

        # Every one of them is already a written name, never a source key: this
        # is the whole point of the inventory, not the specific real names in
        # it, so the check is structural rather than a pinned literal list.
        for name in unresolved:
            self.assertRegex(name, r"^[A-Z]")
            self.assertIn(" ", name)


class BookPageBylineTests(TestCase):
    def book(self, slug: str) -> dict:
        return _book(slug)

    def test_the_reported_book_names_its_author_and_links_to_the_profile(self) -> None:
        record = self.book(REPORTED_BOOK)
        body = self.client.get(record["public_path"]).content.decode()

        self.assertIn(
            '<a class="band-link person-chip-name" '
            'href="/people/synthetic-one.html">Synthetic Author One</a>',
            body,
        )
        # The source key never reaches the reader as if it were a name.
        self.assertNotIn(">synthetic-one<", body)
        self.assertNotIn("By synthetic-one", body)

    def test_an_author_without_a_profile_is_named_but_not_linked(self) -> None:
        body = self.client.get(self.book(MIXED_BOOK)["public_path"]).content.decode()

        self.assertIn('<span class="person-chip-name">Synthetic Unresolved Author One</span>', body)
        self.assertIn('<span class="person-chip-name">Synthetic Unresolved Author Two</span>', body)
        self.assertIn(
            '<a class="band-link person-chip-name" '
            'href="/people/synthetic-two.html">Synthetic Author Two</a>',
            body,
        )

    def test_the_books_structured_data_carries_names_rather_than_source_keys(self) -> None:
        record = self.book(REPORTED_BOOK)
        body = self.client.get(record["public_path"]).content.decode()
        payload = json.loads(
            _match(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', body, 1)
        )
        book = next(item for item in payload["@graph"] if item.get("@type") == "Book")

        self.assertEqual(
            book["author"],
            [
                {
                    "@type": "Person",
                    "name": "Synthetic Author One",
                    "url": "https://datatalks.club/people/synthetic-one.html",
                }
            ],
        )

    def test_an_author_without_a_profile_is_named_in_structured_data_without_a_link(self) -> None:
        body = self.client.get(self.book(MIXED_BOOK)["public_path"]).content.decode()
        payload = json.loads(
            _match(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', body, 1)
        )
        book = next(item for item in payload["@graph"] if item.get("@type") == "Book")

        self.assertIn(
            {"@type": "Person", "name": "Synthetic Unresolved Author One"}, book["author"]
        )

    def test_the_books_archive_rows_credit_their_authors(self) -> None:
        record = self.book(REPORTED_BOOK)
        body = self.client.get("/books").content.decode()

        self.assertIn(escape(record["title"]), body)
        self.assertIn(
            '<a class="band-link person-chip-name" '
            'href="/people/synthetic-one.html">Synthetic Author One</a>',
            body,
        )


class PersonChipRenderingTests(TestCase):
    def test_a_portrait_beside_its_own_name_says_nothing_to_a_screen_reader(self) -> None:
        """The name is the credit; a portrait that repeated it would be heard twice."""

        record = _book(REPORTED_BOOK)
        body = self.client.get(record["public_path"]).content.decode()
        portrait = _match(r'<img\s+class="person-chip-portrait".*?>', body, 0)

        self.assertIn('alt=""', portrait)
        self.assertNotIn("Synthetic Author One", portrait)
        # An intrinsic size, so the line cannot shift as the picture arrives.
        self.assertIn('width="96"', portrait)
        self.assertIn('height="96"', portrait)

    def test_a_credit_without_a_portrait_draws_its_initials(self) -> None:
        """Every profile carries a picture today; a credit with no profile does not."""

        record = _book(MIXED_BOOK)
        body = self.client.get(record["public_path"]).content.decode()

        self.assertIn(
            '<span class="person-chip-portrait person-chip-initials" aria-hidden="true">SO</span>',
            body,
        )
        self.assertIn('<span class="person-chip-name">Synthetic Unresolved Author One</span>', body)

    def test_the_episode_page_draws_its_guest_with_the_shared_chip(self) -> None:
        episode = next(
            record
            for record in catalogue.podcasts()
            if record["guest_profiles"] and record["guest_profiles"][0]["public_path"]
        )
        guest = episode_view(episode).guests[0]
        body = self.client.get(episode["public_path"]).content.decode()

        self.assertIn('<div class="person-chips episode-guests">', body)
        self.assertIn(
            f'<a class="band-link person-chip-name" '
            f'href="{guest.public_path}">{escape(guest.name)}</a>',
            body,
        )
        # The chip's own name is the way to the profile, so the row no longer
        # offers a second, unnamed "Profile" link beside it.
        self.assertNotIn(f'href="{guest.public_path}">Profile</a>', body)


class DesignSystemOwnershipTests(TestCase):
    def test_the_chip_is_a_shared_primitive_and_not_a_page_of_its_own(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        partial = (root / "core/static/core/css/design-system.css").read_text(encoding="utf-8")

        for rule in (
            ".person-chip {",
            ".person-chip-portrait {",
            ".person-chip-name {",
            ".person-chip-lead .person-chip .person-chip-portrait {",
            ".person-chips {",
        ):
            self.assertIn(rule, partial)
        # No template ever drew a label before a chip row; its rule is retired.
        self.assertNotIn(".person-chips-label", partial)

    def test_every_surface_that_credits_a_person_uses_the_one_partial(self) -> None:
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        # The archive-row surfaces credit their people through the shared row
        # (`public/_archive_row.html`), which draws the one chip partial itself;
        # the rest name the chip directly.  Either way there is one chip.
        through_the_row = ("templates/core/home.html",)
        # /blog and /books draw each record through the article and book rows
        # (`public/_article_row.html`, `public/_book_row.html`), which credit
        # the authors through the shared row.
        through_the_record_rows = "templates/public/collection_hub.html"
        # The podcast hub draws each episode through its card, which draws the
        # guests' chips itself.
        through_the_card = "templates/public/podcast_hub.html"
        through_the_speaker = "templates/public/event_detail.html"
        for template in (
            "templates/core/home.html",
            "templates/public/book_detail.html",
            "templates/public/collection_hub.html",
            "templates/public/event_detail.html",
            "templates/public/events.html",
            "templates/public/podcast_detail.html",
            "templates/public/podcast_hub.html",
        ):
            with self.subTest(template=template):
                source = (root / template).read_text(encoding="utf-8")
                if template in through_the_row:
                    self.assertIn('{% include "public/_archive_row.html"', source)
                    self.assertIn("row_credits=", source)
                    continue
                if template == through_the_card:
                    self.assertIn('{% include "public/_podcast_episode_card.html"', source)
                    continue
                if template == "templates/public/events.html":
                    # The /events cards are the shared event timeline partial.
                    self.assertIn('{% include "public/_event_timeline.html"', source)
                    continue
                if template == through_the_record_rows:
                    self.assertIn('{% include "public/_article_row.html"', source)
                    self.assertIn('{% include "public/_book_row.html"', source)
                    continue
                if template == through_the_speaker:
                    self.assertIn('{% include "public/_event_speaker.html"', source)
                    continue
                self.assertIn('{% include "public/_person_chip.html"', source)
                self.assertIn("|person_chip", source)

        for record_row in ("_article_row.html", "_book_row.html"):
            source = (root / "templates/public" / record_row).read_text(encoding="utf-8")
            self.assertIn("row_credits=record.author_profiles", source)
        row = (root / "templates/public/_archive_row.html").read_text(encoding="utf-8")
        self.assertIn('{% include "public/_person_chip.html"', row)
        self.assertIn("|person_chip", row)
        card = (root / "templates/public/_podcast_episode_card.html").read_text(encoding="utf-8")
        self.assertIn('{% include "public/_person_chip.html"', card)
        self.assertIn("|person_chip", card)
        # An event speaker and a podcast guest are the one "About" block, which
        # draws the one chip.
        speaker = (root / "templates/public/_event_speaker.html").read_text(encoding="utf-8")
        self.assertIn('{% include "public/_person_about.html"', speaker)
        about = (root / "templates/public/_person_about.html").read_text(encoding="utf-8")
        self.assertIn('{% include "public/_person_chip.html"', about)
        self.assertIn("|person_chip", about)
