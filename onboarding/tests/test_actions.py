"""Events, courses, worksheets and the newsletter on the onboarding engine (#670, W2b).

An event seat is taken with one click by a signed-in visitor, or by a
visitor through the seat's own verification email: no questionnaire (t4430u).
Every other flow: a new visitor goes through the questionnaire, the emailed
link and the completion, and gets one registration and one email; a returning
member keeps the one-click path; the flow's own rules still hold; a repeated
confirmation changes nothing; the flow's older emailed links still work; a
partner code is carried; the newsletter is only ever an explicit tick.
Synthetic people only, at ``dev+...@dtcdev.click`` or ``example.invalid``.
"""

from __future__ import annotations

import json
import re
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount
from community_base.events.models import Event, EventRegistration
from community_base.mail.models import EmailDelivery
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.tests.relay_fixtures import NEWSLETTER_KEY, RELAY_SETTINGS
from accounts.tests.test_downloads_catalog import DE, DownloadsBase
from accounts_ext.models import IdentityState
from core.models import PendingNewsletterSignup
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.email_verification import EmailVerification
from courses.models.learner_profile import LearnerProfile
from courses.models.pending_registration import PendingCourseRegistration
from courses.services import email_verification, registration_flow
from event_registrants.models import EventOperatorConfig, RegistrationRule
from event_registrants.tests.test_registrant_mail import RegistrantMailTestCase
from onboarding import entry, services
from onboarding.models import PendingIntent

#: Every questionnaire is the profile step (intake 2955fb98): a short bio and
#: optional links, for the Slack request and every other signup alike.
PROFILE = {
    "about_me": "I study synthetic data",
    "linkedin_url": "https://www.linkedin.com/in/synthetic-learner/",
}
CONFIRM_LINK = re.compile(r"/onboarding/confirm/([^/]+)/")
EVENT_CONFIRMED = "event-registration-confirmed"
COURSE_REGISTERED = "course-registered"


def _address(name: str) -> str:
    return f"dev+w2b-{name}@dtcdev.click"


def _purposes(email: str) -> list[str]:
    return sorted(
        EmailDelivery.objects.filter(recipient_email=email).values_list("purpose", flat=True)
    )


def _confirm_path(email: str) -> str:
    delivery = EmailDelivery.objects.filter(
        purpose=services.VERIFY_PURPOSE, recipient_email=email
    ).latest("pk")
    match = CONFIRM_LINK.search(delivery.context_data["confirm_url"])
    assert match is not None
    return reverse("onboarding:confirm", args=[match.group(1)])


def _ready_member(email: str, *, bio: bool = True, confirmed: bool = True) -> User:
    """A signed-in-able member: verified account address, optionally a saved bio.

    ``bio`` completes the profile step (intake 2955fb98), which keeps the
    member on the one-click path.
    """

    user = User.objects.create_user(username=email, email=email, password="x-unused-123")
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    if bio:
        LearnerProfile.objects.create(user=user, about_me="Returning work")
    if confirmed:
        EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())
    return user


def _slack_join(client: Client, email: str, **extra: str) -> Any:
    """Start a Slack request the only way there is now (#670).

    Signed in on an account whose address is not verified yet, posting the
    vouch method's one form: the confirmation link completes it.  The vouch
    page opens a request only for a community profile with a bio, so the
    helper completes the profile first, as the flow's "One more step" would
    have the member do.
    """

    user = User.objects.filter(email=email).first()
    if user is None:
        user = User.objects.create_user(username=email, email=email)
        EmailAddress.objects.create(user=user, email=email, verified=False, primary=True)
    LearnerProfile.objects.get_or_create(user=user, defaults={"about_me": "A synthetic bio"})
    client.force_login(user)
    return client.post(
        "/community/slack/join/vouch/",
        {
            "public_profile_consent": "on",
            "rules_guidelines": "on",
            "rules_asking": "on",
            "rules_promotion": "on",
            **extra,
        },
    )


def _ready_member_for(user: User) -> User:
    from onboarding.tests.helpers import answered_member

    return answered_member(user)


