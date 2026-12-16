"""The one share-to-X helper: endpoint, encoding, one draft, one link.

:func:`course_share_text` is the single draft for both "Share on X" buttons
(the checklist's share step and the invite panel); these tests pin the
learner voice, the preserved start date, the truthful topic fallbacks and
the no-duplicate-link contract, decoding the actual intent URLs.
"""

from datetime import date
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

from django.test import SimpleTestCase, TestCase

from courses.models import Cohort
from courses.services.invite_links import InviteLink
from courses.share_links import (
    X_LINK_LENGTH,
    X_POST_LIMIT,
    course_share_text,
    course_share_topics,
    x_post_length,
    x_share_url,
)
from courses.views.cohort_setup import cohort_setup_steps
from courses.views.course_page_context import _point_share_step_at_invite

COURSE_URL = "https://datatalks.club/courses/ml-zoomcamp/2027"
PERSONAL_URL = f"{COURSE_URL}?ref=ab234567"
GENMEDIA_TOPICS = course_share_topics("production-ai-agents-generative-media")
GENMEDIA_TITLE = "Production AI Agents for Generative Media"

#: The owner's preferred running-course draft (intake 2026-12-16), verified
#: against the live syllabus page on the same day.
OWNER_RUNNING_DRAFT = (
    f"I'm joining {GENMEDIA_TITLE} with @DataTalksClub. It's a free, hands-on course "
    "on building AI agents that run image, video and audio models on serverless GPUs.\n\nJoin me:"
)


def decode_intent(intent_url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(intent_url).query)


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
    def test_the_running_genmedia_draft_is_the_owner_copy(self):
        text = course_share_text(
            course_title=GENMEDIA_TITLE,
            start_date=date(2026, 9, 1),
            today=date(2026, 12, 16),
            topics=GENMEDIA_TOPICS,
        )

        self.assertEqual(text, OWNER_RUNNING_DRAFT)
        self.assertLessEqual(x_post_length(text, PERSONAL_URL), X_POST_LIMIT)

    def test_an_upcoming_cohort_names_its_start_date_and_tags_the_account(self):
        text = course_share_text(
            course_title="Machine Learning Zoomcamp",
            start_date=date(2027, 9, 6),
            today=date(2027, 8, 1),
            topics=course_share_topics("ml-zoomcamp"),
        )

        self.assertEqual(
            text,
            "I just signed up for Machine Learning Zoomcamp by @DataTalksClub. "
            "It's a free, hands-on course on building, evaluating and deploying machine "
            "learning models, from regression to deep learning, starting Sep 6.\n\nJoin me:",
        )
        self.assertNotIn("DataTalks.Club", text)

    def test_a_running_cohort_says_the_learner_is_in_it(self):
        for start in (date(2027, 9, 6), None):
            with self.subTest(start=start):
                text = course_share_text(
                    course_title="Machine Learning Zoomcamp",
                    start_date=start,
                    today=date(2027, 10, 1),
                    topics=course_share_topics("ml-zoomcamp"),
                )
                self.assertTrue(text.startswith("I'm joining Machine Learning Zoomcamp"))
                self.assertNotIn("Sep 6", text)

    def test_an_unknown_course_falls_back_to_truthful_no_topic_sentences(self):
        with self.subTest("running"):
            text = course_share_text(
                course_title="Deep Dive",
                start_date=None,
                today=date(2027, 10, 1),
                topics=course_share_topics("deep-dive"),
            )
            self.assertEqual(
                text,
                "I'm joining Deep Dive with @DataTalksClub. "
                "It's a free, hands-on course.\n\nJoin me:",
            )
        with self.subTest("upcoming"):
            text = course_share_text(
                course_title="Deep Dive",
                start_date=date(2027, 10, 3),
                today=date(2027, 10, 1),
                topics="",
            )
            self.assertEqual(
                text,
                "I just signed up for Deep Dive by @DataTalksClub. "
                "It's a free, hands-on course starting Oct 3.\n\nJoin me:",
            )

    def test_the_text_carries_no_link_so_the_share_shows_it_once(self):
        invite = "https://datatalks.club/courses/ml-zoomcamp/2027?invite=abc123"
        for start in (date(2027, 9, 6), None):
            for topics in (GENMEDIA_TOPICS, ""):
                with self.subTest(start=start, topics=bool(topics)):
                    text = course_share_text(
                        course_title="Machine Learning Zoomcamp",
                        start_date=start,
                        today=date(2027, 10, 1),
                        topics=topics,
                    )
                    self.assertNotIn("http", text)
                    self.assertTrue(text.endswith("\n\nJoin me:"))
                    # One link, counted once, in the intent's url parameter.
                    self.assertLessEqual(x_post_length(text, invite), X_POST_LIMIT)
                    params = decode_intent(x_share_url(text, invite))
                    self.assertEqual(params["text"], [text])
                    self.assertEqual(params["url"], [invite])
                    self.assertEqual(x_post_length(text), x_post_length(text, invite) - 24)

    def test_a_long_title_drops_sentences_before_it_is_cut_at_a_word(self):
        long_title = "An Uncommonly Long " + "Word " * 9 + "Title Name"
        long_title = (long_title + " " + "x" * 140)[:200]
        self.assertEqual(len(long_title), 200)
        text = course_share_text(
            course_title=long_title,
            start_date=date(2027, 9, 6),
            today=date(2027, 8, 1),
            topics=GENMEDIA_TOPICS,
        )

        self.assertLessEqual(x_post_length(text, PERSONAL_URL), X_POST_LIMIT)
        self.assertNotIn("…", text)
        self.assertIn("Sep 6", text)
        self.assertIn("@DataTalksClub", text)
        self.assertTrue(text.endswith("\n\nJoin me:"))

    def test_a_running_long_title_keeps_the_full_title_without_a_cut(self):
        long_title = "A " + "word " * 39 + "End"
        text = course_share_text(
            course_title=long_title,
            start_date=date(2027, 9, 6),
            today=date(2027, 10, 1),
            topics=GENMEDIA_TOPICS,
        )

        self.assertIn(long_title, text)
        self.assertNotIn("…", text)
        self.assertLessEqual(x_post_length(text, PERSONAL_URL), X_POST_LIMIT)
        self.assertTrue(text.endswith("with @DataTalksClub.\n\nJoin me:"))

    def test_x_counts_every_link_as_one_short_link(self):
        self.assertEqual(x_post_length(f"Go {COURSE_URL}"), 3 + X_LINK_LENGTH)


