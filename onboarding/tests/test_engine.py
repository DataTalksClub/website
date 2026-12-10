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
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.services.newsletter_relay import CONSENT_HANDLER
from onboarding import partners, services
from onboarding.jobs import run_purge_expired
from onboarding.models import EntranceAnswers, PendingIntent
from onboarding.registry import CompletionResult, get_handler, register, registered_kinds
from partners.models import PartnerCode
from slack_access.models import Application, Membership

ANSWERS = {
    "who": "A synthetic data engineer",
    "what": "I build synthetic pipelines",
    "work": "Synthetic Corp",
}
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")


def _address(name: str) -> str:
    return f"dev+onboarding-{name}@dtcdev.click"


def _member(name: str, *, verified: bool = True, answers: bool = False) -> User:
    email = _address(name)
    user = User.objects.create_user(username=f"onboarding-{name}", email=email)
    EmailAddress.objects.create(user=user, email=email, verified=verified, primary=True)
    if answers:
        EntranceAnswers.objects.create(
            user=user,
            who="A returning member",
            what="Returning work",
            work="Returning Corp",
            answered_at=timezone.now(),
        )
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
    def test_work_answer_records_the_explicit_not_working_answer(self):
        user = _member("model")
        answers = EntranceAnswers(user=user, who="x", what="y", work="Uni", not_working=False)
        self.assertEqual(answers.work_answer, "Uni")
        answers.not_working = True
        answers.work = ""
        self.assertEqual(answers.work_answer, "Not currently working")
        answers.work = "career break"
        self.assertEqual(answers.work_answer, "Not currently working (career break)")

    def test_builtin_handlers_are_registered_and_unknown_kinds_refused(self):
        self.assertEqual(
            registered_kinds(), ("slack", "newsletter", "event", "series", "course", "download")
        )

        class Bogus:
            kind = "bogus"

        with self.assertRaises(ValueError):
            register(Bogus())  # type: ignore[arg-type]
        with self.assertRaises(LookupError):
            services.start_intent(action="partner", email=_address("x"), entrance=ANSWERS)
        self.assertEqual(self.client.get("/onboarding/partner/").status_code, 404)

    def test_handler_interface_signature(self):
        handler = get_handler("slack")
        assert handler is not None
        self.assertEqual(handler.validate({"invite": "abc"}), {"invite": "abc"})
        with self.assertRaises(ValidationError):
            handler.validate({"invite": "x" * 600})


