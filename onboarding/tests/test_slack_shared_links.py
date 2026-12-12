"""The sharing section of the Slack join form on /slack (intake 7e1fa8d3)."""

import re

from django.urls import reverse

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from onboarding.models import PendingIntent
from slack_access import services as slack_services
from slack_access import shared_links
from slack_access.forms import VouchLinksForm
from slack_access.models import Application, LinkedInEvidence, SharedLink

from .test_slack_short_form import JOIN, _confirm_last, _LandingTestCase, _person

PROFILE_LINKEDIN = "https://www.linkedin.com/in/synthetic-links-profile/"
SLACK = "https://datatalks-club.slack.com/team/U0123456789"
POST_X = "https://x.com/synthetic_links/status/1234567890"
BOX = "Show my LinkedIn profile on my vouch page"
NOTE = (
    "Add links that help a member recognize you. Members who open your vouch request can "
    "see the links you choose to share."
)


def rows(user):
    return [(row.kind, row.url) for row in SharedLink.objects.filter(application__user=user)]


def input_tag(page, name):
    """The ``<input>`` tag of the field ``name`` on a rendered page."""
    match = re.search(rf'<input[^>]*id="id_{name}"[^>]*>', page.content.decode())
    assert match is not None, f"the {name} field is not on the page"
    return match.group(0)


