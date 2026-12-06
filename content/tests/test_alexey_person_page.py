"""The founder's profile is the site's own text, not the legacy repository's.

The legacy repository also builds the old live site, so the new site replaces
his title, summary and body when the profile is parsed
(``content/sync_parsers/people_overrides``) and describes his Person node from
``core/schema_ids.py``.  No other profile changes.
"""

from __future__ import annotations

import json
import re

from community_base.content_sync.media import media_store
from community_base.content_sync.parsers import get_parser

from content.models import SyncedDocument
from content.tests.test_sync_parsers import _CheckoutCase, _jpeg, _person_markdown, _source
from core import schema_ids


def _person_nodes(body: str) -> list[dict]:
    scripts = re.findall(r'<script type="application/ld\+json">(.*?)</script>', body, re.S)
    nodes: list[dict] = []
    for script in scripts:
        data = json.loads(script)
        nodes.extend(data["@graph"] if "@graph" in data else [data])
    return [node for node in nodes if node.get("@type") == "Person"]


class AlexeyOverrideTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug="dtc-main-site").delete()

    def test_the_override_replaces_summary_and_body_and_adds_the_page_title(self) -> None:
        source = _source("dtc-main-site")
        parser = get_parser("people")
        tree = {
            "_people/alexeygrigorev.md": _person_markdown().encode(),
            "images/authors/alexeygrigorev.jpg": _jpeg(b"portrait"),
        }
        with self.checkout(tree) as checkout:
            item = parser.discover(checkout, source)[0]
        record = item.data["record"]
        self.assertEqual(record["seo_title"], "Alexey Grigorev, Founder and Podcast Host")
        self.assertIn("16 years of experience", record["summary"])
        self.assertIn("more than 12 years in AI and machine learning", record["summary"])
        self.assertIn("co-founder of AI Shipping Labs", record["summary"])
        body_text = " ".join(b.get("text", "") or b.get("markdown", "") for b in record["blocks"])
        self.assertIn("More than 100,000 students", body_text)
        self.assertIn("Product Shipping with AI", body_text)
        self.assertIn("Ask him about AI engineering", body_text)
        headings = [b["text"] for b in record["blocks"] if b["kind"] == "heading"]
        self.assertEqual(headings, ["Topics he speaks about"])
        links = " ".join(b.get("markdown", "") for b in record["blocks"])
        self.assertIn("https://alexeygrigorev.com/speaker.html", links)
        # The record carries the legacy checksum and the override's together.
        plain = _person_markdown().encode()
        self.assertNotEqual(item.data["checksum"], parser_checksum(plain))

    def test_another_profile_is_untouched(self) -> None:
        source = _source("dtc-main-site")
        parser = get_parser("people")
        other = _person_markdown().replace("alexeygrigorev", "fixturecolleague")
        tree = {
            "_people/fixturecolleague.md": other.encode(),
            "images/authors/fixturecolleague.jpg": _jpeg(b"portrait"),
        }
        with self.checkout(tree) as checkout:
            item = parser.discover(checkout, source)[0]
        self.assertNotIn("seo_title", item.data["record"])
        self.assertEqual(item.data["record"]["summary"], "Author of ML bookcamp.")


def parser_checksum(payload: bytes) -> str:
    from content import projection_helpers

    return projection_helpers._sha256_bytes(payload)


class AlexeyPageTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        SyncedDocument.objects.filter(source__slug="dtc-main-site").delete()
        source = _source("dtc-main-site")
        parser = get_parser("people")
        other = _person_markdown().replace("alexeygrigorev", "fixturecolleague")
        tree = {
            "_people/alexeygrigorev.md": _person_markdown().encode(),
            "_people/fixturecolleague.md": other.encode(),
            "images/authors/alexeygrigorev.jpg": _jpeg(b"portrait"),
            "images/authors/fixturecolleague.jpg": _jpeg(b"other portrait"),
        }
        with self.checkout(tree) as checkout:
            for item in parser.discover(checkout, source):
                parser.upsert(item, source, media_store())

    def test_title_sections_and_person_node(self) -> None:
        response = self.client.get("/people/alexeygrigorev.html")
        body = response.content.decode()
        self.assertIn("<title>Alexey Grigorev, Founder and Podcast Host</title>", body)
        self.assertIn('<h2 id="topics-he-speaks-about">Topics he speaks about</h2>', body)
        self.assertNotIn("where-to-hear-him", body)
        for appearance in (
            "Humans of Reliability by Rootly",
            "Trends in AI Engineering",
            "Decoding AI",
            "The Data Hustle",
            "Guardrails for AI Agents",
            "The DataTalks.Club podcast anniversary episode",
        ):
            with self.subTest(appearance=appearance):
                self.assertNotIn(appearance, body)
        self.assertIn('aria-label="Public profile links"', body)
        self.assertIn('href="https://alexeygrigorev.com/speaker.html"', body)
        self.assertIn("more than 12 years in AI and machine learning", body)
        self.assertNotIn("These are the topics", body)
        self.assertIn('<meta name="twitter:card" content="summary_large_image">', body)
        self.assertIn(
            '<meta property="og:image" content="http://testserver/people/alexeygrigorev/social.png">',
            body,
        )
        card = self.client.get("/people/alexeygrigorev/social.png")
        self.assertEqual(card.status_code, 200)
        self.assertEqual(card["Content-Type"], "image/png")
        from io import BytesIO

        from PIL import Image

        preview = Image.open(BytesIO(card.content))
        self.assertEqual(preview.size, (1200, 630))
        self.assertIn("More here:", body)
        (node,) = _person_nodes(body)
        self.assertEqual(node["jobTitle"], schema_ids.ALEXEY_JOB_TITLE)
        self.assertEqual(node["description"], schema_ids.ALEXEY_DESCRIPTION)
        self.assertEqual(node["knowsAbout"], list(schema_ids.ALEXEY_KNOWS_ABOUT))
        self.assertEqual(node["sameAs"], list(schema_ids.ALEXEY_SAME_AS))
        self.assertIn("https://aishippingblog.com/", node["sameAs"])
        self.assertIn("16 years of experience", body)
        self.assertIn("More than 100,000 students have taken his courses.", body)
        self.assertIn("Product Shipping with AI", body)
        self.assertIn(
            "Ask him about AI engineering, coding agents, evals, "
            "AI business automation and shipping products with AI.",
            body,
        )
        self.assertNotIn("joined the DataTalks.Club podcast", body)

    def test_no_other_person_node_gains_these_fields(self) -> None:
        response = self.client.get("/people/fixturecolleague.html")
        (node,) = _person_nodes(response.content.decode())
        for field in ("jobTitle", "knowsAbout", "description"):
            self.assertNotIn(field, node)
        self.assertNotIn("<title>Alexey Grigorev, Founder", response.content.decode())