class AnonymousSlackJourneyTests(TestCase):
    def _start(self, name="visitor", **extra):
        data = {"email": _address(name), **ANSWERS, **extra}
        return self.client.post(reverse("onboarding:start", args=["slack"]), data)

    def test_anonymous_slack_page_starts_the_questionnaire(self):
        response = self.client.get("/community/slack/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/onboarding/slack/")
        page = self.client.get(response["Location"])
        self.assertContains(page, "Who are you?")
        self.assertContains(page, "What do you do?")
        self.assertContains(page, "Where do you work or study?")
        self.assertContains(page, "not currently working or studying")
        self.assertContains(page, "Request access")
        self.assertIn("no-store", page["Cache-Control"])
        self.assertEqual(page["X-Robots-Tag"], "noindex, nofollow")

    def test_questionnaire_validates_work_or_explicit_not_working(self):
        response = self._start(work="")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "a11y-error-summary")
        self.assertFalse(PendingIntent.objects.exists())
        response = self._start(work="", not_working="on")
        self.assertEqual(response.status_code, 302)

    def test_start_sends_one_link_and_creates_nothing_yet(self):
        response = self._start()
        intent = PendingIntent.objects.get()
        self.assertRedirects(
            response,
            reverse("onboarding:sent", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertEqual(_deliveries(services.VERIFY_PURPOSE).count(), 1)
        delivery = _deliveries(services.VERIFY_PURPOSE).get()
        self.assertEqual(delivery.context_data["action_title"], "join DataTalks.Club Slack")
        self.assertFalse(User.objects.filter(email=_address("visitor")).exists())
        self.assertFalse(Application.objects.exists())
        self.assertNotIn(_address("visitor"), delivery.context_data["confirm_url"])
        sent = self.client.get(response["Location"])
        self.assertContains(sent, "Check your email")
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
        self.assertFalse(User.objects.filter(email=_address("visitor")).exists())
        self.assertFalse(_deliveries(services.FOLLOWUP_PURPOSE).exists())

    def test_confirm_creates_account_request_and_one_followup(self):
        self._start()
        url = reverse("onboarding:confirm", args=[_last_token()])
        # The follow-up is one job row written with the intent; it is
        # recorded when the job runs after commit.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        user = User.objects.get(email=_address("visitor"))
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        self.assertTrue(EmailAddress.objects.get(user=user).verified)
        answers = EntranceAnswers.objects.get(user=user)
        self.assertEqual(answers.who, ANSWERS["who"])
        application = Application.objects.get(user=user)
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.work, "Synthetic Corp")
        intent = PendingIntent.objects.get()
        self.assertIsNotNone(intent.completed_at)
        self.assertIsNotNone(intent.verified_at)
        self.assertEqual(intent.entrance, {})
        followup = _deliveries(services.FOLLOWUP_PURPOSE).get()
        self.assertTrue(followup.context_data["slack_url"].endswith("/community/slack/"))
        self.assertTrue(followup.context_data["slack_request"])
        self.assertNotIn("slack.com", str(followup.context_data))
        self.assertFalse(user.newsletter_subscribed)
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
        services.start_intent(action="slack", email=_address("other"), entrance=ANSWERS)
        self.assertEqual(PendingIntent.objects.count(), 2)
        services.purge_expired()
        self.assertEqual(PendingIntent.objects.count(), 2)
        PendingIntent.objects.filter(email_normalized=_address("visitor")).update(
            expires_at=timezone.now() - services.PURGE_AFTER - timedelta(days=1)
        )
        # A submit no longer purges (intake 3ce11420): the worker's daily job does.
        services.start_intent(action="slack", email=_address("third"), entrance=ANSWERS)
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
                entrance=ANSWERS,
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
        self._start(who="Changed answer")
        intent = PendingIntent.objects.get()
        self.assertEqual(intent.entrance["who"], "Changed answer")
        self.assertEqual(intent.send_count, 2)

    def test_unknown_link_is_a_404(self):
        response = self.client.get(reverse("onboarding:confirm", args=["not-a-token"]))
        self.assertEqual(response.status_code, 404)

    def test_existing_account_is_linked_but_never_signed_in(self):
        member = _member("existing", verified=False)
        self._start(name="existing")
        response = self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        intent = PendingIntent.objects.get()
        self.assertRedirects(
            response,
            reverse("onboarding:done", args=[intent.public_id]),
            fetch_redirect_response=False,
        )
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(intent.user_id, member.pk)
        self.assertTrue(EmailAddress.objects.get(user=member).verified)
        self.assertEqual(Application.objects.get().user_id, member.pk)
        done = self.client.get(response["Location"])
        self.assertContains(done, "Sign in to see your request")
        self.assertContains(done, "Your request to join DataTalks.Club Slack is in.")

    def test_member_invitation_link_is_carried_through_onboarding(self):
        sponsor_user = _member("sponsor")
        sponsor = Membership.objects.create(user=sponsor_user, slack_user_id="USYNTHONB")
        token = signing.dumps(sponsor.pk, salt="slack-member-invite")
        response = self.client.get(f"/community/slack/?invite={token}")
        self.assertEqual(response["Location"], f"/onboarding/slack/?{urlencode({'invite': token})}")
        self.assertContains(self.client.get(response["Location"]), f'value="{token}"')
        self._start(invite=token)
        self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(Application.objects.get().sponsor_id, sponsor.pk)


class MemberJourneyTests(TestCase):
    def test_returning_member_reuses_answers_and_verified_email(self):
        member = _member("returning", answers=True)
        self.client.force_login(member)
        response = self.client.get("/community/slack/")
        self.assertEqual(response["Location"], "/onboarding/slack/")
        page = self.client.get("/onboarding/slack/")
        self.assertContains(page, "Is this still correct?")
        self.assertContains(page, "Returning Corp")
        self.assertNotContains(page, 'name="who"')
        self.assertNotContains(page, 'name="email"')
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post("/onboarding/slack/")
        self.assertRedirects(response, "/community/slack/", fetch_redirect_response=False)
        self.assertFalse(_deliveries(services.VERIFY_PURPOSE).exists())
        application = Application.objects.get(user=member)
        self.assertEqual(application.who, "A returning member")
        self.assertEqual(_deliveries(services.FOLLOWUP_PURPOSE).count(), 1)
        intent = PendingIntent.objects.get()
        self.assertIsNone(intent.verified_at)
        # The request now exists: the Slack page is the request page itself.
        self.assertContains(self.client.get("/community/slack/"), "Status: Awaiting approval")

    def test_explicit_request_resumes_the_one_application(self):
        member = _member("resume", answers=True)
        self.client.force_login(member)
        self.client.post("/onboarding/slack/")
        self.client.post("/onboarding/slack/")
        self.assertEqual(Application.objects.filter(user=member).count(), 1)

    def test_verified_member_without_answers_completes_without_email(self):
        member = _member("fresh")
        self.client.force_login(member)
        page = self.client.get("/onboarding/slack/")
        self.assertContains(page, 'name="who"')
        self.assertNotContains(page, 'name="email"')
        self.client.post("/onboarding/slack/", ANSWERS)
        self.assertTrue(EntranceAnswers.objects.filter(user=member).exists())
        self.assertTrue(Application.objects.filter(user=member).exists())
        self.assertFalse(_deliveries(services.VERIFY_PURPOSE).exists())

    def test_edit_updates_the_one_current_answer_set(self):
        member = _member("edit", answers=True)
        self.client.force_login(member)
        page = self.client.get("/onboarding/slack/?edit=1")
        self.assertContains(page, 'name="who"')
        self.client.post("/onboarding/slack/", {**ANSWERS, "edit": "1"})
        self.assertEqual(EntranceAnswers.objects.get(user=member).who, ANSWERS["who"])
        self.assertEqual(EntranceAnswers.objects.count(), 1)

    def test_changed_email_must_be_verified_again(self):
        member = _member("changing", answers=True)
        member.email = _address("changed")
        member.save(update_fields=["email"])
        self.assertFalse(services.member_can_reuse(member))
        self.client.force_login(member)
        page = self.client.get("/onboarding/slack/")
        self.assertContains(page, "first to confirm your email")
        self.client.post("/onboarding/slack/", ANSWERS)
        self.assertFalse(Application.objects.exists())
        delivery = _deliveries(services.VERIFY_PURPOSE).get()
        self.assertEqual(delivery.recipient_email, _address("changed"))
        self.client.post(reverse("onboarding:confirm", args=[_token(delivery)]))
        self.assertTrue(EmailAddress.objects.get(user=member, email=_address("changed")).verified)
        self.assertTrue(Application.objects.filter(user=member).exists())

    def test_email_changed_after_the_link_was_sent_fails_closed(self):
        member = _member("moving", verified=False)
        self.client.force_login(member)
        self.client.post("/onboarding/slack/", ANSWERS)
        token = _last_token()
        member.email = _address("moved")
        member.save(update_fields=["email"])
        response = self.client.post(reverse("onboarding:confirm", args=[token]))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Application.objects.exists())
        self.assertIsNone(PendingIntent.objects.get().completed_at)


