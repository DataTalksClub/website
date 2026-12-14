"""Consent, authorization and readback for the Slack vouch profile."""

from threading import Event, Thread
from unittest import skipUnless
from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, connections, transaction
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from courses.models.learner_profile import LearnerProfile
from onboarding.forms import EntranceForm, SlackEntranceForm
from slack_access import services, shared_links
from slack_access.forms import VouchLinksForm
from slack_access.models import Application, LinkedInEvidence, Membership, SharedLink

REQUEST = "/community/slack/"
BIO = "A synthetic applicant builds data pipelines."
NAME = "Synthetic Public Name"
LINKEDIN = "https://www.linkedin.com/in/synthetic-public/"
GITHUB = "https://github.com/synthetic-public"
X = "https://x.com/synthetic_x"
WEBSITE = "https://synthetic.example/about"
SLACK = "https://example.slack.com/team/U0123456789"
POST = "https://x.com/synthetic_x/status/123"
CONSENT = {"public_profile_consent": "on"}
PROFILE = {
    "display_name": NAME,
    "about_me": BIO,
    "linkedin_url": LINKEDIN,
    "github_url": GITHUB,
    "x_url": X,
}


class ProfileFormTests(SimpleTestCase):
    def test_both_forms_require_explicit_consent_and_the_bio(self):
        for form, required_fields in (
            (VouchLinksForm({}), {"about_me", "public_profile_consent"}),
            (
                SlackEntranceForm({}, ask_email=False, ask_newsletter=True),
                {
                    "about_me",
                    "public_profile_consent",
                    "rules_guidelines",
                    "rules_asking",
                    "rules_promotion",
                },
            ),
        ):
            self.assertFalse(form.is_valid())
            self.assertEqual(set(form.errors), required_fields)
            self.assertEqual(list(form.fields)[-1], "public_profile_consent")
            self.assertTrue(
                {"share_linkedin", "slack_profile_url", "post_url"}.isdisjoint(form.fields)
            )
        generic = EntranceForm(ask_email=True, ask_newsletter=True)
        self.assertNotIn("public_profile_consent", generic.fields)
        self.assertNotIn("github_url", generic.fields)

    def test_normalizes_profile_addresses_without_fetching(self):
        form = VouchLinksForm(
            {
                **CONSENT,
                "about_me": BIO,
                "linkedin_url": "http://de.linkedin.com/in/synthetic-public/?trk=x#frag",
                "github_url": GITHUB + "/?utm_source=x#frag",
                "x_url": "https://mobile.twitter.com/synthetic_x/?guest=x#frag",
                "personal_website_url": "synthetic.example/about?private=x#frag",
            }
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.profile_answers(),
            {
                "about_me": BIO,
                "linkedin_url": "https://de.linkedin.com/in/synthetic-public/",
                "github_url": GITHUB,
                "x_url": X,
                "personal_website_url": WEBSITE,
                "public_profile_consent": True,
            },
        )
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
                form = VouchLinksForm({**CONSENT, "about_me": BIO, field: url})
                self.assertFalse(form.is_valid())
                self.assertIn(field, form.errors)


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
        self.member = self.person("member")
        Membership.objects.create(user=self.member, slack_user_id="UVOUCH001")
        LearnerProfile.objects.update_or_create(
            user=self.applicant,
            defaults={"about_me": "Private bio", "linkedin_url": LINKEDIN, "github_url": GITHUB},
        )
        self.application = services.apply(self.applicant, sponsor=None)
        self.vouch_url = reverse("slack-access:vouch", args=[self.application.vouch_key])

    def edit(self, data):
        return self.client.post(REQUEST, {"action": "shared_links", **data})


