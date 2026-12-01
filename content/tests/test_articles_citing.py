"""The reverse links a wiki topic or docs page draws from the articles that cite it."""

from __future__ import annotations

from unittest import mock

from django.test import SimpleTestCase

from content import topic_reading


def _article(path: str, *texts: str) -> dict:
    return {
        "public_path": path,
        "blocks": [{"kind": "paragraph", "text": text} for text in texts],
    }


class ArticlesCitingTests(SimpleTestCase):
    def setUp(self) -> None:
        topic_reading._citations_cache = None
        self.addCleanup(setattr, topic_reading, "_citations_cache", None)

    def _citing(self, records: tuple[dict, ...], path: str) -> tuple[str, ...]:
        with mock.patch.object(topic_reading.catalogue, "articles", return_value=records):
            return topic_reading.articles_citing(path)

    def test_markdown_and_html_links_to_wiki_and_docs_are_both_found(self) -> None:
        records = (
            _article(
                "/blog/free-data-engineering-courses.html",
                "See the [roadmap](/wiki/data-engineer-roadmap#start).",
                '<td><a href="https://datatalks.club/docs/courses/data-engineering-zoomcamp/">'
                "docs</a></td>",
            ),
            _article("/blog/other.html", "Nothing here but [a post](/blog/x.html)."),
        )

        self.assertEqual(
            self._citing(records, "/wiki/data-engineer-roadmap"),
            ("/blog/free-data-engineering-courses.html",),
        )
        self.assertEqual(
            self._citing(records, "/docs/courses/data-engineering-zoomcamp/"),
            ("/blog/free-data-engineering-courses.html",),
        )
        self.assertEqual(self._citing(records, "/wiki/mlops-roadmap"), ())

    def test_each_article_is_listed_once_in_catalogue_order(self) -> None:
        records = (
            _article("/blog/new.html", "[a](/wiki/mlops) and again [b](/wiki/mlops)"),
            _article("/blog/old.html", "[c](/wiki/mlops)"),
        )

        self.assertEqual(self._citing(records, "/wiki/mlops"), ("/blog/new.html", "/blog/old.html"))

    def test_a_prefix_of_another_slug_does_not_match(self) -> None:
        records = (_article("/blog/a.html", "[a](/wiki/mlops-roadmap)"),)

        self.assertEqual(self._citing(records, "/wiki/mlops"), ())
