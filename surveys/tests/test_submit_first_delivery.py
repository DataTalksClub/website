"""Certificate delivery follows verified ownership of the account address."""

import uuid

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from community_base.mail.models import EmailDelivery
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.navigation import login_url_for_path
from courses.models.learner_profile import ensure_learner_profile
from surveys import respondents, services
from surveys.models import SurveyResponse

from .test_signup_tree import DEFINITION


class SubmitFirstCertificateDeliveryTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="submit-first-delivery", title="Submit first")
        self.survey.account_after_submit = True
        self.survey.save(update_fields=["account_after_submit"])
        services.save_draft(self.survey, DEFINITION)
        version = services.publish(self.survey)
        self.response = SurveyResponse.objects.create(
            version=version,
            submission_token=uuid.uuid4(),
            share_id=uuid.uuid4(),
            answers={"country": "Germany"},
        )
        self.signup_url = reverse("account_signup")
        self.claim_url = reverse("surveys:request-certificate", args=[self.survey.slug])
        self.deliveries = EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE)

    def set_session_claim(self):
        session = self.client.session
        session[respondents.CERTIFICATE_CLAIM_SESSION_KEY] = {
            "slug": self.survey.slug,
            "response_id": str(self.response.pk),
        }
        session.save()

    def test_password_signup_then_confirmation_in_a_different_browser(self):
        self.set_session_claim()
        signup = self.client.get(self.signup_url, {"next": self.claim_url})
        self.assertContains(signup, 'name="survey_certificate_name"')

        submitted = self.client.post(
            self.signup_url,
            {
                "next": self.claim_url,
                "survey_certificate_name": "  Riley   Member  ",
                "email": "riley@example.test",
                "password1": "A unique test credential 9084",
                "password2": "A unique test credential 9084",
            },
        )
        self.assertIn(reverse("account_email_verification_sent"), submitted["Location"])
        verification = self.client.get(submitted["Location"])
        self.assertContains(verification, "One last step: verify your email")
        self.assertContains(
            verification, "you can confirm the name on your tree planting certificate"
        )
        self.assertIn(respondents.CERTIFICATE_CLAIM_SESSION_KEY, self.client.session)
        self.response.refresh_from_db()
        user = self.response.user
        self.assertEqual(self.response.contact_email, "")
        self.assertTrue(self.response.certificate_requested)
        self.assertEqual(ensure_learner_profile(user).certificate_name, "Riley Member")
        self.assertEqual(ensure_learner_profile(user).country, "Germany")
        self.assertFalse(self.deliveries.exists())
        certificate_token = respondents.certificate_token(self.response)
        self.assertIsNone(respondents.response_for_certificate(self.survey.slug, certificate_token))

        alternate = Client()
        address = EmailAddress.objects.get(user=user, email=user.email)
        confirmation = reverse("account_confirm_email", args=[EmailConfirmationHMAC(address).key])
        with self.captureOnCommitCallbacks(execute=True):
            verified = alternate.post(confirmation, {"next": self.claim_url})
        self.assertRedirects(
            verified, login_url_for_path(self.claim_url), fetch_redirect_response=False
        )
        address.refresh_from_db()
        self.assertTrue(address.verified)
        self.assertFalse(self.deliveries.exists())

        alternate.force_login(user)
        preview = alternate.get(self.claim_url)
        self.assertContains(preview, "Riley Member")
        self.assertContains(preview, "Yes, send my certificate")
        self.assertEqual(preview["Referrer-Policy"], "strict-origin")
        self.assertIn("no-store", preview["Cache-Control"])
        self.assertFalse(self.deliveries.exists())
        self.assertContains(
            alternate.post(
                self.claim_url, {"destination": "confirm_name", "previewed_name": "Riley Member"}
            ),
            "We’ll email your tree planting certificate.",
        )
        self.assertEqual(self.deliveries.get().recipient_email, user.email)
        self.response.refresh_from_db()
        self.assertEqual(self.response.certificate_name, "Riley Member")
        self.assertTrue(respondents.certificate_issued(self.response))
        self.assertIsNotNone(
            respondents.response_for_certificate(self.survey.slug, certificate_token)
        )

        with self.captureOnCommitCallbacks(execute=True):
            self.assertTrue(respondents.request_account_certificate(self.response.pk, user))
            address.save(update_fields=["verified"])
        self.assertEqual(self.deliveries.count(), 1)

    def test_signup_name_field_requires_matching_unexpired_browser_intent(self):
        self.assertNotContains(
            self.client.get(self.signup_url, {"next": self.claim_url}),
            'name="survey_certificate_name"',
        )
        self.set_session_claim()
        self.assertNotContains(
            self.client.get(self.signup_url, {"next": "/courses/"}),
            'name="survey_certificate_name"',
        )

        self.response.submitted_at = timezone.now() - 2 * respondents.CERTIFICATE_CLAIM_MAX_AGE
        self.response.save(update_fields=["submitted_at"])
        self.assertNotContains(
            self.client.get(self.signup_url, {"next": self.claim_url}),
            'name="survey_certificate_name"',
        )

    def test_other_verified_address_does_not_authorize_delivery(self):
        user = User.objects.create_user(
            username="certificate-member",
            email="current@example.test",
            first_name="Jordan",
            last_name="Member",
        )
        with self.captureOnCommitCallbacks(execute=True):
            other = EmailAddress.objects.create(
                user=user, email="other@example.test", verified=True
            )
            self.assertTrue(respondents.attach_guest_response(self.response.pk, user, True))
            self.assertTrue(
                respondents.confirm_account_certificate_name(
                    self.response.pk, user, previewed_name="Jordan Member"
                )
            )
        self.assertEqual(respondents.verified_account_address(user), "")
        self.assertFalse(self.deliveries.exists())

        with self.captureOnCommitCallbacks(execute=True):
            other.email = user.email
            other.save(update_fields=["email", "verified"])
        self.assertEqual(self.deliveries.get().recipient_email, user.email)

    def test_verified_member_can_complete_their_name_after_claiming(self):
        user = User.objects.create_user(username="unnamed-member", email="unnamed@example.test")
        with self.captureOnCommitCallbacks(execute=True):
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
            self.assertTrue(respondents.attach_guest_response(self.response.pk, user, True))
        self.assertFalse(self.deliveries.exists())

        self.client.force_login(user)
        self.assertContains(self.client.get(self.claim_url), "Add my name")
        invalid = self.client.post(self.claim_url, {"destination": "update_name", "name": "  "})
        self.assertContains(invalid, "This field is required.")
        self.assertFalse(self.deliveries.exists())
        issued = self.client.post(
            self.claim_url, {"destination": "update_name", "name": "  Morgan   Member "}
        )
        self.assertContains(issued, "We’ll email your tree planting certificate.")
        self.response.refresh_from_db()
        self.assertTrue(respondents.certificate_issued(self.response))
        self.assertEqual(self.response.certificate_name, "Morgan Member")
        self.assertEqual(ensure_learner_profile(user).certificate_name, "Morgan Member")

        self.client.post(self.claim_url, {"destination": "update_name", "name": "Do not replace"})
        self.response.refresh_from_db()
        self.assertEqual(self.response.certificate_name, "Morgan Member")
        self.assertEqual(ensure_learner_profile(user).certificate_name, "Morgan Member")
        self.assertEqual(self.deliveries.count(), 1)

    def test_other_account_cannot_read_or_confirm_private_preview(self):
        owner = User.objects.create_user(username="owner", email="owner@example.test")
        intruder = User.objects.create_user(username="intruder", email="intruder@example.test")
        profile = ensure_learner_profile(owner)
        profile.certificate_name = "Private Owner Name"
        profile.save(update_fields=["certificate_name"])
        self.assertTrue(respondents.attach_guest_response(self.response.pk, owner, True))
        self.set_session_claim()
        self.client.force_login(intruder)
        for response in (
            self.client.get(self.claim_url),
            self.client.post(
                self.claim_url, {"destination": "update_name", "name": "Different account"}
            ),
        ):
            self.assertNotContains(response, "Private Owner Name", status_code=302)
        self.response.refresh_from_db()
        self.assertIsNone(self.response.certificate_name_confirmed_at)
        self.assertEqual(ensure_learner_profile(owner).certificate_name, "Private Owner Name")
        self.assertFalse(self.deliveries.exists())

    def test_legacy_certificate_stays_accessible_after_survey_policy_changes(self):
        user = User.objects.create_user(username="legacy-member", email="legacy@example.test")
        self.response.user = user
        self.response.edit_token_digest = "legacy-digest"
        self.response.certificate_requested = True
        self.response.certificate_name = "Legacy Member"
        self.response.save(
            update_fields=["user", "edit_token_digest", "certificate_requested", "certificate_name"]
        )
        with self.captureOnCommitCallbacks(execute=True):
            EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.assertFalse(self.deliveries.exists())
        token = respondents.certificate_token(self.response)
        self.assertEqual(
            respondents.response_for_certificate(self.survey.slug, token), self.response
        )
