"""The links an applicant chooses to show on their vouch page (intake 7e1fa8d3)."""

import re
import time
from threading import Event, Thread
from unittest import skipUnless
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from courses.models.learner_profile import LearnerProfile
from onboarding.forms import EntranceForm, SlackEntranceForm
from slack_access import services, shared_links
from slack_access.forms import VouchLinksForm
from slack_access.models import (
    Application,
    JoinFlowAppeal,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
    SharedLink,
    Suspension,
)

LINKEDIN = "https://www.linkedin.com/in/synthetic-applicant/"
SLACK = "https://datatalks-club.slack.com/team/U0123456789"
POST_X = "https://x.com/synthetic_app/status/1234567890"
POST_BSKY = "https://bsky.app/profile/synthetic.bsky.social/post/3ksynthetic"
SHORT = "https://lnkd.in/p/AbC123xy"
REQUEST = reverse("slack-access:application")
APPEAL = reverse("slack-access:appeal")
FOLD = "Links members see on your vouch page"
BOX = "Show my LinkedIn profile on my vouch page"
NOTE = (
    "Add links that help a member recognize you. Members who open your vouch request can "
    "see the links you choose to share."
)


class RuleTests(SimpleTestCase):
    """The server-side rules; nothing here is ever fetched."""

    def test_a_link_on_each_network_is_normalized(self):
        for given, kept in (
            (POST_X + "?s=20#x", POST_X),
            (
                "https://mobile.twitter.com/synthetic_app/status/123",
                "https://mobile.twitter.com/synthetic_app/status/123",
            ),
            (POST_BSKY, POST_BSKY),
            (
                "https://www.threads.net/@synthetic/post/ABC123/",
                "https://www.threads.net/@synthetic/post/ABC123",
            ),
            (
                "https://www.instagram.com/p/CODE12345/?igsh=1",
                "https://www.instagram.com/p/CODE12345",
            ),
            (
                "https://www.reddit.com/r/dataengineering/comments/abc123/title/?utm=x",
                "https://www.reddit.com/r/dataengineering/comments/abc123/title",
            ),
            ("https://redd.it/abc123/", "https://redd.it/abc123"),
            ("https://youtu.be/dQw4w9WgXcQ?t=1", "https://youtu.be/dQw4w9WgXcQ"),
            (
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=LL",
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            ),
            (
                "https://m.facebook.com/groups/123/posts/456/?x=1",
                "https://m.facebook.com/groups/123/posts/456",
            ),
            (
                "https://www.linkedin.com/posts/some-activity-123?trk=xx",
                "https://www.linkedin.com/posts/some-activity-123",
            ),
            (
                "https://www.linkedin.com/feed/update/urn:li:activity:123456/",
                "https://www.linkedin.com/feed/update/urn:li:activity:123456/",
            ),
        ):
            with self.subTest(given=given):
                self.assertEqual(shared_links.clean_post_url(given), kept)

    def test_a_linkedin_share_link_is_kept_as_it_is_and_never_resolved(self):
        with (
            patch("slack_access.linkedin_short_links._location") as fetch,
            patch("slack_access.linkedin_short_links.resolve") as resolve,
        ):
            kept = shared_links.clean_post_url(SHORT + "?utm_source=share")
        self.assertEqual(kept, SHORT)
        fetch.assert_not_called()
        resolve.assert_not_called()
        self.assertEqual(shared_links.label("post", kept), "Post on LinkedIn")

    def test_unusable_links_are_refused(self):
        for value in (
            "",
            "javascript:alert(1)",
            "http://x.com/synthetic_app/status/123",
            "https://user:pw@x.com/synthetic_app/status/123",
            "https://x.com:8443/synthetic_app/status/123",
            "https://x.com.evil.example/synthetic_app/status/123",
            "https://xn--pple-43d.com/status/1",
            "https://127.0.0.1/status/1",
            "https://localhost/status/1",
            "https://example.invalid/post/1",
            "https://x.com",
            "https://x.com/",
            "https://x.com/synthetic_app/status/1 extra",
            "https://x.com/synthetic_app/status/1\ninjected",
            "https://x.com/" + "a" * 500,
            "https://lnkd.in/p/abc",
            "https://lnkd.in/p/AbC123xy/extra",
            "http://lnkd.in/p/AbC123xy",
            "https://lnkd.in:8443/p/AbC123xy",
            "https://www.linkedin.com/in/synthetic-applicant/",
            "https://www.youtube.com/watch?v=notavid",
            "https://www.youtube.com/watch?list=LL",
            "https://www.facebook.com/story.php?story_fbid=1&id=2",
            "https://www.facebook.com/photo/?fbid=1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                shared_links.clean_post_url(value)

    def test_the_slack_profile_rule(self):
        self.assertEqual(shared_links.clean_slack_url(SLACK + "?x=1"), SLACK)
        self.assertEqual(
            shared_links.clean_slack_url(" https://other-workspace.slack.com/team/@some.body/ "),
            "https://other-workspace.slack.com/team/@some.body",
        )
        for value in (
            "",
            "http://datatalks-club.slack.com/team/U0123456789",
            "https://slack.com/team/U0123456789",
            "https://datatalks-club.slack.com.evil.example/team/U0123456789",
            "https://datatalks-club.slack.com/archives/C0123456789",
            "https://datatalks-club.slack.com/team/U0123456",
            "https://user@datatalks-club.slack.com/team/U0123456789",
            "https://example.invalid/team/U0123456789",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                shared_links.clean_slack_url(value)

    def test_the_linkedin_profile_rule_is_the_requests_own(self):
        self.assertEqual(shared_links.clean_profile_url(LINKEDIN + "?trk=guest"), LINKEDIN)
        for value in ("", "linkedin.com/in/synthetic-applicant", "https://example.invalid/in/x/"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                shared_links.clean_profile_url(value)

    def test_labels_and_display_text(self):
        self.assertEqual(shared_links.display(LINKEDIN), "www.linkedin.com/in/synthetic-applicant/")
        self.assertEqual(shared_links.label("linkedin", LINKEDIN), "LinkedIn profile")
        self.assertEqual(shared_links.label("slack", SLACK), "Slack profile")
        self.assertEqual(shared_links.label("post", POST_X), "Post on X")
        self.assertEqual(
            shared_links.label("post", "https://youtu.be/dQw4w9WgXcQ"), "Post on YouTube"
        )
        self.assertEqual(shared_links.network("https://www.linkedin.com/posts/x"), "LinkedIn")
        self.assertEqual(shared_links.network(SHORT), "LinkedIn")
        self.assertEqual(shared_links.network("https://example.invalid/"), "")

    def test_only_a_request_waiting_for_its_vouch_shows_links(self):
        self.assertFalse(shared_links.awaiting(None))

        def request(state, sponsor_id, appealing):
            with patch.object(services, "appealing", return_value=appealing):
                return shared_links.awaiting(Application(state=state, sponsor_id=sponsor_id))

        self.assertTrue(request(Application.State.PENDING, None, False))
        self.assertFalse(request(Application.State.PENDING, 7, False))
        for state in ("approved", "joined", "rejected"):
            self.assertFalse(request(state, None, False))
        self.assertFalse(request(Application.State.BANNED, None, False))
        self.assertTrue(request(Application.State.BANNED, None, True))
        self.assertFalse(request(Application.State.BANNED, 7, True))


class FormTests(SimpleTestCase):
    """The sharing section on both forms that ask for it."""

    profile = {
        "about_me": "I build pipelines.",
        "linkedin_url": LINKEDIN,
        "x_url": "https://x.com/synthetic_app",
        "personal_website_url": "https://synthetic.example",
    }

    def join(self, data, **options):
        options.setdefault("ask_newsletter", False)
        form = SlackEntranceForm(data, initial=self.profile, ask_email=False, **options)
        form.is_valid()
        return form

    def request(self, data, profile_link=LINKEDIN):
        form = VouchLinksForm(data, profile_link=profile_link)
        form.is_valid()
        return form

    def test_a_plain_request_access_copies_no_profile_link(self):
        form = self.join(self.profile, ask_newsletter=True)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, ())
        # The box starts unticked and names the link it would show.
        self.assertIs(form["share_linkedin"].value(), False)
        self.assertEqual(
            form.fields["share_linkedin"].help_text, "www.linkedin.com/in/synthetic-applicant/"
        )

    def test_the_join_form_shows_the_linkedin_it_holds_only_when_ticked(self):
        form = self.join(
            self.profile
            | {
                "share_linkedin": "on",
                "slack_profile_url": SLACK,
                "post_url": POST_X,
                "post_url_2": SHORT,
                "post_url_3": POST_BSKY,
            },
            ask_newsletter=True,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.vouch_links,
            (
                ("linkedin", LINKEDIN),
                ("slack", SLACK),
                ("post", POST_X),
                ("post", SHORT),
                ("post", POST_BSKY),
            ),
        )
        # The profile's own fields are asked as they were, around the section.
        self.assertEqual(
            [field.name for field in form.before_fields],
            ["about_me", "linkedin_url", "x_url", "personal_website_url"],
        )
        self.assertEqual([field.name for field in form.after_fields], ["newsletter"])
        self.assertEqual(
            [field.name for field in form.vouch_link_fields], ["slack_profile_url", "post_url"]
        )
        self.assertEqual(form.linkedin_control.name, "share_linkedin")

    def test_a_linkedin_typed_on_the_join_form_is_what_the_box_shows(self):
        form = self.join(
            {
                "about_me": "x",
                "linkedin_url": "https://www.linkedin.com/in/new-name/?x=1",
                "share_linkedin": "on",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, (("linkedin", "https://www.linkedin.com/in/new-name/"),))

    def test_the_box_needs_a_linkedin_that_can_be_shown(self):
        form = self.join({"about_me": "x", "linkedin_url": "", "share_linkedin": "on"})
        self.assertFalse(form.is_valid())
        self.assertEqual(
            form.errors["share_linkedin"],
            ["That LinkedIn profile URL cannot be shown. Change it, or untick this box."],
        )
        # A link the profile stored before links were validated, sent unchanged.
        form = SlackEntranceForm(
            {"about_me": "x", "linkedin_url": "linkedin.com/in/legacy", "share_linkedin": "on"},
            initial={"linkedin_url": "linkedin.com/in/legacy"},
            ask_email=False,
            ask_newsletter=False,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("share_linkedin", form.errors)
        # An invalid typed link reports on its own field, once.
        form = self.join({"about_me": "x", "linkedin_url": "nonsense", "share_linkedin": "on"})
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), ["linkedin_url"])

    def test_unusable_typed_links_are_field_errors_and_nothing_is_guessed(self):
        form = self.join(
            self.profile
            | {
                "slack_profile_url": "https://example.invalid/team/U0123456789",
                "post_url": "javascript:alert(1)",
                "post_url_2": POST_X,
                "post_url_3": "https://x.com",
            }
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(list(form.errors), ["slack_profile_url", "post_url", "post_url_3"])
        self.assertEqual(form.vouch_links, (("post", POST_X),))
        # A retry opens on what was typed, the posts' fold open to show its error.
        self.assertTrue(form.more_posts_open)
        self.assertEqual(form["post_url_2"].value(), POST_X)

    def test_the_same_post_twice_is_kept_once(self):
        form = self.request({"post_url": POST_X, "post_url_2": POST_X + "?s=20"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, (("post", POST_X),))
        # The fold follows what was typed, not what was kept: it holds a link.
        self.assertTrue(form.more_posts_open)
        self.assertFalse(self.request({"post_url": POST_X}).more_posts_open)

    def test_the_request_page_offers_the_profile_linkedin_unticked(self):
        form = self.request({"post_url": POST_X})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, (("post", POST_X),))
        self.assertIs(form["share_linkedin"].value(), False)
        self.assertEqual(form.linkedin_control.name, "share_linkedin")
        self.assertEqual(
            self.request({"share_linkedin": "on"}).vouch_links, (("linkedin", LINKEDIN),)
        )

    def test_saving_again_keeps_the_linkedin_already_shared_not_a_changed_profile_one(self):
        shared = "https://www.linkedin.com/in/earlier-link/"
        form = VouchLinksForm(
            {"share_linkedin": "on", "post_url": POST_X},
            profile_link=LINKEDIN,
            kept_linkedin=shared,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, (("linkedin", shared), ("post", POST_X)))
        self.assertEqual(
            form.fields["share_linkedin"].help_text, "www.linkedin.com/in/earlier-link/"
        )
        # Unticked, the box removes it; the profile's link is never copied in.
        gone = VouchLinksForm({"post_url": POST_X}, profile_link=LINKEDIN, kept_linkedin=shared)
        self.assertTrue(gone.is_valid(), gone.errors)
        self.assertEqual(gone.vouch_links, (("post", POST_X),))

    def test_without_a_profile_linkedin_the_request_page_asks_for_the_link(self):
        form = self.request({"linkedin_url": LINKEDIN + "?trk=x"}, profile_link="")
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.vouch_links, (("linkedin", LINKEDIN),))
        self.assertEqual(form.linkedin_control.name, "linkedin_url")
        form = VouchLinksForm(initial=shared_links.initial(None, ""), profile_link="")
        self.assertEqual(form.linkedin_control.name, "linkedin_url")

    def test_only_the_control_that_is_drawn_is_read(self):
        posted = {"share_linkedin": "on", "linkedin_url": "https://www.linkedin.com/in/other/"}
        self.assertEqual(self.request(posted).vouch_links, (("linkedin", LINKEDIN),))
        self.assertEqual(
            self.request(posted, profile_link="").vouch_links,
            (("linkedin", "https://www.linkedin.com/in/other/"),),
        )

    def test_every_other_signup_has_no_sharing_section(self):
        self.assertEqual(
            list(EntranceForm(ask_email=False, ask_newsletter=True).fields),
            ["about_me", "linkedin_url", "x_url", "personal_website_url", "newsletter"],
        )
        self.assertNotIn("share_section", vars(EntranceForm))


class People:
    """An applicant with a profile LinkedIn, and a member who may vouch."""

    def person(self, name, *, verified=True):
        user = get_user_model().objects.create_user(
            username=f"links-{name}", email=f"dev+links-{name}@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def setUp(self):
        self.applicant = self.person("applicant")
        LearnerProfile.objects.update_or_create(
            user=self.applicant, defaults={"linkedin_url": LINKEDIN, "about_me": "A synthetic bio"}
        )
        self.member = self.person("member")
        Membership.objects.create(user=self.member, slack_user_id="ULINKS001")
        self.client = Client()

    def apply(self, user=None):
        return services.apply(user or self.applicant, sponsor=None)

    def suspend_under_appeal(self, application):
        """Suspend ``application`` under an open join-flow appeal."""
        join = MemberJoinEvent.objects.create(
            event_id="synthetic-links-join",
            workspace_id="T0000001",
            slack_user_id="U000009",
            event_time=timezone.now(),
            classification=MemberJoinEvent.Classification.REVIEW,
            reason="synthetic",
            intended_action=MemberJoinEvent.IntendedAction.REVIEW,
            mode="enforce",
            enforcement=MemberJoinEvent.Enforcement.OBSERVED,
            matched_user=application.user,
        )
        Membership.objects.create(
            user=application.user,
            slack_user_id="U000009",
            banned_at=timezone.now(),
            suspension=Suspension.JOIN_FLOW,
        )
        JoinFlowAppeal.objects.create(join=join, application=application)
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.BANNED, suspension=Suspension.JOIN_FLOW
        )
        return application

    def rows(self, application):
        application.refresh_from_db()
        return [(row.kind, row.url) for row in application.shared_links.all()]

    def save(self, page=REQUEST, **fields):
        return self.client.post(page, {"action": "shared_links", **fields})

    def vouch_page(self, application):
        return self.client.get(reverse("slack-access:vouch", args=[application.vouch_key]))


def input_tag(page, name):
    """The ``<input>`` tag of the field ``name`` on a rendered page."""
    match = re.search(rf'<input[^>]*id="vouch_links_{name}"[^>]*>', page.content.decode())
    assert match is not None, f"the {name} field is not on the page"
    return match.group(0)


class RequestPageTests(People, TestCase):
    """The owner's fold, under the real request and its unchanged vouch link."""

    def test_the_fold_sits_under_the_vouch_link_and_starts_on_nothing_shared(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        page = self.client.get(REQUEST)
        self.assertContains(page, f"{FOLD} (none yet)")
        self.assertContains(page, NOTE)
        self.assertContains(page, 'name="action" value="shared_links"')
        self.assertContains(page, 'id="vouch-links-title"')
        # The profile's LinkedIn is offered, unticked, and named.
        self.assertContains(page, BOX)
        self.assertContains(page, "www.linkedin.com/in/synthetic-applicant/")
        self.assertIn('type="checkbox"', input_tag(page, "share_linkedin"))
        self.assertNotIn("checked", input_tag(page, "share_linkedin"))
        self.assertNotIn('id="vouch_links_linkedin_url"', page.content.decode())
        self.assertEqual(shared_links.count(application), 0)
        self.assertIn("no-store", page["Cache-Control"])
        vouch_url = (
            f"http://testserver{reverse('slack-access:vouch', args=[application.vouch_key])}"
        )
        self.assertContains(page, f'value="{vouch_url}"')
        self.assertNotContains(page, "?invite=")

    def test_saving_and_reading_back(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        response = self.save(share_linkedin="on", slack_profile_url=SLACK + "?x=1", post_url=POST_X)
        self.assertRedirects(
            response, f"{REQUEST}?links=saved#vouch-links", fetch_redirect_response=False
        )
        self.assertEqual(
            self.rows(application), [("linkedin", LINKEDIN), ("slack", SLACK), ("post", POST_X)]
        )
        self.assertIsNotNone(application.shared_links_saved_at)
        # Back on the page: the fold is open, confirms the save, holds what was saved.
        page = self.client.get(response["Location"])
        self.assertContains(page, f"{FOLD} (3)")
        self.assertContains(page, "Saved. Members who open your vouch link now see 3 links.")
        self.assertRegex(page.content.decode(), r"<details[^>]*id=\"vouch-links\"[^>]*open")
        self.assertIn("checked", input_tag(page, "share_linkedin"))
        self.assertEqual(input_tag(page, "slack_profile_url").count(f'value="{SLACK}"'), 1)
        self.assertIn(f'value="{POST_X}"', input_tag(page, "post_url"))
        # Only the control that is drawn is there, and the vouch link never changed.
        self.assertNotIn('id="vouch_links_linkedin_url"', page.content.decode())
        vouch_url = (
            f"http://testserver{reverse('slack-access:vouch', args=[application.vouch_key])}"
        )
        self.assertContains(page, f'value="{vouch_url}"')

    def test_add_and_remove_posts_then_opt_out(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        self.save(post_url=POST_X, post_url_2=POST_BSKY, post_url_3="https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(len(self.rows(application)), 3)
        # Removing the first moves the rest up; the list keeps the order typed.
        self.save(post_url=POST_BSKY, post_url_2="https://youtu.be/dQw4w9WgXcQ")
        self.assertEqual(
            self.rows(application),
            [("post", POST_BSKY), ("post", "https://youtu.be/dQw4w9WgXcQ")],
        )
        page = self.client.get(REQUEST)
        self.assertContains(page, f"{FOLD} (2)")
        self.assertIn(f'value="{POST_BSKY}"', input_tag(page, "post_url"))
        # An empty save is the opt-out.
        self.assertRedirects(
            self.save(), f"{REQUEST}?links=saved#vouch-links", fetch_redirect_response=False
        )
        self.assertEqual(self.rows(application), [])
        self.assertIsNotNone(application.shared_links_saved_at)
        page = self.client.get(f"{REQUEST}?links=saved")
        self.assertContains(page, f"{FOLD} (none yet)")
        self.assertContains(page, "Saved. Members who open your vouch link see no links.")
        self.assertNotIn("checked", input_tag(page, "share_linkedin"))
        # The fold never writes to the profile: the LinkedIn field is as it was.
        self.assertEqual(LearnerProfile.objects.get(user=self.applicant).linkedin_url, LINKEDIN)

    def test_a_retry_shows_the_error_and_keeps_what_was_typed(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        page = self.save(
            slack_profile_url="https://example.invalid/team/U0123456789", post_url=POST_X
        )
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Enter a valid Slack profile URL")
        self.assertIn(f'value="{POST_X}"', input_tag(page, "post_url"))
        self.assertEqual(self.rows(application), [])
        self.client.force_login(self.member)
        self.assertContains(self.vouch_page(application), "The applicant shared no links.")

    def test_the_section_closes_once_a_member_has_vouched(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        self.save(share_linkedin="on")
        services.vouch(self.member, application.vouch_key)
        page = self.client.get(REQUEST)
        self.assertNotContains(page, FOLD)
        self.assertNotContains(page, 'value="shared_links"')
        self.assertEqual(self.save(slack_profile_url=SLACK).status_code, 403)
        self.assertEqual(self.rows(application), [("linkedin", LINKEDIN)])
        Application.objects.filter(pk=application.pk).update(
            state=Application.State.JOINED, sponsor=None
        )
        self.assertEqual(self.save().status_code, 403)

    def test_an_account_without_a_request_cannot_save(self):
        self.client.force_login(self.applicant)
        self.assertEqual(self.save(slack_profile_url=SLACK).status_code, 403)
        self.assertFalse(SharedLink.objects.exists())

    def test_an_account_without_a_profile_linkedin_types_it(self):
        LearnerProfile.objects.filter(user=self.applicant).update(linkedin_url="")
        application = self.apply()
        self.client.force_login(self.applicant)
        page = self.client.get(REQUEST)
        self.assertNotContains(page, 'id="vouch_links_share_linkedin"')
        self.assertIn('id="vouch_links_linkedin_url"', page.content.decode())
        self.save(linkedin_url=LINKEDIN + "?trk=x", post_url=POST_X)
        self.assertEqual(self.rows(application), [("linkedin", LINKEDIN), ("post", POST_X)])
        # Kept as the typed link, on the request only.
        self.assertEqual(LearnerProfile.objects.get(user=self.applicant).linkedin_url, "")
        page = self.client.get(REQUEST)
        self.assertNotContains(page, 'id="vouch_links_share_linkedin"')
        self.assertIn(f'value="{LINKEDIN}"', input_tag(page, "linkedin_url"))

    def test_an_appeal_shows_the_same_fold_and_saves_through_it(self):
        application = self.suspend_under_appeal(self.apply())
        self.client.force_login(self.applicant)
        page = self.client.get(APPEAL)
        self.assertContains(page, f"{FOLD} (none yet)")
        self.assertContains(page, "www.linkedin.com/in/synthetic-applicant/")
        response = self.save(APPEAL, share_linkedin="on", post_url=POST_X)
        self.assertRedirects(
            response, f"{APPEAL}?links=saved#vouch-links", fetch_redirect_response=False
        )
        self.assertEqual(self.rows(application), [("linkedin", LINKEDIN), ("post", POST_X)])
        # The applicant's own vouch page points back at the appeal's page.
        own = self.vouch_page(application)
        self.assertContains(own, "Change them on your request page")
        self.assertContains(own, f'href="{APPEAL}"')

    def test_an_appeal_with_a_voucher_no_longer_shows_the_fold(self):
        application = self.suspend_under_appeal(self.apply())
        self.client.force_login(self.applicant)
        self.save(APPEAL, share_linkedin="on")
        services.vouch(self.member, application.vouch_key)
        self.assertNotContains(self.client.get(APPEAL), FOLD)
        self.assertEqual(self.save(APPEAL, slack_profile_url=SLACK).status_code, 403)

    def test_another_account_sees_and_changes_nothing(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        self.save(share_linkedin="on", post_url=POST_X)
        self.client.force_login(self.member)
        # A member with no request of their own is sent to Join Slack, as before.
        self.assertEqual(self.client.get(REQUEST).status_code, 302)
        self.assertNotContains(self.client.get(APPEAL), FOLD)
        self.assertEqual(self.save(slack_profile_url=SLACK).status_code, 403)
        self.assertNotContains(self.client.get(APPEAL), POST_X)
        self.assertEqual(self.save(APPEAL, slack_profile_url=SLACK).status_code, 403)
        self.assertEqual(self.rows(application), [("linkedin", LINKEDIN), ("post", POST_X)])


class VouchPageTests(People, TestCase):
    """Who is shown an applicant's links, on the page that asks for a vouch."""

    def share(self, application):
        self.client.force_login(self.applicant)
        self.save(share_linkedin="on", slack_profile_url=SLACK, post_url=POST_X)
        self.client.logout()

    def test_a_verified_member_sees_the_list_before_the_decision(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.member)
        page = self.vouch_page(application)
        body = page.content.decode()
        # Only the shared list: the shell's own links open in new tabs too.
        list_html = body[
            body.index('<div class="row-list slack-vouch-links-list">') : body.index(
                "<p>Vouching records"
            )
        ]
        self.assertContains(page, "Links the applicant shared")
        self.assertContains(page, "A Slack profile may require access to that workspace.")
        for label, url in (
            ("LinkedIn profile", LINKEDIN),
            ("Slack profile", SLACK),
            ("Post on X", POST_X),
        ):
            self.assertIn(f'<span class="mono-label">{label}</span>', body)
            self.assertIn(f'href="{url}"', list_html)
            self.assertIn(f"{url.removeprefix('https://')}<span", list_html)
        # Every link opens in a new tab and tells its destination nothing of this page.
        self.assertEqual(len(re.findall(r"<a\s", list_html)), 3)
        self.assertEqual(list_html.count('target="_blank"'), 3)
        self.assertEqual(list_html.count('rel="noopener noreferrer nofollow"'), 3)
        self.assertEqual(list_html.count("(opens in a new tab)"), 3)
        # Between the account reference and the unchanged warning and form.
        self.assertLess(
            body.index("Links the applicant shared"),
            body.index('id="slack-responsibility-warning"'),
        )
        self.assertContains(page, "accept responsibility for vouching for them.")
        self.assertNotContains(page, "Change them on your request page")
        self.assertNotContains(page, "A synthetic bio")
        self.assertIn("no-store", page["Cache-Control"])

    def test_signed_out_visitors_get_the_page_as_it_was(self):
        application = self.apply()
        self.share(application)
        with patch("slack_access.shared_links.listed") as listed:
            page = self.vouch_page(application)
        listed.assert_not_called()
        self.assertContains(page, "Sign in with your verified Slack member account to vouch.")
        for private in (LINKEDIN, SLACK, POST_X, "Links the applicant shared", "shared no links"):
            self.assertNotContains(page, private)
        self.assertIn("no-store", page["Cache-Control"])

    def test_an_account_that_is_not_a_member_sees_no_links(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.person("stranger"))
        with patch("slack_access.shared_links.listed") as listed:
            page = self.vouch_page(application)
        listed.assert_not_called()
        self.assertContains(page, "accept responsibility for vouching for them.")
        for private in (LINKEDIN, SLACK, POST_X, "Links the applicant shared"):
            self.assertNotContains(page, private)

    def test_an_unverified_or_banned_member_sees_no_links(self):
        application = self.apply()
        self.share(application)
        unverified = self.person("unverified", verified=False)
        Membership.objects.create(user=unverified, slack_user_id="ULINKS002")
        self.client.force_login(unverified)
        page = self.vouch_page(application)
        for private in (LINKEDIN, SLACK, POST_X):
            self.assertNotContains(page, private)
        banned = self.person("banned")
        Membership.objects.create(user=banned, slack_user_id="ULINKS003", banned_at=timezone.now())
        self.client.force_login(banned)
        self.assertNotContains(self.vouch_page(application), POST_X)

    def test_the_applicant_sees_what_is_shared_and_cannot_vouch_for_themselves(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.applicant)
        page = self.vouch_page(application)
        self.assertContains(page, "Links members see on your vouch page")
        self.assertContains(page, "Members who open your vouch link see these links.")
        self.assertContains(page, "Change them on your request page")
        self.assertContains(page, f'href="{REQUEST}"')
        self.assertIn(f'href="{SLACK}"', page.content.decode())
        # The rest of the page is what it was for the applicant: the warning and
        # a form that still refuses a vouch on one's own request.
        self.assertNotContains(page, "Links the applicant shared")
        self.assertContains(page, 'id="slack-responsibility-warning"')
        self.assertContains(page, "Confirm my vouch")
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.assertEqual(self.client.post(url, {"acknowledge": "on"}).status_code, 403)
        self.rows(application)
        self.assertIsNone(application.sponsor_id)

    def test_nothing_shared_and_a_legacy_request_read_the_same(self):
        application = self.apply()
        self.client.force_login(self.applicant)
        page = self.vouch_page(application)
        self.assertContains(page, "Members who open your vouch link see no links.")
        self.assertNotContains(page, "Links the applicant shared")
        self.assertIsNone(application.shared_links_saved_at)
        self.client.force_login(self.member)
        page = self.vouch_page(application)
        self.assertContains(page, "The applicant shared no links.")
        self.assertNotContains(page, "Links the applicant shared")

    def test_an_opted_out_request_reads_as_no_links(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.applicant)
        self.save()
        self.client.force_login(self.member)
        page = self.vouch_page(application)
        self.assertContains(page, "The applicant shared no links.")
        self.assertNotContains(page, "www.linkedin.com/in/synthetic-applicant/")

    def test_the_links_are_read_once_the_viewer_has_passed_the_gate(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.member)
        with CaptureQueriesContext(connection) as queries:
            self.vouch_page(application)
        reads = [sql for sql in queries.captured_queries if "slack_access_sharedlink" in sql["sql"]]
        self.assertEqual(len(reads), 1)

    def test_nothing_is_shown_once_the_request_has_its_vouch(self):
        application = self.apply()
        self.share(application)
        self.client.force_login(self.member)
        page = self.client.post(
            reverse("slack-access:vouch", args=[application.vouch_key]), {"acknowledge": "on"}
        )
        self.assertContains(page, "Your vouch is recorded.")
        for gone in (LINKEDIN, SLACK, POST_X, "Links the applicant shared"):
            self.assertNotContains(page, gone)
        self.client.force_login(self.applicant)
        page = self.vouch_page(application)
        self.assertNotContains(page, "Links members see on your vouch page")
        self.assertNotContains(page, POST_X)

    def test_the_vouch_and_the_linkedin_evidence_outcomes_are_unchanged(self):
        application = self.apply()
        self.share(application)
        # The member's decision is what it was: a first vouch approves and issues the invite.
        self.client.force_login(self.member)
        url = reverse("slack-access:vouch", args=[application.vouch_key])
        self.client.post(url, {})
        self.rows(application)
        self.assertIsNone(application.sponsor_id)
        self.assertContains(
            self.client.post(url, {"acknowledge": "on"}), "The applicant's invitation was issued."
        )
        # LinkedIn ownership evidence is its own route with its own record.
        applicant = self.person("second-applicant")
        application = self.apply(applicant)
        self.client.force_login(applicant)
        services.linkedin_code(applicant)
        code = LinkedInEvidence.objects.get(application=application).code
        page = self.client.post(
            REQUEST,
            {
                "action": "linkedin",
                "post_url": "https://www.linkedin.com/posts/synthetic-activity-1",
                "profile_url": "https://www.linkedin.com/in/second-applicant/",
            },
        )
        self.assertEqual(page.status_code, 302)
        evidence = LinkedInEvidence.objects.get(application=application)
        self.assertEqual(evidence.status, "submitted")
        self.assertEqual(self.rows(application), [])
        # The evidence never becomes a shared link; a shared post is not evidence.
        self.save(post_url="https://www.linkedin.com/posts/my-own-post")
        evidence = LinkedInEvidence.objects.get(application=application)
        self.assertEqual(evidence.post_url, "https://www.linkedin.com/posts/synthetic-activity-1")
        self.assertEqual(evidence.code, code)
        self.assertEqual(
            self.rows(application), [("post", "https://www.linkedin.com/posts/my-own-post")]
        )


postgres_only = skipUnless(
    connection.features.has_select_for_update,
    "needs a database that locks rows: run with website.settings.test_postgres",
)


class LockingTests(People, TransactionTestCase):
    """``save`` under PostgreSQL, outside any test transaction (row locks are real here)."""

    @postgres_only
    def test_the_owner_save_and_the_post_each_open_their_own_transaction(self):
        application = self.apply()
        self.assertFalse(transaction.get_connection().in_atomic_block)
        form = VouchLinksForm({"share_linkedin": "on"}, profile_link=LINKEDIN)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(shared_links.save(self.applicant, form), 1)
        # The normal owner POST: in autocommit, an unlocked SELECT ... FOR UPDATE is refused.
        self.client.force_login(self.applicant)
        self.assertEqual(self.save(share_linkedin="on", slack_profile_url=SLACK).status_code, 302)
        self.assertEqual(self.rows(application), [("linkedin", LINKEDIN), ("slack", SLACK)])

    @postgres_only
    def test_a_save_waits_for_a_vouch_in_progress_and_reads_its_result(self):
        application = self.apply()
        form = VouchLinksForm({"slack_profile_url": SLACK})
        self.assertTrue(form.is_valid(), form.errors)
        locked, release = Event(), Event()
        outcome: dict[str, object] = {}

        def vouching_decision():
            close_old_connections()
            try:
                with transaction.atomic():
                    services._lock()
                    locked.set()
                    release.wait(timeout=15)
                    Application.objects.filter(pk=application.pk).update(
                        sponsor=self.member.slack_membership
                    )
            finally:
                connections["default"].close()

        def saving():
            close_old_connections()
            try:
                shared_links.save(self.applicant, form)
            except PermissionDenied as error:
                outcome["error"] = error
            finally:
                outcome["done"] = True
                connections["default"].close()

        first = Thread(target=vouching_decision)
        first.start()
        second = Thread(target=saving)
        try:
            self.assertTrue(locked.wait(timeout=10))
            second.start()
            time.sleep(0.5)
            # Blocked on the graph lock the decision holds, it cannot be done.
            self.assertNotIn("done", outcome)
        finally:
            release.set()
        first.join(timeout=15)
        second.join(timeout=15)
        self.assertIn("done", outcome)
        self.assertIn("error", outcome)
        self.assertFalse(SharedLink.objects.filter(application=application).exists())
        application.refresh_from_db()
        self.assertIsNone(application.shared_links_saved_at)
