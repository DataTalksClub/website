"""``manage.py check_content_checkout``: the sync's discovery, and nothing after it."""

from __future__ import annotations

import io
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.models import SyncLog
from community_base.content_sync.parsers import SourceItem
from django.conf import settings
from django.core.management import CommandError, call_command
from django.test import TestCase

from content.management.commands import check_content_checkout as command
from content.models import SyncedDocument

from .test_sync_parsers import _write_tree

#: ``newsletter.yaml`` since DataTalksClub/content d8c8adc: every issue part
#: carries one example from the public archive.
_ISSUE_PART_WITH_AN_EXAMPLE = b"""\
title: One email a week
lead: Every Monday.
proof: Read by practitioners.
issue_intro: A typical issue has the same parts.
issue_parts:
  - title: Sponsored spotlight
    body: The opening block from the week's sponsor.
    example_title: Demo of new features in Airflow 3.4, issue #306
    example_url: https://datatalksclub.github.io/newsletter/issues/weekly-306/
community_note: Many issues also carry job posts.
faq:
  - question: Is it free?
    answer: Yes.
close_title: Get the next issue on Monday
close_text: Join the readers.
"""

#: The issue parts before it: each named one of the site's live feeds.
_ISSUE_PART_NAMING_A_FEED = b"""\
title: One email a week
lead: Every Monday.
proof: Read by practitioners.
issue_intro: The site lists what the week brings.
issue_parts:
  - part: events
    title: Events
    body: Live events.
community_note: Many issues also carry job posts.
faq:
  - question: Is it free?
    answer: Yes.
close_title: Get the next issue on Monday
close_text: Join the readers.
"""


def _run(root: Path, *arguments: Any) -> str:
    """The command's stdout; it passed."""

    out = io.StringIO()
    call_command("check_content_checkout", str(root), *arguments, stdout=out)
    return out.getvalue()


class CheckContentCheckoutTests(TestCase):
    def _rows(self) -> tuple[int, int]:
        return (
            SyncedDocument.objects.filter(source__slug="dtc-content").count(),
            SyncLog.objects.count(),
        )

    def test_a_checkout_the_importers_accept_passes_and_writes_nothing(self) -> None:
        root = _write_tree({"newsletter.yaml": _ISSUE_PART_WITH_AN_EXAMPLE})
        before = self._rows()

        out = _run(root)

        self.assertIn("dtc-content: 1 items discovered", out)
        self.assertEqual(self._rows(), before)

    def test_the_refusal_is_the_message_the_sync_prints(self) -> None:
        # What the Content Sync workflow printed on 11 Dec 2026.
        root = _write_tree({"newsletter.yaml": _ISSUE_PART_NAMING_A_FEED})
        out = io.StringIO()

        with self.assertRaises(CommandError) as refused:
            call_command("check_content_checkout", str(root), stdout=out)

        self.assertIn(
            "newsletter_page: newsletter page issue_parts entry rejected: newsletter.yaml",
            out.getvalue(),
        )
        self.assertIn(
            "1 content kind(s) refused; the sync would end partial", str(refused.exception)
        )

    def test_every_issue_part_the_importer_refuses_is_reported(self) -> None:
        for name, bad, message in (
            (
                "a part without its example title",
                _ISSUE_PART_WITH_AN_EXAMPLE.replace(
                    b"    example_title: Demo of new features in Airflow 3.4, issue #306\n", b""
                ),
                "newsletter page issue_parts entry rejected",
            ),
            (
                "a relative example URL",
                _ISSUE_PART_WITH_AN_EXAMPLE.replace(b"example_url: https://", b"example_url: /"),
                "newsletter page issue part example URL rejected",
            ),
        ):
            with self.subTest(name=name):
                out = io.StringIO()
                with self.assertRaises(CommandError):
                    call_command(
                        "check_content_checkout",
                        str(_write_tree({"newsletter.yaml": bad})),
                        stdout=out,
                    )

                self.assertIn(f"newsletter_page: {message}: newsletter.yaml", out.getvalue())

    def test_a_refused_checkout_writes_nothing(self) -> None:
        root = _write_tree({"newsletter.yaml": _ISSUE_PART_NAMING_A_FEED})
        before = self._rows()

        with self.assertRaises(CommandError):
            _run(root)

        self.assertEqual(self._rows(), before)

    def test_nothing_found_is_a_refusal(self) -> None:
        with self.assertRaises(CommandError) as refused:
            _run(_write_tree({}))

        self.assertIn("no parser found anything", str(refused.exception))
        self.assertIn("not a checkout of DataTalksClub/content?", str(refused.exception))

    def test_a_checkout_the_sync_refuses_whole_is_refused(self) -> None:
        root = _write_tree({"newsletter.yaml": _ISSUE_PART_WITH_AN_EXAMPLE})
        os.symlink("elsewhere", root / "link")

        with self.assertRaises(CommandError) as refused:
            _run(root)

        self.assertEqual(str(refused.exception), "Symlink is not allowed: link")

    def test_the_file_limit_is_the_one_declared_for_the_sync(self) -> None:
        root = _write_tree(
            {
                "newsletter.yaml": _ISSUE_PART_WITH_AN_EXAMPLE,
                "images/posts/a.png": b"a",
                "images/posts/b.png": b"b",
            }
        )
        bounded = [
            {**entry, "max_files": 2} if entry["slug"] == "dtc-content" else entry
            for entry in settings.COMMUNITY_BASE["CONTENT_SOURCES"]
        ]

        with self.settings(COMMUNITY_BASE={**settings.COMMUNITY_BASE, "CONTENT_SOURCES": bounded}):
            with self.assertRaises(CommandError) as refused:
                _run(root)

        self.assertEqual(str(refused.exception), "Checkout exceeds max_files=2")

    def test_an_undeclared_source_is_a_refusal(self) -> None:
        with self.assertRaises(CommandError) as refused:
            _run(
                _write_tree({"newsletter.yaml": _ISSUE_PART_WITH_AN_EXAMPLE}), "--source", "dtc-no"
            )

        self.assertEqual(str(refused.exception), "dtc-no is not a declared content source")

    def test_the_source_is_the_declared_one(self) -> None:
        source = command.declared_source("dtc-content")

        self.assertEqual(source.slug, "dtc-content")
        self.assertEqual(source.repo_name, "DataTalksClub/content")
        self.assertEqual(source.max_files, 4000)

    def test_duplicate_source_keys_are_refused_as_the_sync_refuses_them(self) -> None:
        class _Twice:
            def discover(self, checkout, source):
                return [
                    SourceItem(key="twice", path="a.md", data={}),
                    SourceItem(key="twice", path="b.md", data={}),
                ]

        root = _write_tree({"a.md": b"a", "b.md": b"b"})
        source = SimpleNamespace(slug="dtc-content", webhook_secret="")
        with (
            ImmutableCheckout(root) as checkout,
            mock.patch.object(command, "parsers", return_value=(("fixture", _Twice()),)),
        ):
            refusals, found = command.discovery_refusals(checkout, source)

        self.assertEqual(refusals, ["fixture: Duplicate source key: twice"])
        self.assertEqual(found, 0)
