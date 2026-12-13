"""Every retired address in the 6 Dec 2026 lost-backlink map 301s once to its target.

``LOST_URL_MAP`` is the reviewed map (``target-map-2026-12-06.csv``: 36 clean
full-map LOST rows and 21 podwiki 404s).  The request tests back the catalogue
with exactly the records the targets name, so a pattern rule only passes when it
recovers the record from the retired slug itself.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from unittest import mock

from community_base.content_sync.models import ContentSource
from django.test import SimpleTestCase, TestCase, override_settings

from content.catalogue import EDITORIAL_SOURCE_SLUG
from content.catalogue_metadata import build_catalogue_metadata
from content.legacy_redirects import (
    article_target,
    book_public_slug_candidates,
    book_target,
    person_target,
    podcast_title_target,
)
from content.models import SyncedDocument

LOST_URL_MAP: tuple[tuple[str, str], ...] = (
    ("/blog/hello-world.html", "/blog"),
    (
        "/blog/tab-1-how-to-build-blood-cell-classifier-for-cancer-prediction-case-study-from-ml-zoomcamp.html",
        "/blog/how-to-build-blood-cell-classifier-for-cancer-prediction-case-study-from-ml-zoomcamp.html",
    ),
    (
        "/blog/tab-1-ultimate-list-of-20-free-online-courses-on-machine-learning.html",
        "/blog/free-machine-learning-courses.html",
    ),
    (
        "/blog/tab-2-building-discipline-in-machine-learning-with-ml-zoomcamp.html",
        "/blog/building-discipline-in-machine-learning-with-ml-zoomcamp.html",
    ),
    (
        "/blog/ultimate-list-of-20-free-online-courses-on-machine-learning.html",
        "/blog/free-machine-learning-courses.html",
    ),
    (
        "/books/20210125-deep-learning-structured-data.html",
        "/books/deep-learning-structured-data.html",
    ),
    ("/books/20210517-learning-tensorflow-js.html", "/books/learning-tensorflow-js.html"),
    (
        "/books/20220314-data-engineering-with-apache-spark,-delta-lake,-and-lakehouse.html",
        "/books/data-engineering-with-apache-spark-delta-lake-and-lakehouse.html",
    ),
    ("/books/20220704-data-mesh.html", "/wiki/data-mesh"),
    (
        "/books/20220718-hands-on-data-analysis-with-pandas---second-edition.html",
        "/books/hands-on-data-analysis-with-pandas.html",
    ),
    ("/books/20240325-understanding-etl.html", "/books/understanding-etl.html"),
    ("/index.html", "/"),
    ("/people/abouzarabbaspour.html", "/people"),
    ("/people/andrewp-mcmahon.html", "/people/andrewmcmahon.html"),
    ("/people/emilidral.html", "/people"),
    ("/people/haggopdippel.html", "/people/hagopdippel.html"),
    ("/people/sofiiahordiienko.html", "/people"),
    ("/people/tanyawold.html", "/people/tanyabergerwolf.html"),
    (
        "/podcast/build-and-scale-ai-data-products-with-mlops.html",
        "/podcast/s07/e03-building-and-scaling-ai-data-products-with-mlops",
    ),
    (
        "/podcast/build-and-scale-data-engineering-systems-for-fraud-detection.html",
        "/podcast/s15/e09-building-and-scaling-data-engineering-systems-for-fraud-detection",
    ),
    ("/podcast/build-data-team.html", "/podcast/s01/e03-building-data-team"),
    (
        "/podcast/build-explainable-and-actionable-ai-ml-systems.html",
        "/podcast/s14/e09-building-explainable-and-actionable-ai-ml-systems",
    ),
    ("/podcast/data-centric.html", "/podcast/s12/e03-data-centric-ai"),
    (
        "/podcast/from-marketing-to-product-owner-in-search.html",
        "/events/199/from-marketing-to-product-owner-in-search",
    ),
    (
        "/podcast/hire-and-manage-data-science-teams-in-b2b-saas.html",
        "/podcast/s11/e02-hiring-and-managing-data-science-teams-in-b2b-saas",
    ),
    (
        "/podcast/learn-machine-learning-self-taught-bioinformatics.html",
        "/podcast/s13/e07-learning-machine-learning-self-taught-bioinformatics",
    ),
    (
        "/podcast/s12e08-journey-of-data-generalist-from-bioinformatics-to-freelancing.html",
        "/events/151/the-journey-of-a-data-generalist-from-bioinformatics-to",
    ),
    (
        "/podcast/s16e04-from-marketing-to-product-owner-in-search.html",
        "/events/199/from-marketing-to-product-owner-in-search",
    ),
    (
        "/podcast/scale-data-engineering-teams-self-service-platforms.html",
        "/podcast/s10/e05-scaling-data-engineering-teams-self-service-platforms",
    ),
    (
        "/podcast/scale-enterprise-ai-mlops-data-first-strategy.html",
        "/podcast/s10/e04-scaling-enterprise-ai-mlops-data-first-strategy",
    ),
    ("/podcast/solo-data-scientist.html", "/podcast/s05/e04-solopreneur-data-scientist"),
    (
        "/podcast/solopreneurship-for-developers-and-data-professionals.html",
        "/podcast/s06/e01-solopreneur-developer-and-data-professional",
    ),
    (
        "/podcast/tech-mentoring-how-to-find-and-become-a-mentor.md.html",
        "/podcast/s01/e05-mentoring-in-tech-how-to-find-and-become-a-mentor",
    ),
    (
        "/podcast/theme-park-crowd-modeling-to-tesla-full-stack-data-engineering.html",
        "/events/428/from-theme-parks-to-tesla-building-data-products-that-work",
    ),
    ("/support.html", "/slack"),
    ("/tools.html", "/wiki"),
    ("/podwiki/guides/machine-learning-zoomcamp/", "/wiki/machine-learning"),
    (
        "/podwiki/guides/best-data-engineering-course/",
        "/wiki/data-engineering",
    ),
    (
        "/podwiki/how-tos/airflow-docker-compose/",
        "/blog/how-to-setup-lightweight-local-version-for-airflow.html",
    ),
    ("/podwiki/guides/data-product-manager-role/", "/wiki/data-product-manager"),
    ("/podwiki/wiki/search-rag-and-knowledge-systems/", "/wiki/llm-rag-production-roadmap"),
    ("/podwiki/guides/data-engineering-podcast/", "/podcast"),
    ("/podwiki/guides/data-engineering-course/", "/wiki/data-engineering"),
    ("/podwiki/wiki/ai-agents/", "/wiki/agent-engineering"),
    (
        "/podwiki/guides/fundamentals-of-data-engineering/",
        "/books/fundamentals-of-data-engineering.html",
    ),
    ("/podwiki/wiki/rag/", "/wiki/llm-rag-production-roadmap"),
    ("/podwiki/wiki/data-engineering-courses/", "/wiki/data-engineering"),
    ("/podwiki/guides/mlops-courses/", "/wiki/mlops"),
    ("/podwiki/wiki/career-transition/", "/wiki/career-transitions-in-data"),
    (
        "/podwiki/guides/interpretable-machine-learning/",
        "/books/interpretable-machine-learning.html",
    ),
    ("/podwiki/guides/data-scientist/", "/wiki/data-science-careers"),
    ("/podwiki/wiki/data-observability/", "/wiki/data-observability-for-data-engineering"),
    ("/podwiki/guides/mlops-frameworks/", "/wiki/mlops-tools"),
    ("/podwiki/guides/free-data-engineering-course/", "/wiki/data-engineering"),
    ("/podwiki/guides/airflow/", "/wiki/apache-airflow"),
    (
        "/podwiki/podcasts/theme-park-crowd-modeling-to-tesla-full-stack-data-engineering/",
        "/events/428/from-theme-parks-to-tesla-building-data-products-that-work",
    ),
    ("/podwiki/guides/analytics-engineer/", "/wiki/analytics-engineering"),
)

_EPISODE_PATH = re.compile(r"/podcast/s(?P<season>[0-9]+)/e(?P<episode>[0-9]+)-(?P<slug>.+)\Z")


def _published_targets() -> dict[str, list[dict]]:
    """Catalogue records for exactly the article, book, people and episode targets."""

    targets = {target for _, target in LOST_URL_MAP}
    held: dict[str, list[dict]] = {"article": [], "book": [], "person": [], "podcast": []}
    for target in sorted(targets):
        if match := re.fullmatch(r"/blog/(?P<slug>.+)\.html", target):
            held["article"].append({"slug": match["slug"], "public_path": target})
        elif match := re.fullmatch(r"/books/(?P<slug>.+)\.html", target):
            held["book"].append({"slug": f"20200101-{match['slug']}", "public_path": target})
        elif match := re.fullmatch(r"/people/(?P<slug>.+)\.html", target):
            held["person"].append({"slug": match["slug"], "public_path": target})
        elif match := _EPISODE_PATH.fullmatch(target):
            held["podcast"].append(
                {
                    "slug": match["slug"],
                    "public_path": target,
                    "season": int(match["season"]),
                    "episode": int(match["episode"]),
                }
            )
    return held


@contextmanager
def _catalogue_holding_the_targets() -> Iterator[None]:
    held = _published_targets()

    def by_slug(kind: str):
        return lambda slug: next((r for r in held[kind] if r["slug"] == slug), None)

    def book_at(path: str) -> dict | None:
        return next((r for r in held["book"] if r["public_path"] == path), None)

    with ExitStack() as stack:
        for name, replacement in (
            ("article", by_slug("article")),
            ("person", by_slug("person")),
            ("book", by_slug("book")),
            ("book_at", book_at),
        ):
            stack.enter_context(mock.patch(f"content.catalogue.{name}", replacement))
        yield


class LostUrlMapTests(TestCase):
    podcast_source: ContentSource

    @classmethod
    def setUpTestData(cls) -> None:
        cls.podcast_source = ContentSource.objects.get(slug=EDITORIAL_SOURCE_SLUG)
        SyncedDocument.objects.filter(source=cls.podcast_source, content_kind="podcast").delete()
        for record in _published_targets()["podcast"]:
            cls.publish_episode(record)

    @classmethod
    def publish_episode(cls, record: dict) -> None:
        slug = record["slug"]
        SyncedDocument.objects.create(
            source=cls.podcast_source,
            content_kind="podcast",
            stable_key=slug,
            slug=slug,
            title=slug,
            public_path=record["public_path"],
            source_path=f"podcast/{slug}.md",
            checksum="a" * 64,
            record=record,
            catalogue_metadata=build_catalogue_metadata("podcast", record),
        )

    def test_the_map_is_the_reviewed_57_rows(self) -> None:
        self.assertEqual(len(LOST_URL_MAP), 57)
        self.assertEqual(len({old for old, _ in LOST_URL_MAP}), 57)

    def test_every_retired_address_redirects_once_to_its_target_and_keeps_the_query(
        self,
    ) -> None:
        with _catalogue_holding_the_targets():
            for old, target in LOST_URL_MAP:
                for method in ("GET", "HEAD"):
                    with self.subTest(old=old, method=method):
                        response = self.client.generic(method, old, follow=False)
                        self.assertEqual(response.status_code, 301)
                        self.assertEqual(response["Location"], target)
                        queried = self.client.generic(method, f"{old}?utm_source=x", follow=False)
                        self.assertEqual(queried.status_code, 301)
                        self.assertEqual(queried["Location"], f"{target}?utm_source=x")

    def test_no_target_is_itself_a_retired_address(self) -> None:
        """A target that were also a source would make the redirect a chain."""

        olds = {old for old, _ in LOST_URL_MAP}
        for old, target in LOST_URL_MAP:
            with self.subTest(old=old):
                self.assertNotIn(target, olds)

    def test_published_records_win_over_every_rule(self) -> None:
        """A published source slug wins over the alias and title rules."""

        canonical = "/podcast/s99/e01-build-data-team"
        self.publish_episode(
            {
                "slug": "build-data-team",
                "public_path": canonical,
                "season": 99,
                "episode": 1,
            }
        )
        response = self.client.get("/podcast/build-data-team.html", follow=False)
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], canonical)

    def test_unmapped_retired_addresses_stay_real_404s(self) -> None:
        with _catalogue_holding_the_targets():
            for path in (
                "/blog/tab-1-no-such-post.html",
                "/blog/no-such-post.html",
                "/books/20200101-no-such-book.html",
                "/books/20200101-no-such-book---second-edition.html",
                "/people/no-such-person.html",
                "/podcast/build-no-such-episode.html",
                "/podwiki/guides/retired-guide/",
                "/podwiki/podcasts/retired-episode/",
            ):
                with self.subTest(path=path):
                    response = self.client.get(path, follow=False)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn("Location", response.headers)


class PatternRuleTests(SimpleTestCase):
    def test_a_draft_tab_prefix_resolves_to_the_published_post(self) -> None:
        def published(slug: str) -> str | None:
            return f"/blog/{slug}.html" if slug == "live-post" else None

        self.assertEqual(article_target("tab-3-live-post", published), "/blog/live-post.html")
        self.assertIsNone(article_target("tab-3-gone-post", published))
        self.assertIsNone(article_target("live-post-without-a-tab", published))

    def test_a_renamed_person_resolves_through_the_catalogue_and_a_removed_one_to_the_hub(
        self,
    ) -> None:
        def published(slug: str) -> str | None:
            return f"/people/{slug}.html" if slug == "hagopdippel" else None

        self.assertEqual(person_target("haggopdippel", published), "/people/hagopdippel.html")
        self.assertEqual(person_target("emilidral", published), "/people")
        # A renamed person whose successor is no longer published is a 404, not the hub.
        self.assertIsNone(person_target("tanyawold", published))
        self.assertIsNone(person_target("unknown", published))

    def test_a_dated_book_drops_its_date_punctuation_and_edition(self) -> None:
        self.assertEqual(
            book_public_slug_candidates("20220718-hands-on-pandas---second-edition"),
            (
                "hands-on-pandas---second-edition",
                "hands-on-pandas-second-edition",
                "hands-on-pandas",
            ),
        )
        self.assertEqual(
            book_public_slug_candidates("20220314-spark,-delta-lake,-and-lakehouse"),
            ("spark,-delta-lake,-and-lakehouse", "spark-delta-lake-and-lakehouse"),
        )
        live = {"/books/hands-on-pandas.html", "/books/second-edition-is-the-title.html"}

        def published_at(path: str) -> str | None:
            return path if path in live else None

        self.assertEqual(
            book_target("19990101-hands-on-pandas---second-edition", published_at),
            "/books/hands-on-pandas.html",
        )
        # The literal slug wins over the edition-stripped one.
        self.assertEqual(
            book_target("19990101-second-edition-is-the-title", published_at),
            "/books/second-edition-is-the-title.html",
        )
        self.assertIsNone(book_target("19990101-missing", published_at))

    def test_an_imperative_podcast_title_finds_the_one_gerund_episode(self) -> None:
        paths = (
            "/podcast/s01/e03-building-data-team",
            "/podcast/s02/e01-scaling-ml",
            "/podcast/s02/e02-scale-ml",
        )
        self.assertEqual(
            podcast_title_target("build-data-team", paths), "/podcast/s01/e03-building-data-team"
        )
        # Two episodes stem alike: ambiguous, so no redirect.
        self.assertIsNone(podcast_title_target("scale-ml", paths))
        self.assertIsNone(podcast_title_target("build-another-team", paths))


class Phase1DeadUrlRedirectsTests(TestCase):
    @override_settings(
        ALLOWED_HOSTS=["datatalks.club", "testserver"],
        APEX_CUTOVER_ENABLED=True,
    )
    def test_all_54_dead_urls_redirect_in_one_hop_without_noindex(self) -> None:
        from content.phase1_301_redirects import PHASE1_301_REDIRECTS

        self.assertEqual(len(PHASE1_301_REDIRECTS), 54)
        for source_path, expected_target in PHASE1_301_REDIRECTS:
            with self.subTest(source_path=source_path):
                response = self.client.get(source_path, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], expected_target)
                self.assertNotIn("X-Robots-Tag", response)