class SharedLinkJoinTests(_LandingTestCase):
    def join(self, user, **fields):
        self.client.force_login(user)
        return self.client.post(JOIN, {"about_me": "I want to discuss data pipelines", **fields})

    def test_the_join_form_asks_for_the_links_under_their_disclosure(self):
        user = _person("links-page", linkedin_url=PROFILE_LINKEDIN, x_url="https://x.com/kept")
        self.client.force_login(user)
        page = self.client.get(JOIN)
        self.assertContains(page, "Help members recognize you")
        self.assertContains(page, NOTE)
        # The profile's own fields are asked as they were; the section follows them.
        body = page.content.decode()
        order = [
            body.index(f'name="{name}"')
            for name in (
                "about_me",
                "linkedin_url",
                "x_url",
                "personal_website_url",
                "share_linkedin",
                "slack_profile_url",
                "post_url",
                "post_url_2",
                "post_url_3",
                "newsletter",
            )
        ]
        self.assertEqual(order, sorted(order))
        self.assertContains(page, BOX)
        self.assertContains(page, "www.linkedin.com/in/synthetic-links-profile/")
        self.assertNotIn("checked", input_tag(page, "share_linkedin"))
        self.assertIn("to open it", body)
        self.assertIn("no-store", page["Cache-Control"])

    def test_a_verified_applicant_chooses_links_on_the_join_form(self):
        user = _person("links-submit", linkedin_url=PROFILE_LINKEDIN + "?trk=x")
        response = self.join(
            user, share_linkedin="on", slack_profile_url=SLACK + "?x=1", post_url=POST_X
        )
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertEqual(
            rows(user), [("linkedin", PROFILE_LINKEDIN), ("slack", SLACK), ("post", POST_X)]
        )
        self.assertIsNotNone(Application.objects.get(user=user).shared_links_saved_at)
        # The profile keeps its own fields; the request's evidence is separate.
        # The profile keeps the value it stored, as it stored it.
        self.assertEqual(
            LearnerProfile.objects.get(user=user).linkedin_url, PROFILE_LINKEDIN + "?trk=x"
        )
        self.assertEqual(LinkedInEvidence.objects.get(application__user=user).post_url, "")

    def test_a_plain_request_access_shares_no_profile_link(self):
        user = _person("links-plain", linkedin_url=PROFILE_LINKEDIN, x_url="https://x.com/private")
        response = self.join(user)
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertEqual(rows(user), [])
        # Nothing of the profile reached the request's shared links.
        self.assertFalse(SharedLink.objects.exists())

    def test_an_unverified_applicants_links_wait_for_the_confirmation(self):
        user = _person("links-unverified", verified=False, linkedin_url=PROFILE_LINKEDIN)
        response = self.join(user, share_linkedin="on", post_url=POST_X)
        intent = PendingIntent.objects.get(user=user)
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertFalse(Application.objects.exists())
        self.assertEqual(
            intent.answers["vouch_links"],
            {"linkedin": PROFILE_LINKEDIN, "slack": "", "posts": [POST_X]},
        )
        # The page waiting for the link does not echo them.
        self.assertNotContains(self.client.get(response["Location"]), POST_X)
        self.assertContains(self.client.get(_confirm_last()), "I want to discuss data pipelines")
        self.client.post(_confirm_last())
        self.assertEqual(rows(user), [("linkedin", PROFILE_LINKEDIN), ("post", POST_X)])

    def test_an_intent_without_a_signed_in_starter_shares_nothing(self):
        user = _person("links-victim", about_me="Owner's bio", linkedin_url="")
        intent = services.start_intent(
            action="slack",
            email=user.email,
            answers={
                "about_me": "Typed by someone else",
                "vouch_links": {"linkedin": "", "slack": SLACK, "posts": [POST_X]},
            },
        ).intent
        services.complete_intent(intent, proven=True)
        self.assertTrue(Application.objects.filter(user=user).exists())
        self.assertEqual(rows(user), [])

    def test_links_that_no_longer_pass_are_left_out(self):
        user = _person("links-stale", verified=False)
        self.join(user, post_url=POST_X)
        intent = PendingIntent.objects.get(user=user)
        intent.answers["vouch_links"] = {
            "linkedin": "https://www.linkedin.com/in/gone/",
            "slack": "https://example.invalid/team/U0123456789",
            "posts": [POST_X, "javascript:alert(1)", POST_X, SLACK],
        }
        intent.save(update_fields=["answers"])
        self.client.post(_confirm_last())
        self.assertEqual(
            rows(user), [("linkedin", "https://www.linkedin.com/in/gone/"), ("post", POST_X)]
        )

    def test_a_request_that_saved_its_links_keeps_them(self):
        user = _person("links-kept")
        application = slack_services.apply(user, sponsor=None)
        form = VouchLinksForm({"slack_profile_url": SLACK})
        self.assertTrue(form.is_valid(), form.errors)
        shared_links.save(user, form)
        intent = services.start_intent(
            action="slack",
            email="",
            user=user,
            answers={
                "about_me": "A bio",
                "vouch_links": {"linkedin": "", "slack": "", "posts": [POST_X]},
            },
        ).intent
        services.complete_intent(intent, proven=True)
        self.assertEqual(
            [(row.kind, row.url) for row in application.shared_links.all()], [("slack", SLACK)]
        )

    def test_an_invalid_post_brings_the_form_back_with_the_section(self):
        user = _person("links-retry", linkedin_url=PROFILE_LINKEDIN)
        response = self.join(
            user, share_linkedin="on", slack_profile_url=SLACK, post_url="javascript:alert(1)"
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid")
        self.assertContains(response, f'value="{SLACK}"')
        self.assertIn("checked", input_tag(response, "share_linkedin"))
        self.assertFalse(Application.objects.exists())
        self.assertEqual(rows(user), [])
        # Fixing the one field sends the request.
        self.assertRedirects(
            self.join(user, share_linkedin="on", slack_profile_url=SLACK, post_url=POST_X),
            "/community/slack/",
            fetch_redirect_response=False,
        )
        self.assertEqual(
            rows(user), [("linkedin", PROFILE_LINKEDIN), ("slack", SLACK), ("post", POST_X)]
        )

    def test_the_section_is_not_shown_again_to_an_existing_applicant(self):
        user = _person("links-member")
        self.join(user)
        page = self.client.get(JOIN)
        self.assertEqual(page.context["panel"]["state"], "application")
        self.assertNotContains(page, BOX)
        self.assertNotContains(page, 'name="slack_profile_url"')
