"""The course-page registration flow (owner decision 2026-12-06).

Paths: a new visitor's one form for an open and an application course (the
emailed link completes it on any device, behind one explicit button), an
existing member with a complete profile (one click), with missing fields or a
stale profile ("Is this still correct?"), a double submit, the 301 from the old
campaign URL, and the anonymous course page staying cacheable (no CSRF token).
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.learner_profile import LearnerProfile
from courses.models.pending_registration import PendingCourseRegistration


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

    def member(self, email="member@example.com", *, profile=True, confirmed_days_ago=1, **user):
        account = User.objects.create_user(username=email, email=email, password="pw")
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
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
        self.assertNotIn("csrfmiddlewaretoken", page)

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(self.action, self.new_visitor_payload())
        self.assertRedirects(response, f"{self.page}#register", fetch_redirect_response=False)
        self.assertFalse(CourseRegistration.objects.exists())
        self.assertFalse(User.objects.filter(email="new.person@example.com").exists())
        pending = PendingCourseRegistration.objects.get()
        self.assertNotIn("new.person", pending.token_hash)
        check = client.get(self.page).content.decode()
        self.assertIn("Check your email", check)
        self.assertIn("new.person@example.com", check)

        path = self.confirm_path("new.person@example.com")
        self.assertNotIn("new.person", path)
        other_device = Client()
        # A mail scanner's GET registers nobody.
        confirm_page = other_device.get(path)
        self.assertContains(confirm_page, "Confirm and register")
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
        self.assertEqual(account.newsletter_consent_source, "course registration")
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

        # The link again: nothing new, back to the course page.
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
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, payload)
        path = self.confirm_path("applicant@example.com")
        self.assertContains(Client().get(path), "Confirm and apply")
        browser = Client()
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
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, self.new_visitor_payload(email="known@example.com"))
        browser = Client()
        with self.captureOnCommitCallbacks(execute=True):
            browser.post(self.confirm_path("known@example.com"))
        registration = CourseRegistration.objects.get()
        self.assertEqual(registration.user, account)
        self.assertNotIn("_auth_user_id", browser.session)
        # The existing profile is not overwritten by the anonymous form.
        self.assertEqual(LearnerProfile.objects.get(user=account).country, "Canada")
        self.assertIn("sign in", browser.get(self.page).content.decode())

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

    def test_complete_pending_registration_send_registered_flag(self):
        from courses.services.registration_flow import (
            complete_pending_registration,
            start_pending_registration,
        )

        silent_pending = start_pending_registration(
            self.campaign,
            email="silent.confirm@example.com",
            cleaned_data={
                "name": "Silent Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
        )
        with (
            patch("courses.services.registration_flow.queue_registration_contacts") as contacts,
            patch("courses.services.registration_flow.record_submitted") as submitted,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                silent = complete_pending_registration(silent_pending, send_registered=False)

        self.assertTrue(silent.created_account)
        self.assertTrue(silent.created_registration)
        self.assertTrue(silent.registration.email_confirmed)
        contacts.assert_called_once_with(silent.registration.pk)
        submitted.assert_called_once_with(silent.registration, user=silent.user)
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key="course-registered",
                recipient_email="silent.confirm@example.com",
            ).exists()
        )

        default_pending = start_pending_registration(
            self.campaign,
            email="loud.confirm@example.com",
            cleaned_data={
                "name": "Loud Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "accepted_newsletter": True,
            },
        )
        with (
            patch("courses.services.registration_flow.queue_registration_contacts") as contacts,
            patch("courses.services.registration_flow.record_submitted") as submitted,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                default = complete_pending_registration(default_pending)

        self.assertTrue(default.created_account)
        self.assertTrue(default.created_registration)
        contacts.assert_called_once_with(default.registration.pk)
        submitted.assert_called_once_with(default.registration, user=default.user)
        self.assertTrue(
            EmailDelivery.objects.filter(
                template_key="course-registered",
                recipient_email="loud.confirm@example.com",
            ).exists()
        )


class MemberTests(RegistrationFlowBase):
    def test_complete_profile_with_a_decision_registers_in_one_click(self):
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
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.accepted_newsletter)
        account.refresh_from_db()
        self.assertTrue(account.newsletter_subscribed)
        self.assertTrue(EmailDelivery.objects.filter(template_key="course-registered").exists())
        self.assertIn("You&#x27;re registered for", self.client.get(self.page).content.decode())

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

    def test_an_undecided_member_ticking_the_box_gets_a_confirmation_not_a_subscription(self):
        account = self.member()
        # A social-style account: no usable password, so no earlier click.
        account.set_unusable_password()
        account.save()
        self.client.force_login(account)
        self.assertIn('name="accepted_newsletter"', self.client.get(self.page).content.decode())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page, "accepted_newsletter": "on"})
        account.refresh_from_db()
        self.assertFalse(account.newsletter_subscribed)
        self.assertIsNotNone(account.newsletter_confirmation_sent_at)
        self.assertTrue(EmailDelivery.objects.filter(template_key="newsletter-confirm").exists())
        self.assertTrue(CourseRegistration.objects.get().accepted_newsletter)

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
