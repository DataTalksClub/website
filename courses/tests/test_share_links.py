"""The one share-to-X helper: endpoint, encoding, account tag and length."""

from datetime import date
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase

from courses.share_links import (
    X_LINK_LENGTH,
    X_POST_LIMIT,
    course_share_text,
    x_post_length,
    x_share_url,
)

COURSE_URL = "https://datatalks.club/courses/ml-zoomcamp/2027"


class XShareUrlTests(SimpleTestCase):
    def test_uses_the_x_post_intent(self):
        url = x_share_url("Hello")

        self.assertTrue(url.startswith("https://x.com/intent/post?"))
        self.assertNotIn("twitter.com", url)

    def test_text_and_url_are_percent_encoded_and_round_trip(self):
        text = "I'm learning A & B: 100% free? #yes @DataTalksClub https://x.test/a?b=1&c=2"

        url = x_share_url(text, "https://example.test/s/a b?x=1&y=2")
        query = urlsplit(url).query

        self.assertNotIn(" ", url)
        self.assertNotIn("+", query)
        self.assertIn("%26", query)
        params = parse_qs(query)
        self.assertEqual(params["text"], [text])
        self.assertEqual(params["url"], ["https://example.test/s/a b?x=1&y=2"])

    def test_without_a_url_there_is_no_url_parameter(self):
        self.assertNotIn("url=", x_share_url("Just text"))


class CourseShareTextTests(SimpleTestCase):
    def test_upcoming_cohort_names_its_start_date_and_tags_the_account(self):
        text = course_share_text(
            course_title="Machine Learning Zoomcamp",
            course_url=COURSE_URL,
            start_date=date(2027, 9, 6),
            today=date(2027, 8, 1),
        )

        self.assertEqual(
            text,
            "I just signed up for Machine Learning Zoomcamp by @DataTalksClub: free, "
            f"hands-on, starts Sep 6. Join me: {COURSE_URL}",
        )
        self.assertNotIn("DataTalks.Club", text)

    def test_running_cohort_says_the_learner_is_in_it(self):
        for start in (date(2027, 9, 6), None):
            with self.subTest(start=start):
                text = course_share_text(
                    course_title="Machine Learning Zoomcamp",
                    course_url=COURSE_URL,
                    start_date=start,
                    today=date(2027, 10, 1),
                )
                self.assertEqual(
                    text,
                    "I'm learning Machine Learning Zoomcamp with @DataTalksClub, free and "
                    f"hands-on. Join me: {COURSE_URL}",
                )

    def test_the_url_parameter_is_the_link_shared(self):
        invite = "https://datatalks.club/courses/ml-zoomcamp/2027?invite=abc123"

        text = course_share_text(
            course_title="ML", course_url=invite, start_date=None, today=date(2027, 1, 1)
        )

        self.assertTrue(text.endswith(f"Join me: {invite}"))

    def test_a_long_title_is_shortened_to_fit_x_and_keeps_the_url(self):
        long_url = COURSE_URL + "/" + "x" * 200

        text = course_share_text(
            course_title="A" * 400,
            course_url=long_url,
            start_date=date(2027, 9, 6),
            today=date(2027, 8, 1),
        )

        self.assertLessEqual(x_post_length(text), X_POST_LIMIT)
        self.assertTrue(text.endswith(long_url))
        self.assertIn("@DataTalksClub", text)
        self.assertIn("…", text)

    def test_x_counts_every_link_as_one_short_link(self):
        self.assertEqual(x_post_length(f"Go {COURSE_URL}"), 3 + X_LINK_LENGTH)
