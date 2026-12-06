"""Heading fragment ids match the links editorial tables of contents were written with."""

from __future__ import annotations

from django.test import SimpleTestCase

from content.projection_helpers import _slugify


class HeadingSlugTests(SimpleTestCase):
    def test_an_apostrophe_joins_its_word(self) -> None:
        # The Data Engineering Zoomcamp article's table of contents links to
        # these two; the old `what-s` / `you-ll` ids left both links dead.
        self.assertEqual(
            _slugify("Zoomcamp vs. Bootcamp: What's the Difference?"),
            "zoomcamp-vs-bootcamp-whats-the-difference",
        )
        self.assertEqual(
            _slugify("Course Curriculum: What You’ll Learn in the Data Engineering Zoomcamp"),
            "course-curriculum-what-youll-learn-in-the-data-engineering-zoomcamp",
        )
        self.assertEqual(_slugify("Don&#39;t panic"), "dont-panic")

    def test_other_punctuation_still_separates_words(self) -> None:
        self.assertEqual(
            _slugify("Batch / Streaming: Kafka & Spark"), "batch-streaming-kafka-spark"
        )
        self.assertEqual(_slugify("!!!"), "section")
