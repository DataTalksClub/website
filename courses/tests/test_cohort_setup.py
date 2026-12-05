"""The cohort page's "Get set up" list (owner feedback 2026-12-06)."""

from urllib.parse import parse_qs, urlsplit

from django.apps import apps
from django.contrib.auth import get_user_model
from django.urls import reverse

from courses.tests.course_view_base import CourseDetailViewTestBase, credentials


class CohortSetupTests(CourseDetailViewTestBase):
    def page(self):
        return self.client.get(self.course_url()).content.decode()

    def setup_card(self, body):
        start = body.index('<section class="cohort-setup"')
        return body[start : body.index("</section>", start)]

    def test_an_enrolled_learner_gets_the_three_steps_above_the_assignments(self):
        self.client.login(**credentials)
        body = self.page()
        card = self.setup_card(body)

        self.assertIn('id="cohort-setup-heading">Get set up</h2>', card)
        for step in ("slack", "youtube", "share"):
            with self.subTest(step=step):
                self.assertIn(f'data-setup-step="{step}"', card)
        self.assertIn("0 of 3 done", card)
        self.assertLess(body.index('class="cohort-setup"'), body.index('id="homework-heading"'))
        self.assertGreater(body.index('class="cohort-setup"'), body.index('class="cohort-tabs"'))

    def test_the_share_step_is_an_x_post_naming_the_course_and_account(self):
        self.client.login(**credentials)
        card = self.setup_card(self.page())

        hrefs = [part.split('"')[0] for part in card.split('href="')[1:]]
        share = next(href for href in hrefs if href.startswith("https://x.com/intent/post?"))
        text = parse_qs(urlsplit(share.replace("&amp;", "&")).query)["text"][0]
        self.assertIn("@DataTalksClub", text)
        self.assertIn(self.course.course.title, text)
        self.assertIn(
            reverse("cohort", args=[self.course.course.slug, self.course.identifier]), text
        )
        self.assertIn(">Share on X</a>", card)
        self.assertNotIn("twitter.com", card)

    def test_anonymous_and_outside_readers_get_no_setup_list(self):
        self.assertNotIn('class="cohort-setup"', self.page())

        outsider = get_user_model().objects.create_user(
            username="outsider", email="outsider@example.test", password="pw-12345"
        )
        self.client.force_login(outsider)
        self.assertNotIn('class="cohort-setup"', self.page())

    def test_a_slack_member_sees_slack_done(self):
        membership = apps.get_model("slack_access", "Membership")
        membership.objects.create(user=self.user, slack_user_id="U123")
        self.client.login(**credentials)
        card = self.setup_card(self.page())

        slack_start = card.index('data-setup-step="slack"')
        slack_row = card[slack_start : card.index('data-setup-step="youtube"')]
        self.assertIn('<span class="mono-note">Done</span>', slack_row)
        self.assertIn("1 of 3 done", card)

    def test_marking_a_step_done_returns_to_the_cohort_page(self):
        self.client.login(**credentials)

        response = self.client.post(
            reverse("dismiss_home_item"),
            {"key": "course_setup_youtube_done", "return_to": self.course_url()},
        )

        self.assertRedirects(response, self.course_url(), fetch_redirect_response=False)
        self.assertIn("1 of 3 done", self.setup_card(self.page()))

    def test_the_list_hides_once_every_step_is_done_or_it_is_dismissed(self):
        self.user.home_dismissals = {
            "getting_started_slack_done": True,
            "course_setup_youtube_done": True,
            "course_setup_share_done": True,
        }
        self.user.save(update_fields=["home_dismissals"])
        self.client.login(**credentials)
        self.assertNotIn('class="cohort-setup"', self.page())

        self.user.home_dismissals = {"course_setup_dismissed": True}
        self.user.save(update_fields=["home_dismissals"])
        self.assertNotIn('class="cohort-setup"', self.page())
