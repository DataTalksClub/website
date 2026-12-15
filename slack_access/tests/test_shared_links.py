"""The vouch page shows the community profile the applicant approved, nothing else (#670).

One source of truth: the community profile (``LearnerProfile`` and the
account's name) is the only editable profile. A vouch page shows the values
the applicant approved for that request (the consent record on the
``Application`` and its ``SharedLink`` rows), written from the profile by
``shared_links.consent`` alone; a later private edit is not shared until the
applicant confirms again, and the applicant's private fields never travel.
"""

from threading import Event, Thread
from unittest import skipUnless
from unittest.mock import patch
from urllib.parse import unquote

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from courses.models.learner_profile import LearnerProfile
from slack_access import services, shared_links
from slack_access.forms import JoinRulesForm
from slack_access.models import Application, LinkedInEvidence, Membership, SharedLink

REQUEST = "/community/slack/"
VOUCH_PAGE = "/community/slack/join/vouch/"
BIO = "A synthetic applicant builds data pipelines."
NAME = "Synthetic Public Name"
LINKEDIN = "https://www.linkedin.com/in/synthetic-public/"
GITHUB = "https://github.com/synthetic-public"
X = "https://x.com/synthetic_x"
WEBSITE = "https://synthetic.example/about"
SLACK = "https://example.slack.com/team/U0123456789"
POST = "https://x.com/synthetic_x/status/123"
CONSENT = {"public_profile_consent": "on"}


def approve(user, application):
    """Record the applicant's consent from the community profile as it is now."""

    application.refresh_from_db()
    shared_links.consent(user)
    application.refresh_from_db()


class CanonicalValuesTests(SimpleTestCase):
    class Person:
        first_name = "Synthetic"
        last_name = "Public Name"

        def get_full_name(self):
            return f"{self.first_name} {self.last_name}"

    def test_normalizes_profile_addresses_without_fetching(self):
        profile = LearnerProfile(
            about_me=f"  {BIO}  ",
            linkedin_url="http://de.linkedin.com/in/synthetic-public/?trk=x#frag",
            github_url=GITHUB + "/?utm_source=x#frag",
            x_url="https://mobile.twitter.com/synthetic_x/?guest=x#frag",
            personal_website_url="synthetic.example/about?private=x#frag",
            company_name="Private Company",
            country="Private Country",
        )
        with patch.object(shared_links.request_details, "profile_initial") as initial:
            initial.return_value = {
                "about_me": profile.about_me,
                "linkedin_url": profile.linkedin_url,
                "github_url": profile.github_url,
                "x_url": profile.x_url,
                "personal_website_url": profile.personal_website_url,
            }
            values = shared_links.canonical_values(self.Person())
        self.assertEqual(
            values,
            {
                "display_name": NAME,
                "about_me": BIO,
                "linkedin_url": "https://de.linkedin.com/in/synthetic-public/",
                "github_url": GITHUB,
                "x_url": X,
                "personal_website_url": WEBSITE,
            },
        )
        # Only the shareable fields: company, country and the rest never travel.
        self.assertEqual(set(values), set(shared_links.APPROVED_FIELDS))
        for link in (
            "www.linkedin.com/in/synthetic-public/",
            "https://m.linkedin.com/in/synthetic-public/",
        ):
            with self.subTest(link=link):
                self.assertEqual(shared_links.clean_linkedin_profile(link), LINKEDIN)
        self.assertEqual(shared_links.clean_x_profile("@synthetic_x"), X)

    def test_refuses_posts_repositories_signin_paths_and_deceptive_hosts(self):
        for field, url in (
            ("linkedin_url", "https://linkedin.com/posts/a"),
            ("linkedin_url", "https://linkedin.com/in/synthetic%2Fpeople"),
            ("linkedin_url", "https://linkedin.com.evil.example/in/synthetic"),
            ("linkedin_url", "https://evil@linkedin.com/in/synthetic"),
            ("x_url", "https://x.com/person/status/1"),
            ("x_url", "https://x.com/home"),
            ("x_url", "https://x.com@evil.example/person"),
            ("github_url", "https://github.com/synthetic/repository"),
            ("github_url", "https://github.com/settings"),
            ("github_url", "https://github.com.evil.example/synthetic"),
            ("personal_website_url", "javascript:alert(1)"),
            ("personal_website_url", "https://user@synthetic.example/about"),
        ):
            with self.subTest(field=field, url=url):
                initial = {"about_me": BIO, field: url}
                with patch.object(
                    shared_links.request_details, "profile_initial", return_value=initial
                ):
                    values = shared_links.canonical_values(self.Person())
                # An unusable link is left out, never rendered.
                self.assertEqual(values[field], "")
                self.assertEqual(values["about_me"], BIO)

    def test_the_first_consent_carries_the_values_not_only_the_timestamp(self):
        with patch.object(shared_links.request_details, "profile_initial") as initial:
            initial.return_value = {
                "about_me": BIO,
                "linkedin_url": LINKEDIN,
                "github_url": "",
                "x_url": "",
                "personal_website_url": "",
            }
            fields = shared_links.creation_consent(self.Person())
        self.assertEqual(fields["vouch_bio"], BIO)
        self.assertEqual(fields["vouch_display_name"], NAME)
        self.assertIsNotNone(fields["vouch_profile_consented_at"])
        self.assertIn("shared_links_saved_at", fields)

    def test_the_method_form_asks_only_rules_and_consent(self):
        self.assertEqual(
            set(JoinRulesForm(ask_rules=True, ask_consent=True).fields),
            {"rules_guidelines", "rules_asking", "rules_promotion", "public_profile_consent"},
        )
        self.assertEqual(
            set(JoinRulesForm(ask_rules=False, ask_consent=True).fields), {"public_profile_consent"}
        )
        form = JoinRulesForm({}, ask_rules=True, ask_consent=True)
        self.assertFalse(form.is_valid())
        self.assertEqual(set(form.errors), set(form.fields))
        self.assertTrue(
            {"about_me", "github_url", "linkedin_url", "email", "newsletter"}.isdisjoint(
                form.fields
            )
        )