class NewsletterTests(TestCase):
    def test_newsletter_consent_box_is_required_and_explicit(self):
        page = self.client.get("/onboarding/newsletter/")
        self.assertContains(page, 'name="newsletter"')
        self.assertNotContains(page, 'name="newsletter" checked')
        response = self.client.post(
            "/onboarding/newsletter/", {"email": _address("reader"), **ANSWERS}
        )
        self.assertContains(response, "Tick the box to subscribe")
        self.assertFalse(PendingIntent.objects.exists())
        with self.assertRaises(ValidationError):
            services.start_intent(action="newsletter", email=_address("reader"), entrance=ANSWERS)

    def test_confirmed_newsletter_signup_goes_through_the_queued_relay_pipeline(self):
        from accounts.tests.relay_fixtures import RELAY_SETTINGS
        from core.models import PendingNewsletterSignup

        self.client.post(
            "/onboarding/newsletter/",
            {"email": _address("reader"), **ANSWERS, "newsletter": "on"},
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
        self.assertContains(done, 'href="/community/slack/"')
        self.assertFalse(Application.objects.exists())
        self.assertFalse(_deliveries(services.FOLLOWUP_PURPOSE).exists())

    def test_slack_signup_subscribes_only_when_the_box_is_ticked(self):
        for name, ticked in (("unticked", False), ("ticked", True)):
            with self.subTest(ticked=ticked):
                self.client.logout()
                data = {"email": _address(name), **ANSWERS}
                if ticked:
                    data["newsletter"] = "on"
                self.client.post("/onboarding/slack/", data)
                self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
                user = User.objects.get(email=_address(name))
                self.assertEqual(user.newsletter_subscribed, ticked)

    def test_no_newsletter_message_promises_a_slack_invite(self):
        from core.newsletter import MESSAGES

        for message in MESSAGES.values():
            self.assertNotIn("Slack", message)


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
        self.assertEqual(redirect["Location"], "/onboarding/slack/?code=ACME-2027")
        self.client.post(
            "/onboarding/slack/", {"email": _address("partner"), **ANSWERS, "code": "ACME-2027"}
        )
        self.assertEqual(PendingIntent.objects.get().context, {"partner_code": "ACME-2027"})
        with self.assertLogs("onboarding.partners", "ERROR") as logs:
            self.client.post(reverse("onboarding:confirm", args=[_last_token()]))
        self.assertEqual(len(logs.output), 1)
        user = User.objects.get(email=_address("partner"))
        self.assertEqual(seen, [(user.pk, "ACME-2027")])
        self.assertTrue(Application.objects.filter(user=user).exists())

    def test_malformed_partner_code_is_dropped(self):
        self.assertEqual(partners.clean_partner_code("bad code!"), "")
        self.assertEqual(partners.clean_partner_code(None), "")
        self.client.post(
            "/onboarding/slack/", {"email": _address("odd"), **ANSWERS, "code": "bad code!"}
        )
        self.assertEqual(PendingIntent.objects.get().context, {})


class HandlerContractTests(TestCase):
    def test_complete_returns_url_and_message_for_the_request_page(self):
        member = _member("contract", answers=True)
        handler = get_handler("slack")
        assert handler is not None
        intent = PendingIntent(action="slack", context={})
        result = handler.complete(member, intent)
        self.assertIsInstance(result, CompletionResult)
        self.assertEqual(result.url, "/community/slack/")

    def test_banned_account_gets_the_request_page_explanation_not_a_loop(self):
        member = _member("banned", answers=True)
        Membership.objects.create(user=member, slack_user_id="USYNTHBAN", banned_at=timezone.now())
        self.client.force_login(member)
        self.client.post("/onboarding/slack/")
        self.assertFalse(Application.objects.exists())
        self.assertIn("could not open", PendingIntent.objects.get().result_message)
        response = self.client.get("/community/slack/")
        self.assertNotEqual(response.get("Location"), "/onboarding/slack/")
