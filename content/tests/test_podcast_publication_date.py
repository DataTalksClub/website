from __future__ import annotations

import hashlib
import json
from unittest.mock import patch

from community_base.content_sync.media import media_store
from community_base.content_sync.parsers import get_parser

from content.models import SyncedDocument
from content.sync_parsers.base import ContentParserError
from content.tests.test_sync_parsers import _CheckoutCase, _episode_yaml, _jpeg, _source

EPISODE_PATH = "podcasts/s03/e11.yaml"
EXCEPTIONS_PATH = "migration/podcast-release-date-exceptions.json"
DATE_LINE = b"dateadded: '2024-05-01'\n"


class PodcastPublicationDateTests(_CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        self.source = _source("dtc-content")
        self.parser = get_parser("podcast")
        SyncedDocument.objects.filter(
            source=self.source, content_kind="podcast", stable_key="test-episode"
        ).delete()
        self.payload = _episode_yaml().replace(b"transcript: e11-transcript.yaml\n", b"")

    def test_new_episode_requires_an_explicit_valid_date(self) -> None:
        for value in (
            b"",
            b"dateadded:\n",
            b"dateadded: ''\n",
            b"dateadded: '2024-02-30'\n",
            b"dateadded: 2024-05-01T00:00:00Z\n",
            b"dateadded: 2024-02-30\n",
        ):
            with (
                self.subTest(value=value),
                self.checkout({EPISODE_PATH: self.payload.replace(DATE_LINE, value)}) as checkout,
                self.assertRaisesRegex(ContentParserError, "dateadded|invalid podcast YAML date"),
            ):
                self.parser.discover(checkout, self.source)

    def test_exact_published_archive_exception_and_later_backfill(self) -> None:
        undated = self.payload.replace(DATE_LINE, b"")
        manifest = json.dumps({EPISODE_PATH: hashlib.sha256(undated).hexdigest()}).encode()
        digest = hashlib.sha256(manifest).hexdigest()
        tree = {
            EPISODE_PATH: undated.replace(b"\n", b"\r\n"),
            EXCEPTIONS_PATH: manifest,
            "images/podcast/test-episode.jpg": _jpeg(b"episode"),
        }
        pin = "content.sync_parsers.podcasts._RELEASE_DATE_EXCEPTIONS_SHA256"
        with patch(pin, digest):
            with self.checkout(tree) as checkout:
                (item,) = self.parser.discover(checkout, self.source)
                self.assertEqual(item.data["record"]["published"], "")
                self.assertEqual(
                    self.parser.upsert(item, self.source, media_store()).action, "created"
                )

            with (
                self.checkout({**tree, EPISODE_PATH: undated + b"# Changed archive\n"}) as checkout,
                self.assertRaisesRegex(ContentParserError, "dateadded"),
            ):
                self.parser.discover(checkout, self.source)

            with (
                self.checkout({**tree, EXCEPTIONS_PATH: manifest + b" "}) as checkout,
                self.assertRaisesRegex(ContentParserError, "pinned contract"),
            ):
                self.parser.discover(checkout, self.source)

            with self.checkout({**tree, EPISODE_PATH: self.payload}) as checkout:
                (item,) = self.parser.discover(checkout, self.source)
                self.assertEqual(item.data["record"]["published"], "2024-05-01")
                self.assertEqual(
                    self.parser.upsert(item, self.source, media_store()).action, "updated"
                )

            with self.checkout(tree) as checkout:
                (item,) = self.parser.discover(checkout, self.source)
                with self.assertRaisesRegex(ContentParserError, "cannot be removed"):
                    self.parser.upsert(item, self.source, media_store())
        self.assertEqual(
            SyncedDocument.objects.get(source=self.source, stable_key="test-episode").record[
                "published"
            ],
            "2024-05-01",
        )