class EventOnEngineTests(RegistrantMailTestCase):
    def _register(self, client: Client, email: str, **extra) -> Any:
        return client.post(
            f"{self.path}/register",
            {
                "email": email,
                "display_name": "Synthetic Guest",
                "newsletter_consent": "on",
                **extra,
            },
        )

    def test_new_visitor_registers_at_once_and_confirms_through_the_seat_link(self):
        """A visitor's email form holds a pending seat at once (t4430u).

        No questionnaire and no profile write: the seat's own verification
        email confirms it, and the confirmation carries the ICS invite.
        """

        from icalendar import Calendar as ICalCalendar

        email = _address("event-new")
        response = self._register(self.client, email)
        self.assertEqual(response["Location"], self.path)
        seat = EventRegistration.objects.get()
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertIsNone(seat.user_id)
        self.assertEqual(seat.display_name, "Synthetic Guest")
        self.assertTrue(seat.newsletter_consent)
        # No questionnaire, no account, no profile: the form never asked.
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(User.objects.filter(email=email).exists())
        self.assertEqual(_purposes(email), ["event-registration-verify"])

        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        verify_path = verify.context_data["verify_url"]
        with self.captureOnCommitCallbacks(execute=True):
            done = Client().get(verify_path[verify_path.index("/events/") :])
        self.assertEqual(done["Location"], self.path)
        seat.refresh_from_db()
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)

        self.assertEqual(_purposes(email), sorted(["event-registration-verify", EVENT_CONFIRMED]))
        confirmed = EmailDelivery.objects.get(purpose=EVENT_CONFIRMED)
        # The one follow-up: the Zoom link, the Slack button and the ICS invite.
        self.assertIn("join_url", confirmed.context_data)
        self.assertTrue(confirmed.context_data["slack_url"].endswith("/community/slack/join/"))
        calendar = confirmed.transport_options.get("calendar_alternative")
        self.assertIsNotNone(calendar)
        assert calendar is not None
        self.assertEqual(calendar["method"], "REQUEST")
        self.assertEqual(calendar["name"], "event.ics")
        invite = ICalCalendar.from_ical(calendar["content"])
        self.assertEqual(str(invite.get("method")), "REQUEST")
        vevent = invite.walk("VEVENT")[0]
        self.assertEqual(str(vevent.get("uid")), f"event-{self.event.public_id}@datatalks.club")
        self.assertIn(email, str(vevent.get("attendee")))
        # The profile step never ran: nothing was written to the profile.
        self.assertFalse(LearnerProfile.objects.filter(user__email=email).exists())

    def test_verified_member_can_rsvp_without_an_event_verification_record(self):
        email = _address("event-member")
        self.client.force_login(_ready_member(email, confirmed=False))
        response = self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        self.assertEqual(response["Location"], f"{self.path}?registered=ok")
        self.assertEqual(EventRegistration.objects.get().status, EventRegistration.Status.CONFIRMED)
        self.assertFalse(PendingIntent.objects.exists())
        self.assertEqual(_purposes(email), [EVENT_CONFIRMED])

    def test_visitor_typing_a_verified_account_is_asked_to_sign_in_for_the_seat(self):
        member = _ready_member(_address("event-sign-in"), confirmed=False)

        response = self._register(self.client, member.email)

        self.assertIn("registered=sign_in_required", response["Location"])
        self.assertFalse(EventRegistration.objects.exists())
        self.assertEqual(_purposes(member.email), [])

    def test_member_without_a_bio_keeps_the_one_click_seat(self):
        """A missing bio no longer blocks registration (t4430u).

        The seat is taken at once; finishing the profile is an onboarding
        task on the event page, not a gate in front of it.
        """

        email = _address("event-unanswered")
        member = _ready_member(email, bio=False)
        self.client.force_login(member)
        response = self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        self.assertEqual(response["Location"], f"{self.path}?registered=ok")
        self.assertEqual(EventRegistration.objects.get().status, EventRegistration.Status.CONFIRMED)
        self.assertFalse(PendingIntent.objects.exists())
        self.assertEqual(_purposes(email), [EVENT_CONFIRMED])
        self.assertFalse(LearnerProfile.objects.filter(user=member).exists())

    def test_unverified_member_confirms_through_the_seat_link(self):
        """A member whose address is not verified yet holds a pending seat.

        No questionnaire: the seat's own verification email confirms the
        address, and the bio stays exactly as saved.
        """

        email = _address("event-prefilled")
        member = _ready_member(email, bio=False, confirmed=False)
        EmailAddress.objects.filter(user=member).update(verified=False)
        LearnerProfile.objects.create(
            user=member,
            about_me="A saved bio",
            linkedin_url="https://www.linkedin.com/in/saved/",
        )
        self.client.force_login(member)
        self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        seat = EventRegistration.objects.get()
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertEqual(_purposes(email), ["event-registration-verify"])
        self.assertFalse(PendingIntent.objects.exists())
        self.assertEqual(self.client.get("/onboarding/event/").status_code, 404)

    def test_a_member_with_a_saved_bio_keeps_the_one_click_seat(self):
        email = _address("event-bio")
        member = _ready_member(email, bio=False)
        LearnerProfile.objects.create(user=member, about_me="A saved bio")
        self.client.force_login(member)
        response = self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        self.assertEqual(response["Location"], f"{self.path}?registered=ok")
        self.assertEqual(EventRegistration.objects.get().status, EventRegistration.Status.CONFIRMED)
        self.assertFalse(PendingIntent.objects.exists())

    def test_referral_gated_event_stays_closed_to_the_email_form(self):
        family = Course.objects.create(slug="gate-zoomcamp", title="Gate Zoomcamp")
        cohort = Cohort.objects.create(
            course=family, slug="gate-2027", title="Gate 2027", year=2027
        )
        campaign = RegistrationCampaign.objects.create(
            slug="gate-zoomcamp", title="Gate Zoomcamp", current_course=cohort
        )
        EventOperatorConfig.objects.update_or_create(
            event=self.event,
            defaults={
                "registration_rule": RegistrationRule.COURSE_REFERRALS,
                "referral_campaign": campaign,
                "referral_cohort": cohort,
                "referral_threshold": 3,
            },
        )
        response = self._register(self.client, _address("event-gated"))
        self.assertIn("registered=sign_in_required", response["Location"])
        self.assertFalse(PendingIntent.objects.exists())
        # A member who does not meet the rule takes no seat even through a
        # completion that was started earlier.
        user = _ready_member(_address("event-gated-member"))
        intent = PendingIntent.objects.create(
            action="event",
            context={"event": str(self.event.pk)},
            email=user.email,
            email_normalized=user.email,
            user=user,
            token_hash="x" * 64,
            expires_at=timezone.now() + timedelta(days=1),
        )
        services.complete_intent(intent, proven=False)
        intent.refresh_from_db()
        self.assertIn("registered=not_eligible", intent.result_url)
        self.assertFalse(EventRegistration.objects.exists())
        self.client.force_login(user)
        landing = self.client.get(intent.result_url)
        self.assertContains(landing, "You can't register yet.")
        self.assertContains(landing, "Your email address is confirmed.")
        form_refusal = self.client.get(f"{self.path}?registered=not_eligible")
        self.assertNotContains(form_refusal, "Your email address is confirmed.")

    def test_closed_event_refuses_the_form_and_a_late_link(self):
        email = _address("event-late")
        self._register(self.client, email)
        seat = EventRegistration.objects.get()
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        # The event ends before the visitor opens the emailed link.
        Event.objects.filter(pk=self.event.pk).update(
            start_datetime=timezone.now() - timedelta(days=2),
            end_datetime=timezone.now() - timedelta(days=2) + timedelta(hours=1),
        )
        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        verify_path = verify.context_data["verify_url"]
        done = Client().get(verify_path[verify_path.index("/events/") :])
        self.assertIn("registered=closed", done["Location"])
        seat.refresh_from_db()
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertNotIn(EVENT_CONFIRMED, _purposes(email))
        self.assertIn(
            "registered=closed", self._register(self.client, _address("event-later"))["Location"]
        )
        # A completion started earlier still takes no seat once closed.
        user = _ready_member(_address("event-late-member"))
        intent = PendingIntent.objects.create(
            action="event",
            context={"event": str(self.event.pk)},
            email=user.email,
            email_normalized=user.email,
            user=user,
            token_hash="x" * 64,
            expires_at=timezone.now() + timedelta(days=1),
        )
        services.complete_intent(intent, proven=False)
        intent.refresh_from_db()
        self.assertIn("registered=closed", intent.result_url)
        self.assertEqual(
            EventRegistration.objects.filter(status=EventRegistration.Status.CONFIRMED).count(),
            0,
        )
        form_refusal = self.client.get(f"{self.path}?registered=closed")
        self.assertContains(form_refusal, "Registration for this event is closed.")

    def test_an_old_event_confirmation_link_still_confirms_the_seat(self):
        email = "old-link@example.invalid"
        with self.captureOnCommitCallbacks(execute=True):
            seat = self.guest_link(email)
        verify_url = EmailDelivery.objects.get(
            purpose="event-registration-verify", recipient_email=email
        ).context_data["verify_url"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_url[verify_url.index("/events/") :])
        seat.refresh_from_db()
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(_purposes(email).count(EVENT_CONFIRMED), 1)

    def test_a_bare_event_questionnaire_without_its_form_is_a_404(self):
        self.assertEqual(self.client.get("/onboarding/event/").status_code, 404)


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class CourseOnEngineTests(TestCase):
    def setUp(self):
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.family = Course.objects.create(slug="w2b-zoomcamp", title="W2B Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="w2b-zoomcamp-2027",
            title="W2B Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="w2b-zoomcamp",
            title="W2B Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        self.page = reverse("course_family", args=[self.family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])

    def _payload(self, email: str, **extra) -> dict:
        return {
            "page": self.page,
            "email": email,
            "name": "New Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": "on",
            **extra,
        }

    def _through_onboarding(self, client: Client, email: str) -> Any:
        response = client.post(self.action, self._payload(email))
        self.assertEqual(response["Location"], "/onboarding/course/")
        client.post("/onboarding/course/", {"email": email, **PROFILE})
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(_confirm_path(email))

    def test_action_preflight_reuses_expressions_but_reads_live_proof(self):
        member = _ready_member(_address("proof-template"), bio=False)
        other = _ready_member(_address("other-template"), bio=False, confirmed=False)

        def preflight(user, *, offer=True):
            return services.action_post_user_queryset(
                User.objects.filter(pk=user.pk), campaign="proof-template", newsletter_offer=offer
            ).get()

        with patch.object(
            services, "_member_annotations", wraps=services._member_annotations
        ) as build:
            self.assertTrue(preflight(member)._ob_confirmed)
            self.assertFalse(preflight(other)._ob_confirmed)
            EmailVerification.objects.filter(email_normalized=member.email).delete()
            EmailAddress.objects.filter(user=member).update(verified=False)
            fresh = preflight(member)
            self.assertFalse(fresh._ob_confirmed)
            self.assertFalse(fresh._ob_verified)
            self.assertEqual(build.call_count, 1)
            self.assertFalse(hasattr(preflight(member, offer=False), "_ob_newsletter_history"))
            self.assertEqual(build.call_count, 2)

    def test_signed_in_action_reuses_verified_account_without_a_first_touch_record(self):
        email = _address("course-action-member")
        member = _ready_member(email, bio=False, confirmed=False)
        member.set_unusable_password()
        member.save(update_fields=["password"])
        SocialAccount.objects.create(user=member, provider="google", uid="course-action-member")
        self.client.force_login(member)
        start = self.client.post(self.action, self._payload(email))
        self.assertEqual(start["Location"], "/onboarding/course/")

        with CaptureQueriesContext(connection) as captured:
            response = self.client.post(start["Location"], PROFILE)
        user_reads = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].startswith("SELECT") and 'FROM "accounts_user"' in query["sql"]
        ]
        self.assertEqual(len(user_reads), 1)
        self.assertIn('"account_emailaddress"', user_reads[0])
        self.assertIn('"courses_emailverification"', user_reads[0])

        intent = PendingIntent.objects.get(user=member)
        self.assertIsNotNone(intent.completed_at)
        self.assertTrue(CourseRegistration.objects.get(user=member).email_confirmed)
        self.assertNotIn("/onboarding/sent/", response["Location"])
        self.assertNotIn("course", self.client.session.get(entry.SESSION_CARRY, {}))
        self.assertFalse(EmailDelivery.objects.filter(purpose=services.VERIFY_PURPOSE).exists())

    def test_a_waiting_course_intent_finishes_after_the_account_address_is_verified(self):
        email = _address("course-already-proved")
        member = _ready_member(email, bio=False, confirmed=False)
        EmailAddress.objects.filter(user=member).update(verified=False)
        self.client.force_login(member)
        start = self.client.post(self.action, self._payload(email))
        sent = self.client.post(start["Location"], PROFILE)
        self.assertIn("/onboarding/sent/", sent["Location"])
        self.assertEqual(_purposes(email), [services.VERIFY_PURPOSE])
        self.assertFalse(CourseRegistration.objects.exists())

        EmailAddress.objects.filter(user=member).update(verified=True)
        response = self.client.get(sent["Location"])

        self.assertEqual(response.status_code, 302)
        self.assertNotIn("/onboarding/sent/", response["Location"])
        self.assertTrue(PendingIntent.objects.get(user=member).completed_at)
        self.assertTrue(CourseRegistration.objects.get(user=member).email_confirmed)
        self.assertEqual(_purposes(email).count(services.VERIFY_PURPOSE), 1)

    def test_action_does_not_use_preloaded_proof_for_a_quarantined_session(self):
        member = _ready_member(_address("course-action-quarantined"), bio=False)
        self.client.force_login(member)
        start = self.client.post(self.action, self._payload(member.email))
        self.assertEqual(start["Location"], "/onboarding/course/")
        IdentityState.objects.filter(user=member).update(
            identity_state=IdentityState.States.QUARANTINED
        )

        self.assertEqual(self.client.post(start["Location"], PROFILE).status_code, 404)
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(CourseRegistration.objects.exists())

    def test_new_visitor_registers_once_after_the_link_with_one_email(self):
        email = _address("course-new")
        response = self.client.post(self.action, self._payload(email))
        page = self.client.get(response["Location"])
        self.assertContains(page, "Register for W2B Zoomcamp")
        self.client.post("/onboarding/course/", {"email": email, **PROFILE})
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertEqual(_purposes(email), [services.VERIFY_PURPOSE])

        path = _confirm_path(email)
        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(path)
            self.client.post(path)
        self.assertEqual(done["Location"], f"{self.page}#register")
        registration = CourseRegistration.objects.get()
        account = User.objects.get(email=email)
        self.assertEqual(registration.user, account)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)
        self.assertEqual(registration.country, "Germany")
        self.assertTrue(registration.accepted_newsletter)
        self.assertTrue(account.newsletter_subscribed)
        self.assertEqual(_purposes(email), sorted([services.VERIFY_PURPOSE, COURSE_REGISTERED]))
        registered = EmailDelivery.objects.get(purpose=COURSE_REGISTERED)
        self.assertTrue(registered.context_data["slack_url"].endswith("/community/slack/join/"))
        section = self.client.get(self.page).content.decode()
        self.assertIn("Thanks for confirming your email, you&#x27;re registered for", section)

    def test_the_questionnaire_asks_the_profile_step_and_never_the_company(self):
        # The course form already asked the company. The questionnaire asks for
        # a bio and optional links only (intake 2955fb98), and the old questions
        # posted to it anyway are not kept.
        from slack_access.request_details import PROFILE_FIELDS

        email = _address("course-company")
        response = self.client.post(
            self.action, self._payload(email, company_name="Synthetic Labs")
        )
        page = self.client.get(response["Location"]).content.decode()
        self.assertRegex(page, r'<textarea[^>]*name="about_me"')
        for gone in ('name="who"', 'name="what"', 'name="work"', 'name="not_working"'):
            self.assertNotIn(gone, page)
        self.assertNotIn("Synthetic Labs", page)
        self.client.post(
            "/onboarding/course/",
            {
                **PROFILE,
                "email": email,
                "who": "Posted anyway",
                "what": "Posted anyway",
                "work": "Synthetic University",
                "not_working": "on",
            },
        )
        self.assertEqual(
            PendingIntent.objects.get().entrance,
            {name: PROFILE.get(name, "") for name in PROFILE_FIELDS},
        )

    def test_an_application_campaign_stays_pending_review(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])
        email = _address("course-apply")
        self.client.post(
            self.action,
            self._payload(
                email,
                experience="Some Python",
                motivation="Synthetic motivation",
                prereq_python="on",
                accepted_nebius_sharing="on",
            ),
        )
        page = self.client.get("/onboarding/course/")
        self.assertContains(page, "Apply for W2B Zoomcamp")
        self.client.post("/onboarding/course/", {"email": email, **PROFILE})
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(_confirm_path(email))
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(registration.motivation, "Synthetic motivation")

    def test_a_personal_invite_link_credits_its_inviter(self):
        inviter_user = _ready_member(_address("course-inviter"))
        inviter = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=inviter_user,
            email=inviter_user.email,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )
        from courses.services.invite_links import invite_code_for

        code = invite_code_for(inviter_user)
        self.client.get(f"{self.action}?ref={code}")
        email = _address("course-invitee")
        self._through_onboarding(self.client, email)
        invitee = CourseRegistration.objects.get(email_normalized=email)
        self.assertEqual(invitee.referred_by_id, inviter.pk)

    def test_returning_member_registers_in_one_click(self):
        email = _address("course-member")
        member = _ready_member(email)
        LearnerProfile.objects.update_or_create(
            user=member,
            defaults={
                "certificate_name": "Member Person",
                "country": "Canada",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                "profile_confirmed_at": timezone.now(),
            },
        )
        self.client.force_login(member)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.action, {"page": self.page, "accepted_newsletter": "on"}
            )
        self.assertEqual(response["Location"], f"{self.page}#register")
        self.assertEqual(CourseRegistration.objects.get().user, member)
        self.assertFalse(PendingIntent.objects.exists())

    def test_an_old_new_visitor_link_still_completes(self):
        email = "old-course-link@example.invalid"
        pending = PendingCourseRegistration.objects.create(
            campaign=self.campaign,
            email=email,
            email_normalized=email,
            payload={"name": "Old Link", "country": "Germany", "role": "data_engineer"},
            token_hash=registration_flow._token_hash("old-token"),
            expires_at=timezone.now() + timedelta(days=3),
        )
        path = reverse("registration_pending_confirm", args=["old-token"])
        self.assertEqual(self.client.get(path).status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(path)
        pending.refresh_from_db()
        self.assertIsNotNone(pending.completed_at)
        self.assertEqual(CourseRegistration.objects.get().email_normalized, email)


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class NewsletterOnEngineTests(TestCase):
    def _post_json(self, client: Client, email: str):
        return client.post(
            reverse("newsletter"),
            data=json.dumps({"email": email, "company": "", "page": "https://datatalks.club/"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_visitor_goes_through_the_questionnaire_and_the_queued_relay_signup(self):
        email = _address("newsletter-new")
        answer = self._post_json(self.client, email).json()
        self.assertEqual(answer["status"], "questionnaire")
        self.assertEqual(answer["redirect"], "/onboarding/newsletter/")
        self.assertFalse(PendingNewsletterSignup.objects.exists())
        page = self.client.get(answer["redirect"])
        self.assertContains(page, f'value="{email}"')
        self.assertContains(page, 'name="newsletter"')
        # Consent is explicit: no tick, no intent.
        refused = self.client.post("/onboarding/newsletter/", {"email": email, **PROFILE})
        self.assertEqual(refused.status_code, 200)
        self.assertFalse(PendingIntent.objects.exists())
        self.client.post("/onboarding/newsletter/", {"email": email, "newsletter": "on", **PROFILE})
        self.assertFalse(PendingNewsletterSignup.objects.exists())
        path = _confirm_path(email)
        Client().post(path)
        Client().post(path)
        signup = PendingNewsletterSignup.objects.get()
        self.assertEqual(signup.normalized_email, email)
        self.assertEqual(signup.page, "https://datatalks.club/")
        # Relay's welcome is the one follow-up; no account-consent push either.
        self.assertEqual(_purposes(email), [services.VERIFY_PURPOSE])
        from community_base.jobs.models import JobIntent

        from accounts.services.newsletter_relay import CONSENT_HANDLER

        self.assertFalse(JobIntent.objects.filter(handler=CONSENT_HANDLER).exists())
        # The account records the decision, so later forms do not ask again.
        account = User.objects.get(email=email)
        self.assertTrue(account.newsletter_subscribed)
        from accounts.services.newsletter_consent import registration_asks_newsletter

        self.assertFalse(registration_asks_newsletter(account))

    def test_returning_member_is_queued_at_once(self):
        email = _address("newsletter-member")
        self.client.force_login(_ready_member(email))
        answer = self._post_json(self.client, email).json()
        self.assertEqual(answer["status"], "subscribed")
        self.assertTrue(PendingNewsletterSignup.objects.filter(normalized_email=email).exists())

    def test_verified_members_without_a_profile_subscribe_once_the_questionnaire_is_done(self):
        member = _ready_member(_address("newsletter-verified"), bio=False, confirmed=False)
        self.client.force_login(member)
        self.assertEqual(
            self._post_json(self.client, member.email).json()["status"], "questionnaire"
        )

        response = self.client.post("/onboarding/newsletter/", {**PROFILE, "newsletter": "on"})

        self.assertEqual(response.status_code, 302)
        self.assertNotIn("/onboarding/sent/", response["Location"])
        self.assertTrue(PendingIntent.objects.get(user=member).completed_at)
        self.assertTrue(
            PendingNewsletterSignup.objects.filter(normalized_email=member.email).exists()
        )
        self.assertEqual(_purposes(member.email), [])

    def test_visitor_typing_a_verified_account_cannot_subscribe_it(self):
        member = _ready_member(_address("newsletter-sign-in"), confirmed=False)
        self._post_json(self.client, member.email)

        response = self.client.post(
            "/onboarding/newsletter/", {"email": member.email, "newsletter": "on", **PROFILE}
        )

        self.assertContains(response, "Sign in to your account to continue.")
        self.assertFalse(PendingIntent.objects.exists())
        self.assertFalse(PendingNewsletterSignup.objects.exists())
        member.refresh_from_db()
        self.assertFalse(member.newsletter_subscribed)
        self.assertEqual(_purposes(member.email), [])

    def test_action_proof_matches_the_literal_account_address(self):
        email = "test_member@example.invalid"
        member = User.objects.create_user(username=email, email=email)
        EmailAddress.objects.create(user=member, email=email, primary=True, verified=False)
        EmailAddress.objects.create(user=member, email="testXmember@example.invalid", verified=True)
        EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())
        self.client.force_login(member)

        response = self.client.post("/onboarding/newsletter/", {**PROFILE, "newsletter": "on"})

        intent = PendingIntent.objects.get(user=member)
        self.assertIsNone(intent.completed_at)
        self.assertEqual(response["Location"], reverse("onboarding:sent", args=[intent.public_id]))
        self.assertFalse(PendingNewsletterSignup.objects.exists())


class FollowUpCopyTests(TestCase):
    """PM follow-ups carried from W2a."""

    def _slack_start(self, email: str) -> None:
        _slack_join(self.client, email)

    def test_slack_follow_up_has_the_button_as_its_only_call_to_action(self):
        email = _address("slack-followup")
        self._slack_start(email)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(_confirm_path(email))
        followup = EmailDelivery.objects.get(purpose=services.FOLLOWUP_PURPOSE)
        self.assertEqual(followup.context_data["result_url"], "")
        self.assertTrue(followup.context_data["slack_request"])

    def test_saved_profile_line_only_for_a_visitor_typing_an_existing_account(self):
        # Anyone can type someone else's address, so only that click keeps
        # what the account saved (intake 2955fb98). Start the intents directly:
        # the Slack request keeps its profile details in ``answers``.
        visitor = _address("confirm-new")
        services.start_intent(action="newsletter", email=visitor, entrance=PROFILE, newsletter=True)
        page = self.client.get(_confirm_path(visitor))
        self.assertContains(page, "The profile details you added:")
        self.assertNotContains(page, "we keep those")
        existing = _address("confirm-existing")
        account = _ready_member(existing, bio=False)
        EmailAddress.objects.filter(user=account).update(verified=False)
        services.start_intent(
            action="newsletter", email=existing, entrance=PROFILE, newsletter=True
        )
        self.assertContains(self.client.get(_confirm_path(existing)), "we keep those")
        # A signed-in member's own submit is theirs to change: no such line.
        # (No verified address row, so the start needs the link.)
        member = User.objects.create_user(
            username=_address("confirm-member"), email=_address("confirm-member")
        )
        services.start_intent(
            action="newsletter",
            email=member.email,
            user=member,
            entrance=PROFILE,
            newsletter=True,
        )
        self.assertNotContains(self.client.get(_confirm_path(member.email)), "we keep those")


class AddressConfirmationTests(TestCase):
    def test_the_onboarding_click_confirms_the_address_for_every_first_touch(self):
        email = _address("first-touch")
        _slack_join(self.client, email)
        self.assertFalse(email_verification.is_confirmed(email))
        self.client.post(_confirm_path(email))
        self.assertTrue(email_verification.is_confirmed(email))


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class DownloadOnEngineTests(DownloadsBase):
    def test_new_visitor_gets_the_file_and_the_cohort_after_the_link_with_one_email(self):
        email = _address("download-new")
        session = self.client.session
        session["onboarding_carry"] = {
            "download": {
                "context": {"download": DE},
                "answers": {
                    "name": "Reader Person",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "enroll": True,
                },
                "email": email,
                "newsletter": True,
            }
        }
        session.save()
        page = self.client.get("/onboarding/download/")
        self.assertContains(page, "Get Data Engineering Roadmap Tracker")
        self.assertNotContains(page, 'name="newsletter"')
        self.client.post("/onboarding/download/", {"email": email, **PROFILE})
        self.assertEqual(_purposes(email), [services.VERIFY_PURPOSE])
        self.assertFalse(CourseRegistration.objects.exists())

        path = _confirm_path(email)
        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(path)
            self.client.post(path)
        result = self.client.get(done["Location"])
        self.assertContains(result, "Your worksheet is ready")
        self.assertContains(result, "next cohort of Data Engineering Zoomcamp")
        link = result.content.decode().split(f'href="/resources/{DE}/file?')[1].split('"')[0]
        pdf = Client().get(f"/resources/{DE}/file?{link}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.email_confirmed)
        # The download's interest signup is its one consent record and push;
        # the engine records no account consent of its own for it.
        self.assertFalse(User.objects.get(email=email).newsletter_subscribed)
        # One email after the link: the worksheet, with the Slack button.
        self.assertEqual(
            _purposes(email), sorted([services.VERIFY_PURPOSE, services.FOLLOWUP_PURPOSE])
        )
        followup = EmailDelivery.objects.get(purpose=services.FOLLOWUP_PURPOSE)
        self.assertIn(f"/resources/{DE}/file?token=", followup.context_data["result_url"])
        self.assertEqual(followup.context_data["result_label"], "Download the worksheet")


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class DownloadConsentAndTagTests(DownloadsBase):
    """Item 1 of the W2b review: the same consent and interest tag on every path."""

    def test_onboarding_download_records_the_interest_signup_and_pushes_its_tags(self):
        from unittest.mock import patch as mock_patch

        from community_base.jobs.models import JobIntent

        from accounts.models import CourseInterestSignup
        from accounts.services import course_interest

        email = _address("download-tags")
        session = self.client.session
        session["onboarding_carry"] = {
            "download": {
                "context": {"download": DE},
                "answers": {
                    "name": "Reader Person",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "enroll": False,
                },
                "email": email,
                "newsletter": True,
            }
        }
        session.save()
        self.client.post("/onboarding/download/", {"email": email, **PROFILE})
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(_confirm_path(email))
        signup = CourseInterestSignup.objects.get(normalized_email=email)
        self.assertEqual((signup.course_slug, signup.download_slug), ("de-zoomcamp", DE))
        self.assertIsNotNone(signup.confirmed_at)
        self.assertEqual(signup.consent_version, course_interest.CONSENT_VERSION)
        self.assertEqual(signup.contact_details["name"], "Reader Person")
        self.assertTrue(JobIntent.objects.filter(handler=course_interest.CONTACTS_HANDLER).exists())
        with (
            mock_patch(
                "accounts.services.newsletter_relay.relay_batch_opt_out_reasons",
                return_value=[None],
            ),
            mock_patch("accounts.services.newsletter_relay.push_consent") as push,
        ):
            self.assertEqual(course_interest.sync_confirmed_interest(signup.pk), "synced")
        push.assert_called_once_with(email, course_interest.interest_tags("de-zoomcamp"))
        self.assertEqual(
            course_interest.interest_tags("de-zoomcamp"),
            ["consent-site", "consent-course-download", "course-interest-de-zoomcamp"],
        )
        # A replayed job pushes nothing again.
        with mock_patch("accounts.services.newsletter_relay.push_consent") as again:
            self.assertEqual(course_interest.sync_confirmed_interest(signup.pk), "synced")
        again.assert_not_called()

    def test_a_relay_opt_out_still_wins_over_the_onboarding_signup(self):
        from unittest.mock import patch as mock_patch

        from accounts.models import CourseInterestSignup
        from accounts.services import course_interest, downloads_catalog

        item = downloads_catalog.resource(DE)
        assert item is not None
        course_interest.record_confirmed_interest(
            downloads_catalog._interest_download(item), email=_address("opted-out")
        )
        signup = CourseInterestSignup.objects.get()
        with (
            mock_patch(
                "accounts.services.newsletter_relay.relay_batch_opt_out_reasons",
                return_value=["global_unsubscribe"],
            ),
            mock_patch("accounts.services.newsletter_relay.push_consent") as push,
        ):
            self.assertEqual(course_interest.sync_confirmed_interest(signup.pk), "opted_out")
        push.assert_not_called()


@override_settings(
    COMMUNITY_BASE=RELAY_SETTINGS,
    RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY,
    DOWNLOADS_CATALOG_ENABLED=False,
    DOWNLOADS_GATE_LEGACY_PDF=False,
)
class CourseInterestFormOnEngineTests(DownloadsBase):
    """Item 2 of the W2b review: the course page's worksheet signup uses onboarding."""

    def test_the_course_page_signup_goes_through_onboarding_with_one_email(self):
        from accounts.models import CourseInterestSignup

        email = _address("interest-form")
        response = self.client.post(
            f"/resources/{DE}/subscribe", {"email": email, "consent": "yes"}
        )
        self.assertEqual(response["Location"], "/onboarding/download/")
        self.assertFalse(CourseInterestSignup.objects.exists())
        page = self.client.get("/onboarding/download/")
        self.assertContains(page, "Get Data Engineering Roadmap Tracker")
        self.assertNotContains(page, 'name="newsletter"')
        self.client.post("/onboarding/download/", {"email": email, **PROFILE})
        self.assertEqual(_purposes(email), [services.VERIFY_PURPOSE])
        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(_confirm_path(email))
        signup = CourseInterestSignup.objects.get(normalized_email=email)
        self.assertEqual(signup.course_slug, "de-zoomcamp")
        self.assertIsNotNone(signup.confirmed_at)
        result = self.client.get(done["Location"])
        self.assertContains(result, "Your worksheet is ready")
        self.assertContains(result, f"/resources/{DE}.pdf")
        # One email after the link (the worksheet, with the Slack button); no
        # second confirmation from the old double opt-in.
        self.assertEqual(
            _purposes(email), sorted([services.VERIFY_PURPOSE, services.FOLLOWUP_PURPOSE])
        )

    def test_the_consent_box_and_a_valid_address_are_still_required(self):
        missing = self.client.post(f"/resources/{DE}/subscribe", {"email": _address("x")})
        self.assertEqual(missing.status_code, 400)
        invalid = self.client.post(
            f"/resources/{DE}/subscribe", {"email": "not-an-address", "consent": "yes"}
        )
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(PendingIntent.objects.exists())

    def test_a_link_the_old_form_sent_still_confirms(self):
        from unittest.mock import patch as mock_patch

        from accounts.services import course_interest
        from accounts.tests.test_course_interest import TRANSPORT, relay

        download = course_interest.resolve_download(DE)
        assert download is not None
        token = course_interest.submit(download, email="reader@example.invalid", consent=True)
        assert token
        with mock_patch(TRANSPORT, side_effect=relay()):
            confirmed = self.client.post("/downloads/subscribe/confirm", {"token": token})
        self.assertEqual(confirmed.status_code, 200)


OPTED_OUT = "global_unsubscribe"


def _run_contact_jobs(*, opted_out: bool) -> list[tuple[str, list[str]]]:
    """Run every queued job (as the worker would); return each Relay consent push."""

    from community_base.jobs.models import JobIntent
    from community_base.jobs.operations import run_due

    from accounts.services import newsletter_relay

    pushed: list[tuple[str, list[str]]] = []
    reason = OPTED_OUT if opted_out else None
    JobIntent.objects.update(available_at=timezone.now())
    with (
        patch.object(newsletter_relay, "relay_batch_opt_out_reasons", return_value=[reason]),
        patch.object(newsletter_relay, "relay_opt_out_reason", return_value=reason),
        patch.object(
            newsletter_relay,
            "push_consent",
            side_effect=lambda email, tags: pushed.append((email, list(tags))),
        ),
        patch("core.newsletter.subscribe_to_newsletter") as list_signup,
    ):
        list_signup.return_value.ok = True
        list_signup.return_value.status = "subscribed"
        run_due()
        run_due()
    return pushed


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class RelayOptOutWinsTests(RegistrantMailTestCase):
    """No onboarding path re-subscribes an address Relay holds an opt-out for (#670)."""

    def setUp(self):
        super().setUp()
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        family = Course.objects.create(slug="optout-zoomcamp", title="Optout Zoomcamp")
        cohort = Cohort.objects.create(
            course=family,
            slug="optout-zoomcamp-2027",
            title="Optout Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="optout-zoomcamp", title="Optout Zoomcamp", current_course=cohort, is_active=True
        )
        self.course_page = reverse("course_family", args=[family.slug])
        self.course_action = reverse("registration_campaign", args=[self.campaign.slug])

    def _confirm(self, email: str) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            Client().post(_confirm_path(email))

    def _slack(self, email: str) -> None:
        _slack_join(self.client, email, newsletter="on")
        self._confirm(email)

    def _event(self, email: str) -> None:
        # No questionnaire (t4430u): the seat's own verification email confirms it.
        self.client.post(f"{self.path}/register", {"email": email, "newsletter_consent": "on"})
        verify = EmailDelivery.objects.get(purpose="event-registration-verify")
        verify_path = verify.context_data["verify_url"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(verify_path[verify_path.index("/events/") :])

    def _course(self, email: str) -> None:
        self.client.post(
            self.course_action,
            {
                "page": self.course_page,
                "email": email,
                "name": "Opt Out",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": "on",
            },
        )
        self.client.post("/onboarding/course/", {"email": email, **PROFILE})
        self._confirm(email)

    def _newsletter(self, email: str) -> None:
        self.client.post(reverse("newsletter"), {"email": email})
        self.client.post("/onboarding/newsletter/", {"email": email, "newsletter": "on", **PROFILE})
        self._confirm(email)

    def test_no_questionnaire_path_pushes_an_opted_out_address(self):
        for name, path in (
            ("slack", self._slack),
            ("event", self._event),
            ("course", self._course),
            ("newsletter", self._newsletter),
        ):
            with self.subTest(name):
                self.client = Client()
                email = _address(f"optout-{name}")
                path(email)
                self.assertEqual(_run_contact_jobs(opted_out=True), [], name)

    def test_a_completed_slack_signup_queues_no_newsletter_push(self):
        """The join pages ask no newsletter box (#670): nothing is queued.

        A completed signup pushes nothing to Relay even for a clean address,
        and a stray posted ``newsletter`` field changes nothing: the vouch
        form does not read one.  The account keeps its unsubscribed state.
        """

        email = _address("optin-slack")
        self._slack(email)
        intent = PendingIntent.objects.get(action="slack", email_normalized=email)
        self.assertIsNotNone(intent.completed_at)
        followup = EmailDelivery.objects.get(purpose=services.FOLLOWUP_PURPOSE)
        self.assertTrue(followup.context_data["slack_request"])
        self.assertFalse(User.objects.get(email=email).newsletter_subscribed)
        self.assertEqual(_run_contact_jobs(opted_out=False), [])

    def test_without_an_opt_out_each_tick_reaches_relay(self):
        # Slack is not here: the join pages ask no newsletter box (#670), so a
        # Slack signup queues no consent push at all -- the previous test
        # covers an opted-out address, the Slack test above covers a clean one.
        paths = (("event", self._event), ("course", self._course))
        for name, path in paths:
            with self.subTest(name):
                self.client = Client()
                email = _address(f"optin-{name}")
                path(email)
                pushed = _run_contact_jobs(opted_out=False)
                self.assertTrue([tags for address, tags in pushed if address == email], name)

    def test_no_member_fast_path_pushes_an_opted_out_address(self):
        email = _address("optout-member")
        member = _ready_member(email)
        self.client.force_login(member)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
            self.client.post(
                self.course_action,
                {
                    "page": self.course_page,
                    "name": "Member Person",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "accepted_newsletter": "on",
                },
            )
        self.assertTrue(EventRegistration.objects.filter(normalized_email=email).exists())
        self.assertTrue(CourseRegistration.objects.filter(email_normalized=email).exists())
        self.assertEqual(_run_contact_jobs(opted_out=True), [])

    def test_a_member_without_a_bio_and_a_ticked_box_is_checked_too(self):
        email = _address("optout-unanswered")
        self.client.force_login(_ready_member(email, bio=False))
        self.client.post(f"{self.path}/register", {"newsletter_consent": "on"})
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/onboarding/event/", PROFILE)
        self.assertTrue(User.objects.get(email=email).newsletter_subscribed)
        self.assertEqual(_run_contact_jobs(opted_out=True), [])


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class DownloadSinglePushTests(DownloadsBase):
    def _download(self, email: str) -> None:
        session = self.client.session
        session["onboarding_carry"] = {
            "download": {
                "context": {"download": DE},
                "answers": {"enroll": False},
                "email": email,
                "newsletter": True,
            }
        }
        session.save()
        self.client.post("/onboarding/download/", {"email": email, **PROFILE})
        with self.captureOnCommitCallbacks(execute=True):
            Client().post(_confirm_path(email))

    def test_a_download_makes_exactly_one_push_with_the_old_tag_set(self):
        from accounts.services import course_interest

        email = _address("download-one-push")
        self._download(email)
        self.assertEqual(
            _run_contact_jobs(opted_out=False),
            [(email, ["consent-site", "consent-course-download", "course-interest-de-zoomcamp"])],
        )
        self.assertEqual(
            course_interest.interest_tags("de-zoomcamp"),
            ["consent-site", "consent-course-download", "course-interest-de-zoomcamp"],
        )

    def test_an_opted_out_download_is_never_pushed(self):
        email = _address("download-opted-out")
        self._download(email)
        self.assertEqual(_run_contact_jobs(opted_out=True), [])

    def test_a_member_fast_path_download_respects_the_opt_out(self):
        from accounts.tests.test_course_interest import SEND

        member = User.objects.create_user(
            username="download-member", email=_address("download-member")
        )
        self.client.force_login(_ready_member_for(member))
        with patch(SEND), self.captureOnCommitCallbacks(execute=True):
            self.post(DE, {"newsletter": "on"})
        self.assertEqual(_run_contact_jobs(opted_out=True), [])