class People:
    client: Client

    def person(self, name, *, verified=True):
        user = get_user_model().objects.create_user(
            username=f"vouch-profile-{name}", email=f"dev+vouch-profile-{name}@dtcdev.click"
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=verified, primary=True)
        return user

    def setUp(self):
        self.applicant = self.person("applicant")
        self.applicant.first_name, self.applicant.last_name = "Synthetic", "Applicant"
        self.applicant.save(update_fields=["first_name", "last_name"])
        self.member = self.person("member")
        Membership.objects.create(user=self.member, slack_user_id="UVOUCH001")
        LearnerProfile.objects.update_or_create(
            user=self.applicant,
            defaults={
                "about_me": BIO,
                "linkedin_url": LINKEDIN,
                "github_url": GITHUB,
                "company_name": "Private Company",
                "country": "Private Country",
            },
        )
        self.application = services.apply(self.applicant, sponsor=None)
        self.vouch_url = reverse("slack-access:vouch", args=[self.application.vouch_key])

    def consent_on(self, query=""):
        return self.client.post(VOUCH_PAGE + query, CONSENT)


class ProfilePageTests(People, TestCase):
    def test_the_profile_is_private_until_the_applicant_consents(self):
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        for text in (NAME, "Synthetic Applicant", BIO, LINKEDIN, GITHUB):
            self.assertNotContains(page, text)
        self.assertIn("no-store", page["Cache-Control"])

        # No editor on the request page, whatever the old link's parameters say.
        self.client.force_login(self.applicant)
        for query in ("?edit_profile=1", "?links=saved"):
            page = self.client.get(REQUEST + query)
            self.assertNotContains(page, "Edit your vouch profile")
            self.assertNotContains(page, 'value="shared_links"')
        page = self.client.get(self.vouch_url)
        self.assertContains(page, "Share your profile")
        self.assertIn(VOUCH_PAGE, page.context["own_action_url"])

    def test_consent_records_the_community_profile_and_shows_only_public_fields(self):
        self.client.force_login(self.applicant)
        self.assertEqual(self.consent_on().status_code, 302)
        self.application.refresh_from_db()
        self.assertEqual(self.application.vouch_bio, BIO)
        self.assertEqual(self.application.vouch_display_name, "Synthetic Applicant")
        self.assertIsNotNone(self.application.vouch_profile_consented_at)
        self.assertEqual(self.application.shared_links.count(), 2)
        self.assertEqual(
            sorted(self.application.shared_links.values_list("kind", "url")),
            [("github", GITHUB), ("linkedin", LINKEDIN)],
        )

        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        for text in ("Synthetic Applicant", BIO, LINKEDIN, GITHUB):
            self.assertContains(page, text)
        for text in (
            "Private Company",
            "Private Country",
            self.applicant.email,
            SLACK,
            POST,
        ):
            self.assertNotContains(page, text)
        self.assertContains(page, 'rel="noopener noreferrer nofollow"')
        # The profile itself was not touched: the record is a copy, not an editor.
        profile = LearnerProfile.objects.get(user=self.applicant)
        self.assertEqual((profile.about_me, profile.company_name), (BIO, "Private Company"))

    def test_a_later_private_edit_is_not_shared_until_confirmed_again(self):
        self.client.force_login(self.applicant)
        self.consent_on()
        self.application.refresh_from_db()
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="Private later bio")
        LearnerProfile.objects.filter(user=self.applicant).update(
            linkedin_url="https://www.linkedin.com/in/private-later/"
        )

        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, BIO)
        self.assertContains(page, LINKEDIN)
        for text in ("Private later bio", "private-later"):
            self.assertNotContains(page, text)
        # A fresh request reads the profile as it is now (the test's own user
        # object may still hold the row it read in setUp).
        applicant = get_user_model().objects.get(pk=self.applicant.pk)
        self.assertTrue(shared_links.changed(applicant, self.application))

        # The applicant's own vouch page says so, and the method page asks again.
        self.client.force_login(self.applicant)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, "changed since you approved")
        self.assertContains(page, "Review and share again")
        page = self.client.get(VOUCH_PAGE)
        self.assertContains(page, "changed since you approved")
        self.assertContains(page, "Share my updated profile")
        self.assertContains(page, self.vouch_url)

        self.assertEqual(self.consent_on().status_code, 302)
        self.application.refresh_from_db()
        self.assertFalse(
            shared_links.changed(
                get_user_model().objects.get(pk=self.applicant.pk), self.application
            )
        )
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, "Private later bio")
        self.assertNotContains(page, BIO)

    def test_legacy_consent_keeps_showing_what_was_approved(self):
        # A record from before the community profile was the source: its
        # values stay, and a different current profile is not shared.
        SharedLink.objects.create(application=self.application, kind="slack", url=SLACK)
        Application.objects.filter(pk=self.application.pk).update(
            vouch_profile_consented_at=timezone.now(),
            shared_links_saved_at=timezone.now(),
            vouch_display_name="Legacy Approved Name",
            vouch_bio="Legacy approved bio.",
        )
        SharedLink.objects.create(application=self.application, kind="github", url=GITHUB)
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        for text in ("Legacy Approved Name", "Legacy approved bio.", GITHUB):
            self.assertContains(page, text)
        for text in (BIO, LINKEDIN, "Synthetic Applicant", SLACK):
            self.assertNotContains(page, text)
        self.application.refresh_from_db()
        applicant = get_user_model().objects.get(pk=self.applicant.pk)
        self.assertTrue(shared_links.changed(applicant, self.application))

    def test_an_old_linkedin_only_share_stays_and_nothing_else(self):
        SharedLink.objects.create(application=self.application, kind="linkedin", url=LINKEDIN)
        SharedLink.objects.create(application=self.application, kind="post", url=POST)
        Application.objects.filter(pk=self.application.pk).update(
            shared_links_saved_at=timezone.now()
        )
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, LINKEDIN)
        for text in (BIO, GITHUB, POST, "Synthetic Applicant"):
            self.assertNotContains(page, text)
        self.assertEqual(shared_links.approved_values(self.application), {})

    def test_visibility_requires_owner_or_verified_active_member_and_ends_on_vouch(self):
        self.client.force_login(self.applicant)
        self.consent_on()
        stranger = self.person("stranger")
        unverified = self.person("unverified", verified=False)
        banned = self.person("banned")
        Membership.objects.create(user=unverified, slack_user_id="UVOUCH002")
        Membership.objects.create(user=banned, slack_user_id="UVOUCH003", banned_at=timezone.now())
        for user in (None, stranger, unverified, banned):
            with self.subTest(user=user), patch("slack_access.shared_links.listed") as listed:
                self.client.logout()
                if user is not None:
                    self.client.force_login(user)
                page = self.client.get(self.vouch_url)
                for text in ("Synthetic Applicant", BIO, GITHUB, self.applicant.email):
                    self.assertNotContains(page, text)
                listed.assert_not_called()

        self.client.force_login(self.member)
        self.assertEqual(self.client.post(self.vouch_url, {"acknowledge": "on"}).status_code, 200)
        self.assertNotContains(self.client.get(self.vouch_url), BIO)
        self.client.force_login(self.applicant)
        # The method page no longer offers a consent form, and the writer refuses.
        page = self.client.get(VOUCH_PAGE)
        self.assertNotContains(page, 'name="public_profile_consent"')
        with self.assertRaises(PermissionDenied):
            shared_links.consent(self.applicant)

    def test_linkedin_approval_evidence_remains_a_separate_private_path(self):
        self.client.force_login(self.applicant)
        evidence = LinkedInEvidence.objects.get(application=self.application)
        post = "https://www.linkedin.com/posts/synthetic-approval"
        response = self.client.post(
            REQUEST, {"action": "linkedin", "post_url": post, "profile_url": LINKEDIN}
        )
        self.assertEqual(response.status_code, 302)
        self.consent_on()
        evidence.refresh_from_db()
        self.assertEqual(evidence.post_url, post)
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, LINKEDIN)
        self.assertNotContains(page, post)
        self.assertNotContains(page, evidence.code)

    def test_incomplete_profile_shows_one_more_step_with_one_action(self):
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="")
        self.client.force_login(self.applicant)
        page = self.client.get(VOUCH_PAGE)
        self.assertContains(page, "One more step")
        self.assertContains(page, "Complete community profile")
        self.assertContains(page, "Add a short bio so members can see who you are")
        self.assertNotContains(page, 'name="public_profile_consent"')
        self.assertNotContains(page, self.vouch_url)
        # The canonical profile editor, returning to the vouch link.
        action = page.context["profile_form_url"]
        self.assertTrue(action.startswith(reverse("account_welcome") + "?next="))
        self.assertIn(unquote(VOUCH_PAGE), unquote(action))
        self.assertIn("vouch-link", action)
        self.assertEqual(page.context["state"], "step")

        # Complete: no step, the consent form only.
        LearnerProfile.objects.filter(user=self.applicant).update(about_me=BIO)
        page = self.client.get(VOUCH_PAGE)
        self.assertNotContains(page, "One more step")
        self.assertEqual(page.context["state"], "form")


