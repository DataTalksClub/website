"""Every public document head carries the shared favicon tags (favicon fix follow-up).

The original fix wired the icon links only into
``course_platform_templates/base.html`` while the homepage, course, event,
blog, docs and Slack pages render through other documents
(``templates/core/content_page.html``, ``templates/public/text_page.html``
and the standalone ``templates/public/*.html`` documents), so visitors kept
seeing the stale ``/favicon.ico``.  The tags live once in
``templates/core/_favicons.html``; this contract pins that every public
document head includes the partial so the set cannot diverge again.
"""

from __future__ import annotations

from pathlib import Path

from django.test import SimpleTestCase

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

FAVICON_INCLUDE = '{% include "core/_favicons.html" %}'

#: Every public document head that must carry the shared favicon partial.
PUBLIC_DOCUMENT_HEADS = (
    # The legacy course-platform base (resolves as "base.html").
    "course_platform_templates/base.html",
    # The shared content-page parent and the shared text-page document.
    "templates/core/content_page.html",
    "templates/public/text_page.html",
    # The homepage is its own standalone document.
    "templates/core/home.html",
    # Standalone public documents with their own <head>.
    "templates/public/article_detail.html",
    "templates/public/book_detail.html",
    "templates/public/collection_hub.html",
    "templates/public/event_detail.html",
    "templates/public/event_series.html",
    "templates/public/events.html",
    "templates/public/person_detail.html",
    "templates/public/podcast_detail.html",
    "templates/public/podcast_hub.html",
    "templates/public/podcast_transcript.html",
    # The five wiki surfaces share one head-meta partial.
    "templates/public/_wiki_head_meta.html",
    # The FAQ hub is a standalone document.
    "templates/review/faq_home.html",
    # Public account entrances and provider flows.
    "accounts/templates/account/auth_page.html",
    "accounts/templates/accounts/login_popup_done.html",
    "course_platform_templates/account/logout.html",
    "course_platform_templates/accounts/account_settings.html",
    "course_platform_templates/socialaccount/authentication_error.html",
    "course_platform_templates/socialaccount/connections.html",
    "course_platform_templates/socialaccount/identity_conflict.html",
    "course_platform_templates/socialaccount/login_cancelled.html",
    "course_platform_templates/socialaccount/signup.html",
    # The device authorisation page is a public standalone document.
    "templates/community_base/device_login/device.html",
)

#: Substrings marking a template as private, mail, admin or test-only: never
#: a public document head, so the discovery guard below skips them.
_NON_PUBLIC_MARKERS = (
    "email_templates",
    "templates/email",
    "community_base/mail",
    "management_api",
    "templates/studio",
    "studio_courses/templates",
    "templates/unfold",
    "surveys/templates",
    "onboarding/templates",
    "slack_access/templates",
    "catalogue_fixture",
    "seo_fixture",
    "/tests/",
    "test_support",
    "fixture",
)


class FaviconHeadContractTests(SimpleTestCase):
    def read(self, relative_path: str) -> str:
        return (REPOSITORY_ROOT / relative_path).read_text(encoding="utf-8")

    def test_shared_partial_owns_the_icon_set(self) -> None:
        source = self.read("templates/core/_favicons.html")
        for snippet in (
            '<link rel="icon" href="/favicon.ico',
            '<link rel="icon" type="image/svg+xml" href="/favicon.svg',
            'href="/favicon-32x32.png',
            'href="/favicon-16x16.png',
            '<link rel="apple-touch-icon" href="/apple-touch-icon.png',
            '<link rel="manifest" href="/site.webmanifest',
            '<meta name="theme-color" content="#234E97">',
        ):
            with self.subTest(snippet=snippet):
                self.assertIn(snippet, source)
        # Browser cache-bust: versioned URLs change on each release.
        self.assertIn("?v={{ VERSION }}", source)

    def test_every_public_document_head_includes_the_shared_partial(self) -> None:
        for relative_path in PUBLIC_DOCUMENT_HEADS:
            with self.subTest(template=relative_path):
                self.assertIn(FAVICON_INCLUDE, self.read(relative_path))

    def test_no_public_head_carries_its_own_copied_icon_tags(self) -> None:
        for relative_path in PUBLIC_DOCUMENT_HEADS:
            if relative_path == "templates/core/_favicons.html":
                continue
            with self.subTest(template=relative_path):
                source = self.read(relative_path)
                self.assertNotIn('<link rel="icon" href="/favicon.ico"', source)
                self.assertNotIn('<meta name="theme-color"', source)

    def test_no_new_public_head_bypasses_the_shared_partial(self) -> None:
        """A new standalone document with a <head> outside the private, mail,
        admin and test surfaces must include the shared favicon partial."""

        roots = (
            REPOSITORY_ROOT / "templates",
            REPOSITORY_ROOT / "course_platform_templates",
            REPOSITORY_ROOT / "accounts" / "templates",
            REPOSITORY_ROOT / "academy" / "templates",
        )
        offenders = []
        for root in roots:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob("*.html")):
                relative = path.relative_to(REPOSITORY_ROOT).as_posix()
                if any(marker in relative for marker in _NON_PUBLIC_MARKERS):
                    continue
                try:
                    source = path.read_text(encoding="utf-8")
                except OSError:
                    continue
                if "<head>" not in source and "<head " not in source:
                    continue
                if FAVICON_INCLUDE in source:
                    continue
                # Children inherit their parent's head; the wiki surfaces
                # inherit the favicon tags through their shared head-meta
                # partial (which itself includes the favicon partial).
                if "{% extends" in source:
                    continue
                if '{% include "public/_wiki_head_meta.html" %}' in source:
                    continue
                offenders.append(relative)
        self.assertEqual(offenders, [])
