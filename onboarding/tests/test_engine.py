"""The shared onboarding engine (issue #670, workstream W2a).

Synthetic people only; every address is a ``dev+...@dtcdev.click`` test address.
"""

from __future__ import annotations

import re
from datetime import timedelta
from urllib.parse import urlencode

from allauth.account.models import EmailAddress
from community_base.jobs.models import JobIntent
from community_base.jobs.registry import JobContext
from community_base.mail.models import EmailDelivery
from django.core import signing
from django.core.exceptions import ValidationError
from django.test import Client, RequestFactory, TestCase
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from accounts.models import User
from accounts.services.newsletter_relay import CONSENT_HANDLER
from courses.models.learner_profile import LearnerProfile
from onboarding import entry, partners, services
from onboarding.jobs import run_purge_expired
from onboarding.models import PendingIntent
from onboarding.registry import CompletionResult, get_handler, register, registered_kinds
from partners.models import PartnerCode
from slack_access.models import Application, Membership

#: The questionnaire is a profile-completion step for every signup (intake
#: 2955fb98): a short bio and optional links, never the entrance questions.
PROFILE = {
    "about_me": "I build synthetic pipelines",
    "linkedin_url": "https://www.linkedin.com/in/synthetic-engineer/",
}
#: What the questionnaire kept before the profile step: an intent started
#: then still carries it until its link expires. Only ``what`` still opens
#: the request; the other keys are carried over but never read.
LEGACY_ANSWERS = {
    "who": "A synthetic data engineer",
    "what": "I build synthetic pipelines",
    "work": "Synthetic Corp",
}
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")


def _address(name: str) -> str:
    return f"dev+onboarding-{name}@dtcdev.click"


def _member(name: str, *, verified: bool = True, bio: bool = False) -> User:
    email = _address(name)
    user = User.objects.create_user(username=f"onboarding-{name}", email=email)
    EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
    if bio:
        LearnerProfile.objects.create(user=user, about_me="Returning work")
    return user


def _deliveries(purpose: str):
    return EmailDelivery.objects.filter(purpose=purpose).order_by("created_at")


def _token(delivery) -> str:
    match = CONFIRM_LINK.search(delivery.context_data["confirm_url"])
    assert match is not None
    return match.group(1)


def _last_token(purpose: str = services.VERIFY_PURPOSE) -> str:
    delivery = _deliveries(purpose).last()
    assert delivery is not None
    return _token(delivery)


def _job_context() -> JobContext:
    import uuid

    return JobContext(
        job_id=uuid.uuid4(),
        correlation_id=None,
        attempt=1,
        worker_id="test",
        lease_token=uuid.uuid4(),
    )


class ModelAndRegistryTests(TestCase):
    def test_builtin_handlers_are_registered_and_unknown_kinds_refused(self):
        self.assertEqual(
            registered_kinds(), ("slack", "newsletter", "event", "series", "course", "download")
        )

        class Bogus:
            kind = "bogus"

        with self.assertRaises(ValueError):
            register(Bogus())  # type: ignore[arg-type]
        with self.assertRaises(LookupError):
            services.start_intent(action="partner", email=_address("x"), entrance=PROFILE)
        self.assertEqual(self.client.get("/onboarding/partner/").status_code, 404)

    def test_handler_interface_signature(self):
        handler = get_handler("slack")
        assert handler is not None
        self.assertEqual(handler.validate({"invite": "abc"}), {"invite": "abc"})
        with self.assertRaises(ValidationError):
            handler.validate({"invite": "x" * 600})


JOIN = "/slack?join=1"


def _join(client, data, query: str = ""):
    """Post the Join Slack form on /slack (AC revisions 4-5: the only Slack form)."""

    return client.post(
        f"{JOIN}{query}",
        {
            "public_profile_consent": "on",
            "rules_guidelines": "on",
            "rules_asking": "on",
            "rules_promotion": "on",
            **data,
        },
    )


