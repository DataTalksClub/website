"""The course-page registration flow (owner decision 2026-12-06).

Paths: a new visitor's one form for an open and an application course (the
emailed link completes it on any device, behind one explicit button), an
existing member with a complete profile (one click), with missing fields or a
stale profile ("Is this still correct?"), a double submit, the 301 from the old
campaign URL, and the anonymous course page staying cacheable (no CSRF token).
"""

from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django import forms
from django.contrib.auth.models import Permission
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.models.pending_registration import PendingCourseRegistration
from courses.services.registration_totals_admin import course_registration_totals
from courses.views.registration_form import NewVisitorRegistrationForm
from onboarding.tests.helpers import answered_member
from slack_access.models import Application

#: The About you questionnaire's Slack questions, which the course form
#: continues to (intake 2955fb98): the bio, the sharing consent and the three
#: community-rules boxes. The join method pages (#670) ask the rules, and the
#: vouch page the consent, on their own forms.
SLACK_PROFILE = {
    "about_me": "Study data",
    "public_profile_consent": "on",
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}
#: A join method page's own form: the three community-rules boxes. The
#: LinkedIn method page opens a request with these alone.
SLACK_RULES = {
    "rules_guidelines": "on",
    "rules_asking": "on",
    "rules_promotion": "on",
}


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class RegistrationFlowBase(TestCase):
    def setUp(self):
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        self.family = Course.objects.create(slug="flow-zoomcamp", title="Flow Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="flow-zoomcamp-2027",
            title="Flow Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="flow-zoomcamp",
            title="Flow Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        self.page = reverse("course_family", args=[self.family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])

    def make_application(self):
        self.campaign.requires_approval = True
        self.campaign.save(update_fields=["requires_approval"])

    def member(
        self,
        email="member@example.com",
        *,
        profile=True,
        confirmed_days_ago=1,
        answered=True,
        **user,
    ):
        account = User.objects.create_user(username=email, email=email, password="pw")
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
        if answered:
            # Saved questionnaire answers keep the member on the one-click
            # form (issue #670); without them the onboarding questionnaire
            # comes first (``onboarding/tests/test_actions.py``).
            answered_member(account)
        if user:
            User.objects.filter(pk=account.pk).update(**user)
            account.refresh_from_db()
        if profile:
            LearnerProfile.objects.update_or_create(
                user=account,
                defaults={
                    "certificate_name": "Member Person",
                    "country": "Canada",
                    "region": "North America",
                    "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                    "profile_confirmed_at": timezone.now() - timedelta(days=confirmed_days_ago),
                },
            )
        return account

    def new_visitor_payload(self, email="new.person@example.com", **extra):
        return {
            "page": self.page,
            "email": email,
            "name": "New Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "accepted_newsletter": "on",
            **extra,
        }

    def visitor_signup(self, client, payload=None):
        """A new visitor's course form, then the onboarding questionnaire (issue #670).

        Returns the path of the one emailed link, which completes the
        registration (``onboarding.handlers.course``).
        """

        payload = payload or self.new_visitor_payload()
        response = client.post(self.action, payload)
        self.assertEqual(response["Location"], "/onboarding/course/")
        client.post("/onboarding/course/", {"email": payload["email"], **SLACK_PROFILE})
        delivery = EmailDelivery.objects.filter(
            template_key="onboarding-verify", recipient_email=payload["email"]
        ).latest("pk")
        match = re.search(r"/onboarding/confirm/[^/]+/", delivery.context_data["confirm_url"])
        assert match is not None
        return match.group(0)

    def confirm_path(self, email):
        delivery = EmailDelivery.objects.filter(
            template_key="course-registration-pending", recipient_email=email
        ).latest("pk")
        url = delivery.context_data["confirm_url"]
        return url[url.index("/courses/") :]


class NewVisitorTests(RegistrationFlowBase):
    def test_open_course_one_form_then_confirm_on_another_device(self):
        client = Client(enforce_csrf_checks=True)
        page = client.get(self.page).content.decode()
        self.assertIn('id="register"', page)
        self.assertIn('id="registration-form-heading"', page)
        self.assertIn('data-registration-state="new_visitor"', page)
        # The cached anonymous page carries no CSRF token.
        self.assertNotIn('<input type="hidden" name="csrfmiddlewaretoken"', page)

        # The form is CSRF-exempt and hands the answers to the onboarding
        # questionnaire (issue #670), whose own form carries a token.
        response = client.post(self.action, self.new_visitor_payload())
        self.assertEqual(response["Location"], "/onboarding/course/")
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertFalse(User.objects.filter(email="new.person@example.com").exists())

        path = self.visitor_signup(Client(), self.new_visitor_payload())
        self.assertNotIn("new.person", path)
        other_device = Client()
        # A mail scanner's GET registers nobody.
        confirm_page = other_device.get(path)
        self.assertContains(confirm_page, "Confirm my email")
        self.assertFalse(CourseRegistration.objects.exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = other_device.post(path)
        self.assertRedirects(response, f"{self.page}#register", fetch_redirect_response=False)
        account = User.objects.get(email="new.person@example.com")
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, account)
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, CourseRegistration.Status.APPROVED)
        self.assertEqual(registration.country, "Germany")
        self.assertTrue(registration.accepted_newsletter)
        self.assertTrue(account.newsletter_subscribed)
        self.assertEqual(account.newsletter_consent_source, "onboarding")
        profile = LearnerProfile.objects.get(user=account)
        self.assertEqual(profile.certificate_name, "New Person")
        self.assertIsNotNone(profile.profile_confirmed_at)
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registered", recipient_email="new.person@example.com"
            ).exists()
        )
        done = other_device.get(self.page).content.decode()
        self.assertIn("Thanks for confirming your email, you&#x27;re registered for", done)
        self.assertIn("Go to the course", done)
        # Course registration never approves Slack access (#670): the request
        # waits for the ordinary staff review. The join method pages own the
        # request opening; the retired /slack?join=1 panel only redirects to
        # the chooser now, so the method's own form is what opens it.
        slack = other_device.post(reverse("slack-access:join-linkedin"), SLACK_RULES)
        self.assertEqual(slack.status_code, 302)
        self.assertEqual(Application.objects.get(user=account).state, Application.State.PENDING)

        # The link again: nothing new.
        again = other_device.post(path)
        self.assertEqual(again.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_application_course_asks_its_questions_in_the_same_form(self):
        self.make_application()
        page = self.client.get(self.page).content.decode()
        self.assertIn('name="experience"', page)
        self.assertIn('name="accepted_nebius_sharing"', page)
        self.assertIn("Send application", page)
        payload = self.new_visitor_payload(
            email="applicant@example.com",
            experience="Five years of Python.",
            motivation="Build agents.",
            prereq_python="on",
            accepted_nebius_sharing="on",
        )
        browser = Client()
        path = self.visitor_signup(browser, payload)
        self.assertContains(Client().get(path), "apply for Flow Zoomcamp")
        with self.captureOnCommitCallbacks(execute=True):
            browser.post(path)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(registration.experience, "Five years of Python.")
        self.assertTrue(registration.prereq_python)
        self.assertTrue(registration.accepted_nebius_sharing)
        done = browser.get(self.page).content.decode()
        self.assertIn("Thanks, your application for", done)
        self.assertNotIn("Go to the course", done)

    def test_missing_fields_come_back_with_their_errors(self):
        payload = self.new_visitor_payload()
        payload.pop("country")
        response = self.client.post(self.action, payload)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(PendingCourseRegistration.objects.exists())
        page = self.client.get(self.page).content.decode()
        self.assertIn("This field is required.", page)
        self.assertIn('value="new.person@example.com"', page)

    def test_newsletter_box_left_unticked_is_refused_while_required(self):
        payload = self.new_visitor_payload()
        payload.pop("accepted_newsletter")
        self.client.post(self.action, payload)
        self.assertFalse(PendingCourseRegistration.objects.exists())

    def test_an_address_with_an_account_is_registered_but_not_signed_in(self):
        account = self.member("known@example.com", newsletter_subscribed=False)
        EmailAddress.objects.filter(user=account).update(verified=False)
        path = self.visitor_signup(Client(), self.new_visitor_payload(email="known@example.com"))
        browser = Client()
        with self.captureOnCommitCallbacks(execute=True):
            browser.post(path)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, account)
        self.assertNotIn("_auth_user_id", browser.session)
        # The existing profile is not overwritten by the anonymous form.
        self.assertEqual(LearnerProfile.objects.get(user=account).country, "Canada")
        self.assertIn("sign in", browser.get(self.page).content.decode())

    def test_signed_out_verified_member_is_asked_to_sign_in_without_emailing(self):
        account = self.member("known@example.com", newsletter_subscribed=False)
        payload = self.new_visitor_payload(email=account.email)
        response = self.client.post(self.action, payload)

        page = self.client.post(response["Location"], {"email": account.email, **SLACK_PROFILE})

        self.assertContains(page, "Sign in to your account to continue.")
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(EmailDelivery.objects.filter(template_key="onboarding-verify").exists())

    def test_an_invalid_link_explains_itself(self):
        response = self.client.get(reverse("registration_pending_confirm", args=["nope"]))
        self.assertEqual(response.status_code, 404)

    def test_complete_pending_registration_locks_only_pending_row_with_nullable_course(self):
        """Regression test: select_for_update must not lock nullable campaign__current_course."""
        from django.db import transaction

        from courses.services.registration_flow import (
            complete_pending_registration,
            start_pending_registration,
        )

        orphan = RegistrationCampaign.objects.create(
            slug="orphan-null-course", title="Orphan", is_active=True, current_course=None
        )
        pending = start_pending_registration(
            orphan,
            email="orphan.confirm@example.com",
            cleaned_data={
                "name": "Orphan Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
        )
        with transaction.atomic():
            first = complete_pending_registration(pending)
            second = complete_pending_registration(pending)
        self.assertTrue(first.created_registration)
        self.assertFalse(second.created_registration)
        self.assertEqual(first.registration.pk, second.registration.pk)
        self.assertIsNone(first.registration.course)


class MemberTests(RegistrationFlowBase):
    def test_member_form_has_no_confirmation_step_for_a_verified_account(self):
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)

        response = self.client.get(self.page)

        self.assertEqual(response.context["registration_state"], "member")
        self.assertNotContains(response, "we will email a confirmation link after you submit")
        self.client.post(self.action, {"page": self.page})
        registration = CourseRegistration.objects.get(user=account)
        self.assertTrue(registration.email_confirmed)

    def test_complete_verified_profile_registers_without_email_confirmation(self):
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)
        page = self.client.get(self.page).content.decode()
        self.assertIn('data-registration-state="member"', page)
        self.assertNotIn('name="accepted_newsletter"', page)
        self.assertNotIn("Is this still correct?", page)
        self.assertIn("Registering as", page)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.action, {"page": self.page})
        self.assertRedirects(response, f"{self.page}#register", fetch_redirect_response=False)
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, account)
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.email_confirmation_token)
        self.assertFalse(registration.accepted_newsletter)
        account.refresh_from_db()
        self.assertTrue(account.newsletter_subscribed)
        self.assertFalse(
            EmailDelivery.objects.filter(template_key="course-registration-confirmation").exists()
        )
        self.assertNotContains(self.client.get(self.page), "Check your inbox to finish registering")

        slack_url = reverse("slack-access:application")
        self.assertEqual(
            self.client.post(reverse("slack-access:join-linkedin"), SLACK_RULES).status_code, 302
        )
        application = Application.objects.get(user=account)
        self.assertEqual(application.state, Application.State.PENDING)

        done_page = self.client.get(self.page)
        self.assertContains(done_page, 'data-registration-state="done"')
        self.assertContains(done_page, "Go to the course")
        # A confirmed course registration leaves the Slack request pending (#670).
        self.assertEqual(self.client.get(slack_url).status_code, 200)
        application.refresh_from_db()
        self.assertEqual(application.state, Application.State.PENDING)
        self.assertEqual(application.approval_source, "")

    def test_an_unsubscribed_member_is_not_asked_and_stays_unsubscribed(self):
        account = self.member(
            newsletter_subscribed=False, newsletter_preference_changed_at=timezone.now()
        )
        self.client.force_login(account)
        self.assertNotIn('name="accepted_newsletter"', self.client.get(self.page).content.decode())
        self.client.post(self.action, {"page": self.page})
        account.refresh_from_db()
        self.assertFalse(account.newsletter_subscribed)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_verified_member_ticking_the_box_activates_newsletter_immediately(self):
        account = self.member()
        # A social-style account: no usable password, so no earlier click.
        account.set_unusable_password()
        account.save()
        self.client.force_login(account)
        self.assertIn('name="accepted_newsletter"', self.client.get(self.page).content.decode())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page, "accepted_newsletter": "on"})
        account.refresh_from_db()
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.accepted_newsletter)
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key__in=["course-registration-confirmation", "newsletter-confirm"]
            ).exists()
        )
        self.assertTrue(registration.email_confirmed)
        self.assertTrue(account.newsletter_subscribed)
        self.assertEqual(account.newsletter_consent_source, "course registration")

    def test_missing_fields_are_asked_inline_and_written_back(self):
        account = self.member(newsletter_subscribed=True)
        LearnerProfile.objects.filter(user=account).update(country="", region="")
        self.client.force_login(account)
        page = self.client.get(self.page).content.decode()
        self.assertIn("A few details we don", page)
        self.assertIn('name="country"', page)
        self.assertIn("Is this still correct?", page)
        self.assertIn("Yes, register me", page)

        self.client.post(
            self.action,
            {
                "page": self.page,
                "name": "Member Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_SCIENTIST,
            },
        )
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.country, "Germany")
        profile = LearnerProfile.objects.get(user=account)
        self.assertEqual(profile.country, "Germany")
        assert profile.profile_confirmed_at is not None
        self.assertGreater(profile.profile_confirmed_at, timezone.now() - timedelta(minutes=1))

    def test_a_stale_profile_gets_the_quick_confirmation(self):
        account = self.member(newsletter_subscribed=True, confirmed_days_ago=400)
        self.client.force_login(account)
        page = self.client.get(self.page).content.decode()
        self.assertIn("Is this still correct?", page)
        self.assertIn("Member Person", page)
        self.assertNotIn("A few details we don", page)

    def test_a_double_submit_shows_the_registered_state(self):
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)
        first = self.client.post(self.action, {"page": self.page})
        second = self.client.post(self.action, {"page": self.page})
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        self.assertIn('data-registration-state="done"', self.client.get(self.page).content.decode())

    def test_member_post_requires_a_csrf_token(self):
        account = self.member(newsletter_subscribed=True)
        client = Client(enforce_csrf_checks=True)
        client.force_login(account)
        response = client.post(self.action, {"page": self.page})
        self.assertEqual(response.status_code, 403)
        self.assertFalse(CourseRegistration.objects.exists())


