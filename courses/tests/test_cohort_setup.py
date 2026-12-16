"""The cohort page's "Your first steps" list (owner feedback 2026-12-06, 2026-12-09)."""

from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.apps import apps
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils.html import escape

from courses.services.invite_links import InviteLink
from courses.tests.course_view_base import CourseDetailViewTestBase, credentials
from courses.views.cohort_setup import cohort_course_url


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

        self.assertIn('id="cohort-setup-heading">Your first steps</h2>', card)
        self.assertNotIn("Get set up", card)
        for step in ("slack", "youtube", "share"):
            with self.subTest(step=step):
                self.assertIn(f'data-setup-step="{step}"', card)
        self.assertIn("0 of 3 done", card)
        self.assertLess(body.index('class="cohort-setup"'), body.index('id="homework-heading"'))
        self.assertGreater(body.index('class="cohort-setup"'), body.index('class="cohort-tabs"'))

    def test_every_step_is_one_row_pattern(self):
        """Mark, title over description, then the fixed action column."""

        self.client.login(**credentials)
        card = self.setup_card(self.page())

        self.assertIn('<ol class="row-list checklist-list">', card)
        rows = card.split('<li class="list-row checklist-row')[1:]
        self.assertEqual(len(rows), 3)
        for row in rows:
            row = row[: row.index("</li>")]
            with self.subTest(row=row[:60]):
                mark = row.index('class="checklist-mark"')
                title = row.index('class="checklist-item-title"')
                description = row.index('class="checklist-item-description"')
                actions = row.index('class="checklist-row-actions"')
                self.assertLess(row.index('class="checklist-row-mark"'), title)
                self.assertLess(mark, title)
                self.assertLess(title, description)
                self.assertLess(description, actions)
                self.assertEqual(row.count("checklist-row-mark"), 1)
                self.assertEqual(row.count('class="cta-text"'), 1)
                self.assertEqual(row.count("checklist-primary"), 1)
                self.assertNotIn("<h3", row)
        # The open circle is itself the "Mark done" control -- the POST rides
        # in the circle, Slack included (for a member already in Slack under
        # another account) -- and no separate "Mark done" link remains.
        self.assertEqual(card.count("checklist-row-mark"), 3)
        # The retired custom mark-button fork never comes back.
        self.assertNotIn("checklist-mark-button", card)
        self.assertNotIn("checklist-skip", card)
        self.assertNotIn(">Mark done</button>", card)
        # Every control in the card is drawn through the shared button
        # (`core/_button.html`): its canonical class contract is each
        # <button>'s first attribute, no hand-rolled forks.
        for chunk in card.split("<button")[1:]:
            self.assertIn('class="cta-', chunk[:120], chunk[:60])
        self.assertIn('class="progress" role="progressbar"', card)

    def test_the_open_circle_posts_the_steps_done_key(self):
        """Each open circle is one POST naming the step: key, title, return."""

        self.client.login(**credentials)
        card = self.setup_card(self.page())
        done_keys = {
            "slack": ("getting_started_skip_slack", "Join the DataTalks.Club Slack"),
            "youtube": ("course_setup_youtube_done", "Subscribe on YouTube"),
            "share": ("course_setup_share_done", "Tell people you're in"),
        }
        for step, (done_key, title) in done_keys.items():
            with self.subTest(step=step):
                row = self.step_row(card, step)
                self.assertIn(f'name="key" value="{done_key}"', row)
                name = escape(f"Mark done: {title}")
                self.assertIn(f'aria-label="{name}"', row)
                self.assertIn(f'title="{name}"', row)
                self.assertIn(f'name="return_to" value="{self.course_url()}"', row)
                # The circle is the shared text-variant control (`core/_button.html`)
                # with the accessible name, not a hand-rolled <button> fork.
                self.assertIn('class="cta-text"', row)
                self.assertIn('type="submit"', row)
                self.assertIn('<span class="checklist-mark" aria-hidden="true"></span>', row)

    def step_row(self, card, step):
        start = card.index(f'data-setup-step="{step}"')
        return card[start : card.index("</li>", start)]

    def test_the_invite_link_is_its_own_block_not_a_step(self):
        self.client.login(**credentials)
        link = InviteLink(
            url="https://datatalks.club/courses/test-course?ref=abcdefgh",
            course_title="Test Course",
            share_text="Join me",
            x_share_url="https://x.com/intent/post?text=Join",
            joined_count=0,
        )
        with mock.patch(
            "courses.views.course_page_context.invite_link_for_family", return_value=link
        ):
            card = self.setup_card(self.page())

        rows_end = card.index("</ol>")
        block = card[rows_end:]
        self.assertIn("0 of 3 done", card)
        self.assertNotIn("data-invite-link", card[:rows_end])
        self.assertIn('class="panel panel-lavender checklist-invite"', block)
        self.assertIn('<h3 class="invite-link-title">Invite a friend</h3>', block)
        self.assertIn('class="copy-field"', block)
        self.assertIn('value="https://datatalks.club/courses/test-course?ref=abcdefgh"', block)
        self.assertIn('aria-label="Your invite link"', block)
        self.assertIn(">Rewards and invite leaderboard</a>", block)
        self.assertLess(block.index("data-invite-url"), block.index(">Copy link</button>"))
        self.assertLess(block.index(">Copy link</button>"), block.index(">Share on X</a>"))

    def test_the_share_step_is_an_x_post_naming_the_course_and_account(self):
        self.client.login(**credentials)
        card = self.setup_card(self.page())

        hrefs = [part.split('"')[0] for part in card.split('href="')[1:]]
        share = next(href for href in hrefs if href.startswith("https://x.com/intent/post?"))
        query = parse_qs(urlsplit(share.replace("&amp;", "&")).query)
        text = query["text"][0]
        self.assertIn("@DataTalksClub", text)
        self.assertIn(self.course.course.title, text)
        # The cohort page's URL rides in the intent's url parameter, never in the text.
        self.assertNotIn("http", text)
        self.assertEqual(query["url"], [cohort_course_url(self.course)])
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
        # Done reads from the mark and the quiet title: no "Done" word, no
        # actions, and the check is the plain span, not a control.
        self.assertIn('checklist-row is-done" data-setup-step="slack"', card)
        self.assertIn('<span class="sr-only">Done:</span>', slack_row)
        self.assertNotIn(">Done<", slack_row)
        self.assertNotIn("checklist-row-actions", slack_row)
        self.assertNotIn("checklist-row-mark", slack_row)
        self.assertIn("1 of 3 done", card)
        self.assertIn('aria-valuenow="1"', card)
        self.assertIn('style="width: 33%"', card)

    def test_slack_opens_the_join_flow_and_a_click_does_not_complete_it(self):
        from courses.views.cohort_setup import slack_join_url

        self.client.login(**credentials)
        card = self.setup_card(self.page())
        slack_row = card[
            card.index('data-setup-step="slack"') : card.index('data-setup-step="youtube"')
        ]

        self.assertIn(f'href="{slack_join_url()}"', slack_row)
        self.assertNotIn('target="_blank"', slack_row)
        self.assertNotIn('name="redirect_to"', slack_row)
        self.assertIn('value="getting_started_skip_slack"', slack_row)

    def test_a_pending_slack_request_counts_and_a_refused_one_does_not(self):
        application = apps.get_model("slack_access", "Application")
        row = application.objects.create(user=self.user)
        self.client.login(**credentials)
        self.assertIn("1 of 3 done", self.setup_card(self.page()))

        row.state = "rejected"
        row.save(update_fields=["state"])
        self.assertIn("0 of 3 done", self.setup_card(self.page()))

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
            "getting_started_skip_slack": True,
            "course_setup_youtube_done": True,
            "course_setup_share_done": True,
        }
        self.user.save(update_fields=["home_dismissals"])
        self.client.login(**credentials)
        self.assertNotIn('class="cohort-setup"', self.page())

        self.user.home_dismissals = {"course_setup_dismissed": True}
        self.user.save(update_fields=["home_dismissals"])
        self.assertNotIn('class="cohort-setup"', self.page())