class ChecklistEntryPointTests(TestCase):
    """The checklist share step, decoded: one draft, the link in the url param."""

    def setUp(self):
        self.cohort = Cohort.objects.create(
            slug="ml-zoomcamp-2027",
            title="Machine Learning Zoomcamp 2027",
            start_date=date(2027, 9, 6),
        )
        self.user = SimpleNamespace(home_dismissals={})

    def test_the_share_step_decodes_to_one_draft_and_the_personal_link(self):
        steps = cohort_setup_steps(self.user, self.cohort, share_url=PERSONAL_URL)
        share = next(step for step in steps if step.key == "share")

        params = decode_intent(share.action_url)
        self.assertEqual(params["url"], [PERSONAL_URL])
        text = params["text"][0]
        self.assertNotIn("http", text)
        self.assertTrue(text.endswith("\n\nJoin me:"))
        self.assertIn("@DataTalksClub", text)
        self.assertIn("Sep 6", text)
        self.assertLessEqual(x_post_length(text, PERSONAL_URL), X_POST_LIMIT)

    def test_the_share_step_draft_equals_the_invite_panels_draft(self):
        """The share step reuses the panel's one intent; editions cannot fork the post.

        The panel's draft is built from the family's promoted edition, whose
        start date can differ from the edition the page shows; regenerating a
        draft from the viewed cohort would put two different posts on one
        page.  The step therefore points at ``invite_link.x_share_url``
        verbatim.
        """

        steps = cohort_setup_steps(self.user, self.cohort, share_url=PERSONAL_URL)
        step = next(step for step in steps if step.key == "share")
        # The step's own fallback draft (built from the viewed edition) and
        # the panel's draft (built from the promoted edition) genuinely name
        # different dates: the page really holds two candidate posts.
        panel_text = course_share_text(
            course_title=self.cohort.title,
            start_date=date(2027, 12, 5),
            today=date(2027, 8, 1),
            topics=course_share_topics("ml-zoomcamp"),
        )
        self.assertNotEqual(decode_intent(step.action_url)["text"][0], panel_text)

        link = InviteLink(
            url=PERSONAL_URL,
            course_title=self.cohort.title,
            share_text=panel_text,
            x_share_url=x_share_url(panel_text, PERSONAL_URL),
            joined_count=1,
        )
        setup_context = {"cohort_setup": {"steps": steps}}
        _point_share_step_at_invite(setup_context, link)
        pointed = next(
            step for step in setup_context["cohort_setup"]["steps"] if step.key == "share"
        )

        self.assertEqual(pointed.action_url, link.x_share_url)
        params = decode_intent(pointed.action_url)
        self.assertEqual(params["text"], [panel_text])
        self.assertEqual(params["url"], [PERSONAL_URL])
        self.assertTrue(panel_text.endswith("\n\nJoin me:"))