class SlackEntryTests(TestCase):
    """Where a Slack journey starts now that /onboarding/slack/ is retired."""

    def test_retired_onboarding_slack_route_is_a_plain_404(self):
        with self.assertRaises(NoReverseMatch):
            reverse("onboarding:start", args=["slack"])
        for method in ("get", "post"):
            response = getattr(self.client, method)("/onboarding/slack/")
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("Location", response)
        # The other actions keep their entrance.
        self.assertEqual(
            reverse("onboarding:start", args=["newsletter"]), "/onboarding/newsletter/"
        )

    def test_anonymous_entry_goes_to_the_join_section_and_asks_to_sign_in(self):
        response = self.client.get("/community/slack/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/slack?join=1#join")
        self.assertIn("no-store", response["Cache-Control"])
        page = self.client.get(JOIN)
        self.assertContains(page, 'data-slack-join="signin"')
        self.assertContains(page, "Create a free account to join Slack")
        self.assertContains(page, "Create a free account")
        self.assertNotContains(page, 'name="about_me"')
        self.assertNotContains(page, 'name="email"')
        self.assertIn("no-store", page["Cache-Control"])

    def test_signed_in_join_section_shows_the_profile_step(self):
        self.client.force_login(_member("viewer"))
        page = self.client.get(JOIN)
        self.assertContains(page, 'data-slack-join="form"')
        self.assertContains(page, "Complete your profile")
        self.assertContains(page, "finish your profile so it has more trust")
        self.assertContains(page, "Short bio")
        for name in ("about_me", "linkedin_url", "x_url", "personal_website_url"):
            self.assertContains(page, f'name="{name}"')
        # Name, work, study and the email are never asked on the Slack step.
        for name in ("email", "who", "work", "not_working"):
            self.assertNotContains(page, f'name="{name}"')
        self.assertContains(page, "Request access")

    def test_a_domain_hand_off_to_slack_goes_to_the_join_section(self):
        request = RequestFactory().get("/")
        request.session = {}  # type: ignore[assignment]
        response = entry.begin(request, "slack", context={})
        self.assertEqual(response["Location"], "/slack?join=1#join")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(request.session, {})

    def test_unauthenticated_post_goes_to_sign_in_and_writes_nothing(self):
        response = _join(self.client, PROFILE)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/?next="))
        self.assertFalse(PendingIntent.objects.exists())