@skipUnless(connection.features.has_select_for_update, "requires PostgreSQL row locks")
class ProfileLockingTests(People, TransactionTestCase):
    def test_consent_and_a_competing_vouch_share_the_decision_lock(self):
        self.client.force_login(self.applicant)
        self.assertFalse(transaction.get_connection().in_atomic_block)
        self.assertEqual(self.consent_on().status_code, 302)
        locked, release, completed = Event(), Event(), Event()
        outcome = []
        sponsor_id = self.member.slack_membership.pk

        def decide():
            close_old_connections()
            try:
                with transaction.atomic():
                    services._lock()
                    locked.set()
                    release.wait(timeout=15)
                    Application.objects.filter(pk=self.application.pk).update(sponsor_id=sponsor_id)
            finally:
                connections["default"].close()

        def save():
            close_old_connections()
            try:
                shared_links.consent(self.applicant)
            except PermissionDenied as error:
                outcome.append(error)
            finally:
                connections["default"].close()
                completed.set()

        decision, editor = Thread(target=decide), Thread(target=save)
        decision.start()
        try:
            self.assertTrue(locked.wait(timeout=10))
            editor.start()
            self.assertFalse(completed.wait(0.5))
        finally:
            release.set()
            decision.join(timeout=15)
            editor.join(timeout=15)
        self.assertTrue(completed.is_set())
        self.assertEqual(len(outcome), 1)