class RedirectTests(RegistrationFlowBase):
    def test_old_campaign_url_redirects_to_the_course_page_keeping_the_query(self):
        response = self.client.get(f"{self.action}?src=xsell&from=other")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], f"{self.page}?src=xsell&from=other#register")

    def test_a_campaign_without_a_family_page_keeps_its_own_page(self):
        orphan = RegistrationCampaign.objects.create(slug="orphan", title="Orphan", is_active=True)
        response = self.client.get(reverse("registration_campaign", args=[orphan.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="register"')


class LegacyRegisterLinkTests(RegistrationFlowBase):
    """``/register/<campaign>`` reaches the course page in one hop (intake 59a84e14)."""

    def setUp(self):
        super().setUp()
        # The slashless aliases exist for these slugs only.
        self.campaign.slug = "de-zoomcamp"
        self.campaign.save(update_fields=["slug"])

    def test_both_legacy_spellings_redirect_once_keeping_the_query(self):
        for path in ("/register/de-zoomcamp", "/register/de-zoomcamp/"):
            with self.subTest(path=path):
                response = self.client.get(f"{path}?utm_source=x")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], f"{self.page}?utm_source=x#register")
                self.assertIn("no-store", response["Cache-Control"])
                clean = self.client.get(path)
                self.assertEqual(clean["Location"], f"{self.page}#register")
                self.assertIn("public", clean["Cache-Control"])
                # The course page answers the target itself: no second hop.
                self.assertEqual(self.client.get(self.page).status_code, 200)

    def test_src_click_and_ref_visit_are_remembered_on_the_one_hop(self):
        from courses.services import cross_sell
        from courses.services.invite_links import SESSION_KEY

        inviter = self.member("inviter@example.com")
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=inviter,
            email=inviter.email,
            email_confirmed=True,
        )
        from courses.models.invite import InviteCode

        code = InviteCode.objects.create(user=inviter, code="abc23def")
        src = next(iter(cross_sell.LINK_SOURCES))
        for path in ("/register/de-zoomcamp", "/register/de-zoomcamp/"):
            with self.subTest(path=path):
                client = Client()
                with patch("courses.services.cross_sell.record_event") as event:
                    response = client.get(f"{path}?src={src}&ref={code.code}")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(
                    response["Location"], f"{self.page}?src={src}&ref={code.code}#register"
                )
                event.assert_called_once()
                session = client.session
                self.assertIn(str(self.campaign.pk), session[cross_sell.SESSION_SOURCE_KEY])
                self.assertIn(str(self.campaign.pk), session[SESSION_KEY])

    def test_inactive_campaign_keeps_the_old_hop(self):
        self.campaign.is_active = False
        self.campaign.save(update_fields=["is_active"])
        response = self.client.get("/register/de-zoomcamp")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "/courses/register/de-zoomcamp/")