class UnverifiedSlackJourneyTests(TestCase):
    """A signed-in account whose email is not verified yet: one link, then the request."""

    def setUp(self):
        self.member = _member("visitor", verified=False)
        self.client.force_login(self.member)

    def _start(self, **extra):
        return _join(self.client, {**PROFILE, **extra})

    def test_questionnaire_requires_a_bio_and_valid_links(self):
        response = self._start(about_me="")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "a11y-error-summary")
        self.assertFalse(PendingIntent.objects.exists())
        response = self._start(x_url="https://example.com/not-x")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Enter a valid X profile URL")
        self.assertFalse(PendingIntent.objects.exists())
        response = self._start(x_url="https://twitter.com/synthetic_dev")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            PendingIntent.objects.get().answers["x_url"], "https://x.com/synthetic_dev"
        )

    def test_start_sends_one_link_and_creates_nothing_yet(self):
        page = self.client.get(JOIN)
        self.assertContains(page, "to confirm your address")
        response = self._start()
        intent = PendingIntent.objects.get()
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(intent.user_id, self.member.pk)
        self.assertEqual(_deliveries(services.VERIFY_PURPOSE).count(), 1)
        delivery = _deliveries(services.VERIFY_PURPOSE).get()
        self.assertEqual(delivery.recipient_email, _address("visitor"))
        self.assertEqual(delivery.context_data["action_title"], "join DataTalks.Club Slack")
        self.assertFalse(Application.objects.exists())
        self.assertFalse(LearnerProfile.objects.filter(user=self.member).exists())
        self.assertNotIn(_address("visitor"), delivery.context_data["confirm_url"])
        sent = self.client.get(response["Location"])
        self.assertContains(sent, "Check your email")
        # "Wrong address? Start again" returns to the Join Slack section.
        self.assertContains(sent, 'href="/slack?join=1#join">Start again')
        # Another browser cannot read the page.
        self.client.logout()
        self.assertEqual(self.client.get(response["Location"]).status_code, 404)

    def test_link_get_and_head_never_complete(self):
        self._start()
        url = reverse("onboarding:confirm", args=[_last_token()])
        self.assertContains(self.client.get(url), "Confirm my email")
        self.assertEqual(self.client.head(url).status_code, 200)
        intent = PendingIntent.objects.get()
        self.assertIsNone(intent.completed_at)
        self.assertFalse(Application.objects.exists())
        self.assertFalse(_deliveries(services.FOLLOWUP_PURPOSE).exists())

    def test_confirm_creates_request_profile_and_one_followup(self):
        self._start()
        url = reverse("onboarding:confirm", args=[_last_token()])
        # The follow-up is one job row written with the intent; it is
        # recorded when the job runs after commit.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertTrue(EmailAddress.objects.get(user=self.member).verified)
        # The Slack step completes the profile.
        profile = LearnerProfile.objects.get(user=self.member)
        self.assertEqual(profile.about_me, PROFILE["about_me"])
        self.assertEqual(profile.linkedin_url, PROFILE["linkedin_url"])
        application = Application.objects.get(user=self.member)
        self.assertEqual(application.state, Application.State.PENDING)
        intent = PendingIntent.objects.get()
        self.assertIsNotNone(intent.completed_at)
        self.assertIsNotNone(intent.verified_at)
        self.assertEqual(intent.entrance, {})
        self.assertEqual(intent.answers, {})
        followup = _deliveries(services.FOLLOWUP_PURPOSE).get()
        self.assertTrue(followup.context_data["slack_url"].endswith("/community/slack/"))
        self.assertTrue(followup.context_data["slack_request"])
        self.assertNotIn("slack.com", str(followup.context_data))
        page = self.client.get("/community/slack/")
        self.assertContains(page, "Status: Awaiting approval")

    def test_repeated_confirmation_completes_exactly_once(self):
        self._start()
        url = reverse("onboarding:confirm", args=[_last_token()])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url)
            second = self.client.post(url)
        intent = PendingIntent.objects.get()
        self.assertRedirects(
            second,
            reverse("onboarding:done", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(Application.objects.count(), 1)
        self.assertEqual(_deliveries(services.FOLLOWUP_PURPOSE).count(), 1)
        with self.captureOnCommitCallbacks(execute=True):
            again = services.complete_intent(intent)
        self.assertTrue(again.already_done)
        self.assertEqual(_deliveries(services.FOLLOWUP_PURPOSE).count(), 1)
        # The follow-up job is keyed per intent: one row, however often queued.
        self.assertEqual(JobIntent.objects.filter(handler="onboarding.send-followup").count(), 1)

    def test_expired_link_offers_resend_and_the_new_link_completes(self):
        self._start()
        old_token = _last_token()
        PendingIntent.objects.update(
            expires_at=timezone.now() - timedelta(minutes=1),
            last_sent_at=timezone.now() - timedelta(minutes=5),
        )
        url = reverse("onboarding:confirm", args=[old_token])
        expired = self.client.get(url)
        self.assertEqual(expired.status_code, 410)
        self.assertContains(expired, "Send a new link", status_code=410)
        self.assertEqual(self.client.post(url).status_code, 410)
        self.assertFalse(Application.objects.exists())
        resent = self.client.post(url, {"action": "resend"})
        self.assertContains(resent, "We sent a new link")
        self.assertEqual(_deliveries(services.VERIFY_PURPOSE).count(), 2)
        self.assertIsNone(services.intent_for_token(old_token))
        new_token = _last_token()
        self.assertNotEqual(new_token, old_token)
        self.client.post(reverse("onboarding:confirm", args=[new_token]))
        self.assertEqual(Application.objects.count(), 1)

    def test_resend_has_a_cooldown_and_a_cap(self):
        self._start()
        intent = PendingIntent.objects.get()
        self.assertEqual(services.resend(intent), services.COOLDOWN)
        later = timezone.now() + timedelta(minutes=2)
        for step in range(services.MAX_SENDS - 1):
            self.assertEqual(
                services.resend(intent, now=later + timedelta(minutes=2 * step)), services.SENT
            )
        self.assertEqual(services.resend(intent, now=later + timedelta(hours=1)), services.LIMIT)
        self.assertEqual(_deliveries(services.VERIFY_PURPOSE).count(), services.MAX_SENDS)

    def test_an_expired_link_survives_other_signups_for_its_resend(self):
        self._start()
        PendingIntent.objects.update(expires_at=timezone.now() - timedelta(days=2))
        services.start_intent(action="slack", email=_address("other"), answers=PROFILE)
        self.assertEqual(PendingIntent.objects.count(), 2)
        services.purge_expired()
        self.assertEqual(PendingIntent.objects.count(), 2)
        PendingIntent.objects.filter(email_normalized=_address("visitor")).update(
            expires_at=timezone.now() - services.PURGE_AFTER - timedelta(days=1)
        )
        # A submit no longer purges (intake 3ce11420): the worker's daily job does.
        services.start_intent(action="slack", email=_address("third"), answers=PROFILE)
        self.assertTrue(PendingIntent.objects.filter(email_normalized=_address("visitor")).exists())
        run_purge_expired(_job_context(), {})
        self.assertFalse(
            PendingIntent.objects.filter(email_normalized=_address("visitor")).exists()
        )
        self.assertEqual(PendingIntent.objects.count(), 2)

    def test_one_address_gets_a_bounded_number_of_requests_a_day(self):
        for position in range(services.DAILY_ADDRESS_INTENTS + 2):
            PartnerCode.objects.create(
                partner_name="Synthetic",
                code=f"CODE{position}",
                destination="/community/slack/",
                expires_at=timezone.now() + timedelta(days=30),
            )
            services.start_intent(
                action="slack",
                email=_address("target"),
                answers=PROFILE,
                context={"partner_code": f"CODE{position}"},
            )
        self.assertEqual(PendingIntent.objects.count(), services.DAILY_ADDRESS_INTENTS + 2)
        self.assertEqual(
            _deliveries(services.VERIFY_PURPOSE).count(), services.DAILY_ADDRESS_INTENTS
        )
        unsent = PendingIntent.objects.filter(send_count=0).first()
        assert unsent is not None
        self.assertEqual(services.resend(unsent), services.LIMIT)

    def test_resubmit_reuses_the_open_intent(self):
        self._start()
        PendingIntent.objects.update(last_sent_at=timezone.now() - timedelta(minutes=5))
        self._start(about_me="Changed bio")
        intent = PendingIntent.objects.get()
        self.assertEqual(intent.answers["about_me"], "Changed bio")
        self.assertEqual(intent.send_count, 2)

    def test_unknown_link_is_a_404(self):
        response = self.client.get(reverse("onboarding:confirm", args=["not-a-token"]))
        self.assertEqual(response.status_code, 404)

    def test_confirming_in_another_browser_never_signs_anyone_in(self):
        self._start()
        other = Client()
        response = other.post(reverse("onboarding:confirm", args=[_last_token()]))
        intent = PendingIntent.objects.get()
        self.assertRedirects(
            response,
            reverse("onboarding:done", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertNotIn("_auth_user_id", other.session)
        self.assertEqual(intent.user_id, self.member.pk)
        self.assertTrue(EmailAddress.objects.get(user=self.member).verified)
        self.assertEqual(Application.objects.get().user_id, self.member.pk)
        done = other.get(response["Location"])
        self.assertContains(done, "Sign in to see your request")
        self.assertContains(done, "Your request to join DataTalks.Club Slack is in.")

    def test_member_invitation_link_is_carried_into_the_request(self):
        sponsor_user = _member("sponsor")
        sponsor = Membership.objects.create(user=sponsor_user, slack_user_id="USYNTHONB")
        token = signing.dumps(sponsor.pk, salt="slack-member-invite")
        response = self.client.get(f"/community/slack/?invite={token}")
        self.assertEqual(
            response["Location"], f"/slack?{urlencode({'join': 1, 'invite': token})}#join"
        )
        page = self.client.get(f"{JOIN}&{urlencode({'invite': token})}")
        self.assertContains(page, f'name="invite" value="{token}"')
        self._start(invite=token)
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(Application.objects.get().sponsor_id, sponsor.pk)


class MemberJourneyTests(TestCase):
    def test_returning_member_sees_prefilled_profile_and_completes_at_once(self):
        member = _member("returning", bio=True)
        profile = LearnerProfile.objects.get(user=member)
        profile.linkedin_url = "https://www.linkedin.com/in/returning/"
        profile.save(update_fields=["linkedin_url"])
        self.client.force_login(member)
        response = self.client.get("/community/slack/")
        self.assertEqual(response["Location"], "/slack?join=1#join")
        page = self.client.get(JOIN)
        self.assertContains(page, "Complete your profile")
        # A saved intro fills an empty bio; the saved LinkedIn URL is prefilled.
        self.assertContains(page, "Returning work")
        self.assertContains(page, 'value="https://www.linkedin.com/in/returning/"')
        self.assertNotContains(page, 'name="who"')
        self.assertNotContains(page, 'name="email"')
        self.assertNotContains(page, "to confirm your address")
        with self.captureOnCommitCallbacks(execute=True):
            response = _join(
                self.client,
                {
                    "about_me": "Returning work",
                    "linkedin_url": "https://www.linkedin.com/in/returning/",
                    "x_url": "https://x.com/returning",
                },
            )
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertFalse(_deliveries(services.VERIFY_PURPOSE).exists())
        application = Application.objects.get(user=member)
        self.assertEqual(application.state, Application.State.PENDING)
        profile = LearnerProfile.objects.get(user=member)
        self.assertEqual(profile.x_url, "https://x.com/returning")
        self.assertEqual(profile.about_me, "Returning work")
        self.assertEqual(_deliveries(services.FOLLOWUP_PURPOSE).count(), 1)
        intent = PendingIntent.objects.get()
        self.assertIsNone(intent.verified_at)
        # The request now exists: the Slack page is the request page itself,
        # and the join section shows the request instead of the form.
        self.assertContains(self.client.get("/community/slack/"), "Status: Awaiting approval")
        self.assertContains(self.client.get(JOIN), 'data-slack-join="application"')

    def test_a_second_post_with_a_request_writes_nothing(self):
        member = _member("resume", bio=True)
        self.client.force_login(member)
        _join(self.client, PROFILE)
        again = _join(self.client, {"about_me": "Something else"})
        self.assertEqual(again["Location"], "/slack?join=1#join")
        self.assertEqual(Application.objects.filter(user=member).count(), 1)
        self.assertEqual(PendingIntent.objects.count(), 1)
        self.assertEqual(LearnerProfile.objects.get(user=member).about_me, PROFILE["about_me"])

    def test_verified_member_without_answers_completes_without_email(self):
        member = _member("fresh")
        self.client.force_login(member)
        page = self.client.get(JOIN)
        self.assertContains(page, 'name="about_me"')
        self.assertNotContains(page, 'name="who"')
        self.assertNotContains(page, 'name="email"')
        _join(self.client, PROFILE)
        self.assertTrue(Application.objects.filter(user=member).exists())
        self.assertFalse(_deliveries(services.VERIFY_PURPOSE).exists())

    def test_the_form_prefills_and_saves_the_profile_bio(self):
        member = _member("edit", bio=True)
        profile = LearnerProfile.objects.get(user=member)
        profile.about_me = "Old bio"
        profile.save(update_fields=["about_me"])
        self.client.force_login(member)
        page = self.client.get(JOIN)
        self.assertContains(page, "Old bio")
        _join(self.client, {"about_me": "New bio"})
        self.assertEqual(LearnerProfile.objects.get(user=member).about_me, "New bio")
        self.assertTrue(Application.objects.filter(user=member).exists())

    def test_changed_email_must_be_verified_again(self):
        member = _member("changing", bio=True)
        member.email = _address("changed")
        member.save(update_fields=["email"])
        self.assertFalse(services.member_can_reuse(member))
        self.client.force_login(member)
        page = self.client.get(JOIN)
        self.assertContains(page, "to confirm your address")
        _join(self.client, PROFILE)
        self.assertFalse(Application.objects.exists())
        delivery = _deliveries(services.VERIFY_PURPOSE).get()
        self.assertEqual(delivery.recipient_email, _address("changed"))
        self.client.post(reverse("onboarding:confirm", args=[_token(delivery)]))
        self.assertTrue(EmailAddress.objects.get(user=member, email=_address("changed")).verified)
        self.assertTrue(Application.objects.filter(user=member).exists())

    def test_email_changed_after_the_link_was_sent_fails_closed(self):
        member = _member("moving", verified=False)
        self.client.force_login(member)
        _join(self.client, PROFILE)
        token = _last_token()
        member.email = _address("moved")
        member.save(update_fields=["email"])
        response = self.client.post(reverse("onboarding:confirm", args=[token]))
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, 'href="/slack?join=1#join">Start again', status_code=409)
        self.assertFalse(Application.objects.exists())
        self.assertIsNone(PendingIntent.objects.get().completed_at)


class NewsletterTests(TestCase):
    def test_newsletter_consent_box_is_required_and_explicit(self):
        page = self.client.get("/onboarding/newsletter/")
        self.assertContains(page, 'name="newsletter"')
        self.assertNotContains(page, 'name="newsletter" checked')
        response = self.client.post(
            "/onboarding/newsletter/", {"email": _address("reader"), **PROFILE}
        )
        self.assertContains(response, "Tick the box to subscribe")
        self.assertFalse(PendingIntent.objects.exists())
        with self.assertRaises(ValidationError):
            services.start_intent(action="newsletter", email=_address("reader"), entrance=PROFILE)

    def test_confirmed_newsletter_signup_goes_through_the_queued_relay_pipeline(self):
        from accounts.tests.relay_fixtures import RELAY_SETTINGS
        from core.models import PendingNewsletterSignup

        self.client.post(
            "/onboarding/newsletter/",
            {"email": _address("reader"), **PROFILE, "newsletter": "on"},
        )
        intent = PendingIntent.objects.get()
        self.assertTrue(intent.newsletter_consent)
        self.assertIsNotNone(intent.consented_at)
        self.assertFalse(PendingNewsletterSignup.objects.exists())
        user_count = User.objects.count()
        with self.settings(COMMUNITY_BASE=RELAY_SETTINGS):
            response = self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertRedirects(
            response,
            reverse("onboarding:done", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(User.objects.count(), user_count + 1)
        # The one newsletter pipeline: the form's queued Relay signup, whose
        # welcome email is the follow-up.  No second (account-consent) push.
        self.assertEqual(PendingNewsletterSignup.objects.get().normalized_email, _address("reader"))
        user = User.objects.get(email=_address("reader"))
        # The account remembers the decision without a push of its own.
        self.assertTrue(user.newsletter_subscribed)
        self.assertEqual(user.newsletter_consent_source, "newsletter form")
        self.assertFalse(JobIntent.objects.filter(handler=CONSENT_HANDLER).exists())
        done = self.client.get(response["Location"])
        self.assertContains(done, "subscribed to the weekly DataTalks.Club newsletter")
        self.assertContains(done, "Join DataTalks.Club Slack")
        self.assertContains(done, 'href="/slack?join=1#join"')
        self.assertFalse(Application.objects.exists())
        self.assertFalse(_deliveries(services.FOLLOWUP_PURPOSE).exists())

    def test_slack_signup_subscribes_only_when_the_box_is_ticked(self):
        for name, ticked in (("unticked", False), ("ticked", True)):
            with self.subTest(ticked=ticked):
                member = _member(name, verified=False)
                self.client.force_login(member)
                data = dict(PROFILE)
                if ticked:
                    data["newsletter"] = "on"
                _join(self.client, data)
                self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
                member.refresh_from_db()
                self.assertEqual(member.newsletter_subscribed, ticked)

    def test_no_newsletter_message_promises_a_slack_invite(self):
        from core.newsletter import MESSAGES

        for message in MESSAGES.values():
            self.assertNotIn("Slack", message)


class ProfileStepTests(TestCase):
    """Every questionnaire completes the profile (intake 2955fb98)."""

    def _start(self, email: str, *, user=None, entrance=None):
        return services.start_intent(
            action="newsletter", email=email, user=user, entrance=entrance, newsletter=True
        ).intent

    def test_a_signed_in_start_saves_the_profile_details(self):
        member = _member("own", verified=False)
        LearnerProfile.objects.create(user=member, about_me="Old bio")
        intent = self._start(member.email, user=member, entrance={**PROFILE, "about_me": "New bio"})
        with self.captureOnCommitCallbacks(execute=True):
            services.complete_intent(intent, proven=True)
        profile = LearnerProfile.objects.get(user=member)
        self.assertEqual(profile.about_me, "New bio")
        self.assertEqual(profile.linkedin_url, PROFILE["linkedin_url"])
        # The profile step is done: the next signup skips the questionnaire.
        # (A fresh read: the object above still holds the state from its start.)
        self.assertFalse(entry.needs_questionnaire(User.objects.get(pk=member.pk)))

    def test_a_visitor_only_fills_the_profile_of_an_existing_account(self):
        # Anyone can type someone else's address: the click fills empty fields.
        existing = _member("kept")
        LearnerProfile.objects.create(
            user=existing, about_me="Kept bio", linkedin_url="https://www.linkedin.com/in/kept/"
        )
        intent = self._start(
            existing.email,
            entrance={
                "about_me": "Typed by a visitor",
                "linkedin_url": "https://www.linkedin.com/in/typed/",
                "x_url": "https://x.com/typed",
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            services.complete_intent(intent, proven=True)
        profile = LearnerProfile.objects.get(user=existing)
        self.assertEqual(profile.about_me, "Kept bio")
        self.assertEqual(profile.linkedin_url, "https://www.linkedin.com/in/kept/")
        self.assertEqual(profile.x_url, "https://x.com/typed")

    def test_an_intent_from_before_the_profile_step_shows_and_saves_no_old_answers(self):
        from accounts.tests.relay_fixtures import RELAY_SETTINGS

        email = _address("old-link")
        self._start(email, entrance=LEGACY_ANSWERS)
        url = reverse("onboarding:confirm", args=[_last_token()])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "These answers were sent with this request")
        self.assertNotContains(page, "Who are you?")
        self.assertNotContains(page, LEGACY_ANSWERS["who"])
        with self.settings(COMMUNITY_BASE=RELAY_SETTINGS):
            self.client.post(url)
        account = User.objects.get(email=email)
        self.assertTrue(account.newsletter_subscribed)
        self.assertFalse(LearnerProfile.objects.filter(user=account).exists())
        # Nothing was saved, so the next signup asks for the profile step once.
        self.assertTrue(entry.needs_questionnaire(account))

    def test_a_slack_request_from_before_the_profile_step_opens_with_its_own_answers(self):
        email = _address("old-slack")
        intent = services.start_intent(action="slack", email=email, entrance=LEGACY_ANSWERS).intent
        with self.captureOnCommitCallbacks(execute=True):
            services.complete_intent(intent, proven=True)
        account = User.objects.get(email=email)
        application = Application.objects.get(user=account)
        self.assertEqual(application.state, Application.State.PENDING)
        # The old questionnaire's bio still opens the request, in memory;
        # nothing stores the removed answers.
        self.assertEqual(LearnerProfile.objects.get(user=account).about_me, LEGACY_ANSWERS["what"])


class PartnerHookTests(TestCase):
    def test_partner_code_is_kept_and_handed_to_hooks_without_blocking(self):
        seen = []

        def hook(user, intent):
            seen.append((user.pk, intent.context["partner_code"]))

        def broken(user, intent):
            raise RuntimeError("synthetic hook failure")

        partners.register_partner_hook(broken)
        partners.register_partner_hook(hook)
        self.addCleanup(partners.unregister_partner_hook, broken)
        self.addCleanup(partners.unregister_partner_hook, hook)
        PartnerCode.objects.create(
            partner_name="Synthetic Acme",
            code="ACME-2027",
            destination="/community/slack/",
            expires_at=timezone.now() + timedelta(days=30),
        )
        redirect = self.client.get("/community/slack/?code=ACME-2027")
        self.assertEqual(redirect["Location"], "/slack?join=1&code=ACME-2027#join")
        partner = _member("partner", verified=False)
        self.client.force_login(partner)
        _join(self.client, {**PROFILE, "code": "ACME-2027"}, "&code=ACME-2027")
        self.assertEqual(PendingIntent.objects.get().context, {"partner_code": "ACME-2027"})
        with self.assertLogs("onboarding.partners", "ERROR") as logs:
            self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(seen, [(partner.pk, "ACME-2027")])
        self.assertTrue(Application.objects.filter(user=partner).exists())

    def test_malformed_partner_code_is_dropped(self):
        self.assertEqual(partners.clean_partner_code("bad code!"), "")
        self.assertEqual(partners.clean_partner_code(None), "")
        self.client.force_login(_member("odd", verified=False))
        _join(self.client, {**PROFILE, "code": "bad code!"})
        self.assertEqual(PendingIntent.objects.get().context, {})


class HandlerContractTests(TestCase):
    def test_complete_returns_url_and_message_for_the_request_page(self):
        member = _member("contract", bio=True)
        handler = get_handler("slack")
        assert handler is not None
        intent = PendingIntent(action="slack", context={})
        result = handler.complete(member, intent)
        self.assertIsInstance(result, CompletionResult)
        self.assertEqual(result.url, "/community/slack/")

    def test_banned_account_gets_the_request_page_explanation_not_a_loop(self):
        member = _member("banned", bio=True)
        Membership.objects.create(user=member, slack_user_id="USYNTHBAN", banned_at=timezone.now())
        self.client.force_login(member)
        _join(self.client, PROFILE)
        self.assertFalse(Application.objects.exists())
        self.assertIn("could not open", PendingIntent.objects.get().result_message)
        response = self.client.get("/community/slack/")
        # No loop back to the join form: the request page explains.
        self.assertNotIn("join=1", response.get("Location", ""))
        self.assertNotEqual(response.get("Location"), "/onboarding/slack/")


class MemberQuestionnaireInitialTests(TestCase):
    """The start view's prefills and verification flag share one member read.

    ``GET /onboarding/<action>/`` rendered both from separate round trips
    (the profile row for the bio/links prefills, the verified-address row
    for the "we'll send a link" note).  Both ride ``member_state``'s single
    SELECT, so a signed-in GET costs one standby read instead of two.
    """

    def test_prefills_and_flag_match_the_separate_reads_in_one_query(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from slack_access.request_details import profile_initial

        member = _member("questionnaire", verified=False, bio=True)
        with CaptureQueriesContext(connection) as queries:
            initial, needs_verification = services.member_questionnaire_initial(member)
        self.assertEqual(initial, profile_initial(member))
        self.assertTrue(needs_verification)
        # The member row, profile join and verified/confirmed/social EXISTS.
        self.assertLessEqual(len(queries), 1)

    def test_verified_member_needs_no_link_and_anonymous_gets_nothing(self):
        member = _member("verified-questionnaire", verified=True, bio=True)
        initial, needs_verification = services.member_questionnaire_initial(member)
        self.assertIn("about_me", initial)
        self.assertFalse(needs_verification)
        self.assertEqual(services.member_questionnaire_initial(None), ({}, False))
