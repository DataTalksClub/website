"""Every public page names itself with one plain-text document title.

/slack once overrode the content page's ``document_title`` block -- the text
*inside* the parent's ``<title>`` element -- with a whole ``<title>`` element of
its own.  The browser tab then read a literal ``<title>Join the S…``.  A block
that holds text in one base template and markup in another is easy to get
wrong, so this renders the main public URLs and reads each page's title back.
"""

from __future__ import annotations

import html
import re

from django.test import TestCase
from django.urls import reverse

# The module, not the class: a TestCase imported into this namespace would be
# collected and run a second time here.
from core.tests import test_design_system_shell as shell

HEAD = re.compile(r"<head>(.*?)</head>", re.S)
TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S)


class PublicDocumentTitleTests(TestCase):
    """Reuses the shell comparison's fixtures and page list, plus /about."""

    setUpTestData = classmethod(shell.DesignFiveAShellTests.setUpTestData.__func__)  # type: ignore[attr-defined]
    page_paths = shell.DesignFiveAShellTests.page_paths

    def title_paths(self) -> dict[str, str]:
        return {**self.page_paths(), "about": reverse("about")}

    def test_every_public_page_has_one_plain_text_title(self) -> None:
        for name, path in self.title_paths().items():
            with self.subTest(page=name, path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                head = HEAD.search(response.content.decode())
                assert head is not None
                self.assertEqual(head.group(1).count("<title"), 1)
                title = TITLE.search(head.group(1))
                assert title is not None
                text = title.group(1)
                self.assertNotIn("<", text)
                self.assertNotIn("&lt;", text)
                self.assertTrue(html.unescape(text).strip())

    def test_slack_title_is_the_seo_title(self) -> None:
        body = self.client.get(reverse("slack")).content.decode()
        title = TITLE.search(body)
        assert title is not None
        self.assertTrue(title.group(1).strip().endswith("— DataTalks.Club"))