@override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
class ProvidersFragmentCacheTests(RegistrationFlowBase):
    """The provider buttons are shared by every clean anonymous fetch (intake 59a84e14)."""

    PROVIDERS = [{"id": "google", "name": "Google", "login_url": "/accounts/google/login/"}]

    def setUp(self):
        from core.page_cache import reset_page_cache_state

        super().setUp()
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        self.url = reverse("registration_providers_fragment", args=[self.campaign.slug])
        providers = patch(
            "accounts.views.login.get_available_providers",
            side_effect=lambda safe_next: [
                {**p, "login_url": f"{p['login_url']}?next={safe_next}"} for p in self.PROVIDERS
            ],
        )
        providers.start()
        self.addCleanup(providers.stop)

    def get(self, client=None, **extra):
        return (client or Client()).get(self.url, **extra)

    def test_clean_anonymous_fetch_is_public_and_the_second_is_a_page_cache_hit(self):
        first = self.get()
        self.assertEqual(first.status_code, 200)
        directives = first["Cache-Control"]
        self.assertIn("public", directives)
        self.assertIn("max-age=300", directives)
        self.assertNotIn("private", directives)
        self.assertNotIn("csrftoken", first.cookies)
        self.assertNotIn("csrfmiddlewaretoken", first.content.decode())
        with CaptureQueriesContext(connection) as queries:
            second = self.get()
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(second.content, first.content)
        self.assertLessEqual(len(queries), 2)

    def test_body_holds_no_viewer_state(self):
        anonymous = self.get().content
        member = self.member()
        client = Client()
        client.force_login(member)
        signed_in = self.get(client)
        # Same bytes for a member: nothing in the fragment reads the viewer.
        self.assertEqual(signed_in.content, anonymous)
        self.assertNotIn(member.email.encode(), signed_in.content)

    def test_signed_in_and_cookie_bearing_fetches_stay_private_and_uncached(self):
        self.get()  # store the anonymous fragment
        member = self.member()
        client = Client()
        client.force_login(member)
        signed_in = self.get(client)
        self.assertNotIn("X-Page-Cache", signed_in.headers)
        self.assertIn("no-store", signed_in["Cache-Control"])
        cookie_client = Client()
        cookie_client.cookies["sessionid_unknown"] = "x"
        with_cookie = self.get(cookie_client)
        self.assertNotIn("X-Page-Cache", with_cookie.headers)
        self.assertIn("no-store", with_cookie["Cache-Control"])

    def test_missing_providers_are_never_shared(self):
        self.PROVIDERS = []
        response = self.get()
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn("X-Page-Cache", self.get().headers)

    def test_inactive_campaign_is_not_found(self):
        self.campaign.is_active = False
        self.campaign.save(update_fields=["is_active"])
        self.assertEqual(self.get().status_code, 404)


