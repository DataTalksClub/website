from __future__ import annotations

import re
from unittest.mock import patch

from django.test import TestCase

from content.public_routes import public_paths


class CanonicalRouteTests(TestCase):
    def test_editorial_detail_aliases_redirect_once_with_the_raw_query(self) -> None:
        query = "utm_source=route%2Btest&x=a%2Fb&blank="
        cases = (
            ("article", "/blog/synthetic-article", "/blog/synthetic-article.html"),
            ("book", "/books/synthetic-book", "/books/synthetic-book.html"),
            ("person", "/people/synthetic-person", "/people/synthetic-person.html"),
        )
        for kind, alias, target in cases:
            with (
                self.subTest(kind=kind),
                patch(
                    # A book's bare alias resolves by the canonical address it
                    # shortens, not by its (dated) source slug.
                    f"content.public_views.catalogue.{'book_at' if kind == 'book' else kind}",
                    return_value={"public_path": target},
                ),
            ):
                for source in (alias, f"{alias}/"):
                    response = self.client.get(f"{source}?{query}", follow=False)
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response["Location"], f"{target}?{query}")
                    self.assertEqual(response["Cache-Control"], "public, max-age=300")
                    head = self.client.head(f"{source}?{query}", follow=False)
                    self.assertEqual(head.status_code, 301)
                    self.assertEqual(head["Location"], f"{target}?{query}")
                    self.assertEqual(head.content, b"")

    def test_editorial_detail_aliases_fail_closed_for_unknown_records(self) -> None:
        cases = (
            ("article", "/blog/missing"),
            ("book", "/books/missing"),
            ("person", "/people/missing"),
            ("podcast", "/podcast/missing"),
        )
        for kind, path in cases:
            with (
                self.subTest(kind=kind),
                patch(
                    f"content.public_views.catalogue.{'book_at' if kind == 'book' else kind}",
                    return_value=None,
                ),
            ):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_retired_fused_podcast_spelling_redirects_to_the_canonical(self) -> None:
        path = "/podcast/s24e04-from-genai-pilots-to-production"
        canonical = "/podcast/s24/e04-from-genai-pilots-to-production"
        for source in (path, f"{path}/"):
            with self.subTest(source=source):
                response = self.client.get(source, follow=False)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], canonical)

        unknown = "/podcast/s99e99-no-such-episode"
        for source in (unknown, f"{unknown}/", "/podcast/no-such-episode.html"):
            with self.subTest(source=source):
                response = self.client.get(source, follow=False)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response.headers)

    def test_slack_route_and_alias_have_exact_method_and_query_contracts(self) -> None:
        query = "x=%2F&x=&q=A+B&q=A%20B"
        canonical = self.client.get("/slack")
        self.assertEqual(canonical.status_code, 200)
        self.assertContains(canonical, '<link rel="canonical" href="https://datatalks.club/slack">')
        self.assertContains(
            canonical, '<meta property="og:url" content="https://datatalks.club/slack">'
        )
        self.assertNotIn("datatalks.club/slack.html", visible_html(canonical))
        self.assertEqual(self.client.head("/slack").status_code, 200)

        legacy = self.client.get(f"/slack.html?{query}", follow=False)
        self.assertEqual(legacy.status_code, 301)
        self.assertEqual(legacy["Location"], f"/slack?{query}")
        self.assertNotContains(legacy, "Join our Slack", status_code=301)
        head = self.client.head(f"/slack.html?{query}", follow=False)
        self.assertEqual(head.status_code, 301)
        self.assertEqual(head["Location"], f"/slack?{query}")
        self.assertEqual(head.content, b"")
        final = self.client.get(f"/slack.html?{query}", follow=True)
        self.assertEqual(final.status_code, 200)
        self.assertEqual(final.redirect_chain, [(f"/slack?{query}", 301)])
        self.assertContains(final, '<link rel="canonical" href="https://datatalks.club/slack">')

        for path in ("/slack", "/slack.html"):
            with self.subTest(path=path):
                response = self.client.post(path)
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response["Allow"], "GET, HEAD")
                self.assertEqual(response["Cache-Control"], "no-store, max-age=0")
                self.assertEqual(response.content, b"")

    def test_slack_guidelines_alias_redirects_once_to_the_guidelines(self) -> None:
        query = "x=%2F&x=&q=A+B&q=A%20B"
        target = "/docs/general/guidelines/"
        for alias in ("/slack/guidelines.html", "/slack/guidelines", "/slack/guidelines/"):
            with self.subTest(alias=alias):
                legacy = self.client.get(f"{alias}?{query}", follow=False)
                self.assertEqual(legacy.status_code, 301)
                self.assertEqual(legacy["Location"], f"{target}?{query}")
                self.assertEqual(legacy["Cache-Control"], "public, max-age=300")
                head = self.client.head(f"{alias}?{query}", follow=False)
                self.assertEqual(head.status_code, 301)
                self.assertEqual(head["Location"], f"{target}?{query}")
                self.assertEqual(head.content, b"")
                final = self.client.get(f"{alias}?{query}", follow=True)
                self.assertEqual(final.status_code, 200)
                self.assertEqual(final.redirect_chain, [(f"{target}?{query}", 301)])
                self.assertContains(
                    final, f'<link rel="canonical" href="https://datatalks.club{target}">'
                )

                response = self.client.post(alias)
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response["Allow"], "GET, HEAD")
                self.assertEqual(response["Cache-Control"], "no-store, max-age=0")
                self.assertEqual(response.content, b"")

        # The alias is exact, not a catch-all: unlisted Slack paths stay real 404s.
        for path in ("/slack/other.html", "/slack/guidelines.html/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_lost_backlink_episode_aliases_have_exact_method_and_query_contracts(self) -> None:
        query = "x=%2F&x=&q=A+B&q=A%20B"
        cases = (
            (
                "/podcast/s03/e07-developer-personal-brand-learn-in-public",
                (
                    "/podcast/s03e07-market-yourself.html",
                    "/podcast/developer-personal-brand-learn-in-public.html",
                ),
            ),
            (
                "/podcast/s04/e01-from-software-engineer-to-machine-learning",
                (
                    "/podcast/s04e01-from-swe-to-ml.html",
                    "/podcast/from-software-engineer-to-machine-learning.html",
                ),
            ),
        )
        for target, aliases in cases:
            for alias in aliases:
                for method in ("GET", "HEAD"):
                    with self.subTest(alias=alias, method=method):
                        response = self.client.generic(method, f"{alias}?{query}")
                        self.assertEqual(response.status_code, 301)
                        self.assertEqual(response["Location"], f"{target}?{query}")
                        self.assertEqual(response["Cache-Control"], "public, max-age=300")
                        if method == "HEAD":
                            self.assertEqual(response.content, b"")
                response = self.client.post(alias)
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response["Allow"], "GET, HEAD")
                self.assertEqual(response["Cache-Control"], "no-store, max-age=0")
                self.assertEqual(response.content, b"")

                # These exact aliases do not introduce a broader historical route.
                for unlisted in (alias.removesuffix(".html"), f"{alias}/"):
                    with self.subTest(unlisted=unlisted):
                        self.assertEqual(self.client.get(unlisted).status_code, 404)

    def test_only_the_canonical_slack_path_is_public(self) -> None:
        """`/slack.html` is an alias to redirect from, never a page in its own right."""

        self.assertNotIn("/slack.html", public_paths())
        self.assertEqual(self.client.get("/slack").status_code, 200)
        self.assertEqual(self.client.get("/slack.html")["Location"], "/slack")

    def test_retired_faq_course_urls_redirect_to_the_faq_home(self) -> None:
        query = "utm_source=newsletter.diversifytech.com&utm_medium=referral"
        cases = (
            ("/faq/machine-learning-zoomcamp.html", "/courses/ml-zoomcamp/faq"),
            ("/faq/llm-zoomcamp.html", "/courses/llm-zoomcamp/faq"),
            ("/faq/machine-learning-zoomcamp/", "/courses/ml-zoomcamp/faq"),
        )
        for alias, target in cases:
            for method in ("GET", "HEAD"):
                with self.subTest(alias=alias, method=method):
                    response = self.client.generic(method, f"{alias}?{query}")
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response["Location"], f"{target}?{query}")
                    self.assertEqual(response["Cache-Control"], "public, max-age=300")
                    if method == "HEAD":
                        self.assertEqual(response.content, b"")
            post_response = self.client.post(alias)
            self.assertEqual(post_response.status_code, 405)
            self.assertEqual(post_response["Allow"], "GET, HEAD")
            self.assertEqual(post_response["Cache-Control"], "no-store, max-age=0")
            self.assertEqual(post_response.content, b"")
            final = self.client.get(alias, follow=True)
            self.assertEqual(final.status_code, 200)
            self.assertEqual(final.redirect_chain, [(target, 301)])
        refused = self.client.get("/faq/llm-zoomcamp.html?preview_token=secret", follow=False)
        self.assertEqual(refused.status_code, 400)
        self.assertNotIn("Location", refused.headers)
        for unknown in ("/faq/missing-course.html", "/faq/missing-course/"):
            with self.subTest(unknown=unknown):
                self.assertEqual(self.client.get(unknown).status_code, 404)

    def test_docs_and_faq_replace_legacy_slack_links_when_rendered(self) -> None:
        docs = self.client.get("/docs/general/slack/")
        self.assertEqual(docs.status_code, 200)
        self.assertNotIn("datatalks.club/slack.html", visible_html(docs))
        self.assertContains(docs, 'href="/slack"')

        faq = self.client.get("/courses/ml-zoomcamp/faq/slack-help")
        self.assertEqual(faq.status_code, 200)
        self.assertNotIn("datatalks.club/slack.html", visible_html(faq))

    def test_docs_and_faq_send_workspace_slack_links_to_the_slack_hub(self) -> None:
        docs = self.client.get("/docs/general/slack/")
        self.assertEqual(docs.status_code, 200)
        self.assertNotContains(docs, "app.slack.com")
        self.assertNotContains(docs, "datatalks-club.slack.com")
        self.assertNotContains(docs, 'href="https://datatalks.club/slack"')
        self.assertContains(docs, 'href="/slack"')
        self.assertContains(docs, 'href="https://slack.com/help/articles/205239967-Join-a-channel"')

        getting_started = self.client.get("/docs/courses/ml-zoomcamp/getting-started/")
        self.assertEqual(getting_started.status_code, 200)
        self.assertNotContains(getting_started, "app.slack.com")
        self.assertContains(getting_started, 'href="/slack"')

        for faq_path in (
            "/courses/ml-zoomcamp/faq/slack-help",
            "/courses/llm-zoomcamp/faq/slack-help",
        ):
            with self.subTest(faq_path=faq_path):
                faq = self.client.get(faq_path)
                self.assertEqual(faq.status_code, 200)
                self.assertNotContains(faq, "app.slack.com")
                self.assertNotContains(faq, "datatalks-club.slack.com")
                self.assertContains(faq, 'href="/slack"')

        untouched = self.client.get("/courses/de-zoomcamp/faq/resources")
        self.assertEqual(untouched.status_code, 200)
        self.assertContains(untouched, 'href="https://datatalks.club/docs/general/slack/"')

    def test_priority_seo_301_batch_aliases_redirect_permanently_and_preserve_query(self) -> None:
        query = "utm_source=newsletter.diversifytech.com&utm_medium=referral"
        cases = (
            (
                "/blog/ai-dev-tools-zoomcamp-2025-free-course-to-master-coding-assistants-agents-and-automation.html",
                "/blog/ai-dev-tools-zoomcamp.html",
            ),
            ("/courses/2021-winter-ml-zoomcamp.html", "/courses/ml-zoomcamp"),
            ("/slack.html**", "/slack"),
            ("/mlops-zoomcamp.html", "/courses/mlops-zoomcamp"),
            ("/courses/data-engineering-zoomcamp.html", "/courses/de-zoomcamp"),
            ("/blog/guide-to-", "/blog/guide-to-free-online-courses-at-datatalks-club.html"),
            (
                "/docs/courses/data-engineering-zoomcamp/resources/github/",
                "/docs/courses/data-engineering-zoomcamp/resources/",
            ),
            (
                "/podcast/s10e04-lessons-learned-about-data-&-ai-at-enterprises.html",
                "/podcast/s10/e04-scaling-enterprise-ai-mlops-data-first-strategy",
            ),
            (
                "/podcast/s09e03-getting-data-engineering-job-(summary-and-q&a).html",
                "/podcast/s09/e03-get-data-engineering-job-prep-and-interview",
            ),
            (
                "/podcast/s09e03-getting-data-engineering-job-%28summary-and-q%26a%29.html",
                "/podcast/s09/e03-get-data-engineering-job-prep-and-interview",
            ),
            (
                "/blog/ai-engineering-with-alexey.html",
                "/academy/guides/ai-engineering-vs-agentic-engineering/",
            ),
            ("/surveys/", "/courses"),
            ("/surveys/2025-2026/ml-mlops", "/courses"),
            (
                "/podcast/s21e09-from-theme-parks-to-tesla-building-data-products-that-work.html",
                "/events/428/from-theme-parks-to-tesla-building-data-products-that-work",
            ),
        )
        for alias, target in cases:
            for method in ("GET", "HEAD"):
                with self.subTest(alias=alias, method=method):
                    response = self.client.generic(method, f"{alias}?{query}")
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response["Location"], f"{target}?{query}")
                    self.assertEqual(response["Cache-Control"], "public, max-age=300")
                    if method == "HEAD":
                        self.assertEqual(response.content, b"")
            post_response = self.client.post(alias)
            self.assertEqual(post_response.status_code, 405)
            self.assertEqual(post_response["Allow"], "GET, HEAD")
            self.assertEqual(post_response["Cache-Control"], "no-store, max-age=0")


def visible_html(response) -> str:
    """The page without its JSON-LD, whose Club ``sameAs`` names /slack.html on purpose."""

    html = response.content.decode()
    return re.sub(r'<script type="application/ld\+json">.*?</script>', "", html, flags=re.DOTALL)