class ProfilePageTests(People, TestCase):
    def test_preexisting_profile_and_old_share_rows_remain_private_until_new_consent(self):
        for kind, url in (("linkedin", LINKEDIN), ("slack", SLACK), ("post", POST)):
            SharedLink.objects.create(application=self.application, kind=kind, url=url)
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        for text in ("Private bio", LINKEDIN, GITHUB, SLACK, POST):
            self.assertNotContains(page, text)
        self.assertIn("no-store", page["Cache-Control"])

        self.client.force_login(self.applicant)
        editor = self.client.get(REQUEST)
        form = editor.context["links_form"]
        self.assertEqual(form["about_me"].value(), "Private bio")
        self.assertEqual(form["github_url"].value(), GITHUB)
        self.assertFalse(form["public_profile_consent"].value())
        self.assertEqual(self.edit(PROFILE).status_code, 200)
        self.application.refresh_from_db()
        self.assertIsNone(self.application.vouch_profile_consented_at)
        self.assertEqual(self.application.shared_links.count(), 3)

    def test_existing_request_keeps_only_the_link_it_already_shared(self):
        SharedLink.objects.create(application=self.application, kind="linkedin", url=LINKEDIN)
        SharedLink.objects.create(application=self.application, kind="post", url=POST)
        Application.objects.filter(pk=self.application.pk).update(
            shared_links_saved_at=timezone.now()
        )
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, LINKEDIN)
        for text in ("Private bio", GITHUB, POST):
            self.assertNotContains(page, text)

    def test_save_uses_snapshots_keeps_legacy_rows_and_preserves_private_fields(self):
        for kind, url in (("slack", SLACK), ("post", POST)):
            SharedLink.objects.create(application=self.application, kind=kind, url=url)
        self.client.force_login(self.applicant)
        self.assertEqual(self.edit({**CONSENT, **PROFILE}).status_code, 302)
        self.application.refresh_from_db()
        self.assertEqual(self.application.vouch_bio, BIO)
        self.assertEqual(self.application.vouch_display_name, NAME)
        self.assertIsNotNone(self.application.vouch_profile_consented_at)
        self.assertEqual(self.application.shared_links.count(), 5)
        self.assertContains(self.client.get(self.vouch_url), BIO)
        LearnerProfile.objects.filter(user=self.applicant).update(about_me="Private later bio")
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        for text in (NAME, BIO, LINKEDIN, GITHUB, X):
            self.assertContains(page, text)
        for text in ("Private later bio", SLACK, POST, self.applicant.email):
            self.assertNotContains(page, text)
        self.assertContains(page, 'rel="noopener noreferrer nofollow"')

        self.client.force_login(self.applicant)
        self.assertEqual(self.edit({**CONSENT, "about_me": BIO, "github_url": ""}).status_code, 302)
        self.application.refresh_from_db()
        self.assertEqual(shared_links.listed(self.application), [])
        self.assertEqual(self.application.shared_links.count(), 2)
        self.assertEqual(LearnerProfile.objects.get(user=self.applicant).github_url, GITHUB)

    def test_visibility_requires_owner_or_verified_active_member_and_ends_on_vouch(self):
        self.client.force_login(self.applicant)
        self.edit({**CONSENT, **PROFILE})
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
                self.assertNotContains(page, NAME)
                self.assertNotContains(page, BIO)
                self.assertNotContains(page, GITHUB)
                listed.assert_not_called()

        self.client.force_login(self.member)
        self.assertEqual(self.client.post(self.vouch_url, {"acknowledge": "on"}).status_code, 200)
        self.assertNotContains(self.client.get(self.vouch_url), BIO)
        self.client.force_login(self.applicant)
        self.assertEqual(self.edit({**CONSENT, **PROFILE}).status_code, 403)

    def test_linkedin_approval_evidence_remains_a_separate_private_path(self):
        self.client.force_login(self.applicant)
        evidence = LinkedInEvidence.objects.get(application=self.application)
        post = "https://www.linkedin.com/posts/synthetic-approval"
        response = self.client.post(
            REQUEST, {"action": "linkedin", "post_url": post, "profile_url": LINKEDIN}
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.edit({**CONSENT, **PROFILE}).status_code, 302)
        evidence.refresh_from_db()
        self.assertEqual(evidence.post_url, post)
        self.client.force_login(self.member)
        page = self.client.get(self.vouch_url)
        self.assertContains(page, LINKEDIN)
        self.assertNotContains(page, post)
        self.assertNotContains(page, evidence.code)


@skipUnless(connection.features.has_select_for_update, "requires PostgreSQL row locks")
class ProfileLockingTests(People, TransactionTestCase):
    def test_editor_and_competing_vouch_share_the_decision_lock(self):
        self.client.force_login(self.applicant)
        self.assertFalse(transaction.get_connection().in_atomic_block)
        self.assertEqual(self.edit({**CONSENT, **PROFILE}).status_code, 302)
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
                shared_links.save(self.applicant, {**PROFILE, "public_profile_consent": True})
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