class OAuthFirstRegistrationTests(RegistrationFlowBase):
    def _mock_providers(self, next_url):
        return [
            {
                "id": "google",
                "name": "Google",
                "login_url": f"/accounts/google/login/?next={next_url}",
            },
            {
                "id": "github",
                "name": "GitHub",
                "login_url": f"/accounts/github/login/?next={next_url}",
            },
            {
                "id": "slack",
                "name": "Slack",
                "login_url": f"/accounts/slack/login/?next={next_url}",
            },
        ]

    def test_new_visitor_shows_providers_first_and_collapses_email_form_by_default(self):
        with patch(
            "accounts.views.login.get_available_providers", side_effect=self._mock_providers
        ):
            page = self.client.get(self.page).content.decode()
        self.assertIn("data-registration-providers=", page)
        self.assertIn("data-registration-email-fold", page)
        self.assertNotIn("data-registration-email-fold\n    open", page)
        self.assertIn("Or register with email", page)
        self.assertNotIn('<input type="hidden" name="csrfmiddlewaretoken"', page)
        # No sentence above the buttons repeats them (owner, 2026-12-11):
        # the buttons already name the providers.
        self.assertNotIn("prefill your registration", page)
        # Social providers appear before the collapsed email form.
        self.assertLess(
            page.index("data-registration-providers="),
            page.index("data-registration-email-fold"),
        )

    def test_email_fold_opens_automatically_on_validation_errors(self):
        payload = self.new_visitor_payload()
        payload.pop("country")
        self.client.post(self.action, payload)
        with patch(
            "accounts.views.login.get_available_providers", side_effect=self._mock_providers
        ):
            page = self.client.get(self.page).content.decode()
        self.assertIn("data-registration-email-fold", page)
        self.assertIn("open", page.split("data-registration-email-fold", 1)[1].split(">", 1)[0])
        self.assertIn("This field is required.", page)

    def test_providers_fragment_returns_register_anchor_in_next(self):
        captured = []

        def _capture(safe_next):
            captured.append(safe_next)
            return self._mock_providers(safe_next)

        with patch("accounts.views.login.get_available_providers", side_effect=_capture):
            response = self.client.get(
                reverse("registration_providers_fragment", args=[self.campaign.slug])
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(captured, [f"{self.page}#register"])
        self.assertContains(response, "Continue with Google")
        self.assertContains(response, "Continue with GitHub")
        self.assertContains(response, "Continue with Slack")

    def test_new_oauth_user_skips_welcome_and_prefills_course_registration_form(self):
        from django.contrib.messages.middleware import MessageMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware
        from django.http import HttpResponse
        from django.test import RequestFactory

        from accounts.auth import AccountAdapter

        oauth_user = User.objects.create_user(
            username="oauth-jane",
            email="jane.oauth@gmail.com",
            first_name="Jane",
            last_name="OAuth",
        )
        oauth_user.set_unusable_password()
        oauth_user.save()
        EmailAddress.objects.create(
            user=oauth_user, email="jane.oauth@gmail.com", verified=True, primary=True
        )

        # post_login with signup=True and #register anchor goes straight back to #register.
        req = RequestFactory().get("/accounts/google/login/callback/")
        SessionMiddleware(HttpResponse).process_request(req)
        MessageMiddleware(HttpResponse).process_request(req)
        req.session.save()
        req.user = oauth_user
        redirect_response = AccountAdapter(req).post_login(
            req,
            oauth_user,
            email_verification="none",
            signal_kwargs=None,
            email=None,
            signup=True,
            redirect_url=f"{self.page}#register",
        )
        self.assertEqual(redirect_response["Location"], f"{self.page}#register")

        # On the course page, email and name are prefilled; user fills country/role once.
        self.client.force_login(oauth_user)
        page = self.client.get(self.page).content.decode()
        self.assertIn('data-registration-state="member"', page)
        self.assertIn("jane.oauth@gmail.com", page)
        self.assertIn('value="Jane OAuth"', page)

        with self.captureOnCommitCallbacks(execute=True):
            post_resp = self.client.post(
                self.action,
                {
                    "page": self.page,
                    "name": "Jane OAuth",
                    "country": "Germany",
                    "role": CourseRegistration.Role.DATA_ENGINEER,
                    "accepted_newsletter": "on",
                },
            )
        # Provider verification is sufficient after the new member answers the questionnaire.
        self.assertEqual(post_resp["Location"], "/onboarding/course/")
        self.assertFalse(CourseRegistration.objects.exists())
        with self.captureOnCommitCallbacks(execute=True):
            completed = self.client.post("/onboarding/course/", SLACK_PROFILE)
        self.assertRedirects(completed, f"{self.page}#register", fetch_redirect_response=False)
        self.assertFalse(EmailDelivery.objects.filter(template_key="onboarding-verify").exists())
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, oauth_user)
        self.assertEqual(registration.email_normalized, "jane.oauth@gmail.com")
        self.assertEqual(registration.name, "Jane OAuth")
        self.assertEqual(registration.country, "Germany")
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.user, oauth_user)


class RegistrationHeardFromTests(RegistrationFlowBase):
    def test_visitor_confirmation_saves_other_and_accepts_no_answer(self):
        for index, (answers, expected) in enumerate(
            (
                (
                    {"heard_from": "other", "heard_from_other": "  A study group  "},
                    ("other", "A study group"),
                ),
                ({}, ("", "")),
            )
        ):
            with self.subTest(answers=answers):
                payload = self.new_visitor_payload(f"visitor{index}@example.com", **answers)
                path = self.visitor_signup(Client(), payload)
                browser = Client()
                self.assertContains(browser.get(path), "Confirm my email")
                self.assertEqual(browser.post(path).status_code, 302)
                row = CourseRegistration.objects.get(email=payload["email"])
                self.assertTrue(row.email_confirmed)
                self.assertEqual((row.heard_from, row.heard_from_other), expected)

        report = course_registration_totals({"family": self.family.slug})
        for sources in (report["cohorts"][0]["by_source"], report["totals"]["by_source"]):
            self.assertEqual(
                {row["source"]: row["rows"] for row in sources if row["rows"]}, {"other": 1, "": 1}
            )
        self.assertNotIn("A study group", str(report))

    def test_signed_in_registration_saves_choice_and_discards_irrelevant_text(self):
        account = self.member(newsletter_subscribed=True)
        self.client.force_login(account)
        self.assertContains(self.client.get(self.page), "How did you hear about this course?")
        response = self.client.post(
            self.action,
            {"page": self.page, "heard_from": "youtube", "heard_from_other": "Do not save"},
        )
        self.assertEqual(response.status_code, 302)
        row = CourseRegistration.objects.get(user=account)
        self.assertEqual((row.heard_from, row.heard_from_other), ("youtube", ""))

    def test_form_has_eight_optional_radio_choices_and_rejects_unknown_source(self):
        form = NewVisitorRegistrationForm(campaign=self.campaign)
        source = form.fields["heard_from"]
        assert isinstance(source, forms.ChoiceField)
        self.assertFalse(source.required)
        self.assertEqual(source.widget.input_type, "radio")
        self.assertEqual(
            source.choices,
            [
                ("friend", "A friend or colleague recommended it"),
                ("google", "Google search"),
                ("youtube", "YouTube"),
                ("linkedin", "LinkedIn"),
                ("x", "X (Twitter)"),
                ("newsletter", "DataTalks.Club newsletter"),
                ("podcast", "A podcast"),
                ("other", "Other"),
            ],
        )
        invalid = NewVisitorRegistrationForm(
            self.new_visitor_payload(heard_from="shortwave"), campaign=self.campaign
        )
        self.assertFalse(invalid.is_valid())
        self.assertIn("heard_from", invalid.errors)

    def test_studio_shows_cohort_sources_to_authorized_staff(self):
        account = self.member(is_staff=True)
        self.client.force_login(account)
        url = reverse("studio:course-registration-totals")
        self.assertEqual(self.client.get(url).status_code, 403)
        account.user_permissions.add(
            Permission.objects.get(content_type__app_label="courses", codename="view_course")
        )
        path = self.visitor_signup(Client(), self.new_visitor_payload(heard_from="podcast"))
        self.assertEqual(Client().post(path).status_code, 302)
        response = self.client.get(url, {"family": self.family.slug})
        self.assertContains(response, self.cohort.title)
        self.assertContains(response, '<th scope="row">A podcast</th>', html=True)
        self.assertContains(response, "1 saved registration")
