import uuid
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import Client, TestCase
from django.urls import resolve, reverse

from accounts.models import User
from courses.models.learner_profile import ensure_learner_profile
from surveys import respondents, services
from surveys.models import SurveyResponse

from .test_signup_tree import DEFINITION


class SubmitFirstSurveyTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="submit-first-survey", title="Submit first")
        self.survey.account_after_submit = True
        self.survey.save(update_fields=["account_after_submit"])
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.take_url = reverse("surveys:take", args=[self.survey.slug])
        self.thanks_url = reverse("surveys:thanks", args=[self.survey.slug])
        self.claim_url = reverse("surveys:request-certificate", args=[self.survey.slug])
        self.answers = {
            "q_country": "Germany",
            "q_feedback": "Test answer",
            "submission_token": str(uuid.uuid4()),
        }

    def submit(self):
        response = self.client.post(self.take_url, self.answers)
        self.assertRedirects(response, self.thanks_url, fetch_redirect_response=False)
        return SurveyResponse.objects.get()

    def certificate_post(self, response, destination):
        return self.client.post(
            self.claim_url, {"response": str(response.pk), "destination": destination}
        )

    def assert_certificate_url(self, url, response, *, preview=False):
        expected_route = "surveys:certificate-preview" if preview else "surveys:certificate"
        match = resolve(urlsplit(url).path)
        self.assertEqual(match.view_name, expected_route)
        self.assertEqual(match.kwargs["slug"], self.survey.slug)
        self.assertEqual(
            respondents.response_for_certificate(self.survey.slug, match.kwargs["token"]),
            response,
        )

    def test_guest_sees_questions_and_saves_before_account_entry(self):
        form = self.client.get(self.take_url)
        self.assertContains(form, "Where do you live?")
        self.assertNotContains(form, "Certificate preview")
        self.assertNotContains(form, "Already a community member?")
        response = self.submit()
        self.assertEqual(response.answers, {"country": "Germany", "feedback": "Test answer"})
        self.assertIsNone(response.user_id)
        self.assertIsNone(response.edit_token_digest)
        self.assertEqual(response.contact_email, "")
        self.assertFalse(response.certificate_requested)
        thanks = self.client.get(self.thanks_url)
        self.assertContains(thanks, "Your answers are saved.")
        self.assertContains(thanks, "Create a free account")
        self.assertEqual(thanks.context["certificate_preview"]["name"], "Community member")
        self.assertNotContains(thanks, "Private edit link")
        self.assertNotContains(thanks, str(response.share_id))
        self.assertFalse(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).exists())

    def test_member_thank_you_prefills_the_private_preview_without_issuing(self):
        user = User.objects.create_user(username="saved-member", email="saved@example.test")
        profile = ensure_learner_profile(user)
        profile.certificate_name = "Member Profile Name"
        profile.save(update_fields=["certificate_name"])
        self.client.force_login(user)

        response = self.submit()
        thanks = self.client.get(self.thanks_url)
        self.assertEqual(thanks.context["certificate_preview"]["name"], "Member Profile Name")
        self.assertEqual(response.user, user)
        self.assertFalse(response.certificate_requested)
        self.assertFalse(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).exists())

    def test_guest_can_choose_signup_without_putting_an_identifier_in_the_url(self):
        response = self.submit()
        start = self.certificate_post(response, "signup")
        self.assertEqual(start.status_code, 302)
        signup = urlsplit(start["Location"])
        self.assertEqual(signup.path, reverse("account_signup"))
        self.assertEqual(parse_qs(signup.query), {"next": [self.claim_url]})
        self.assertEqual(
            self.client.session[respondents.CERTIFICATE_CLAIM_SESSION_KEY],
            {"slug": self.survey.slug, "response_id": str(response.pk)},
        )

    def test_foreign_browser_cannot_claim_by_replaying_a_submission_token(self):
        response = self.submit()
        foreign = Client()
        replay = foreign.post(self.take_url, self.answers)
        self.assertContains(replay, "Your answers are saved.")
        self.assertNotContains(replay, "Create a free account to get your certificate")
        self.assertRedirects(foreign.get(self.claim_url), self.thanks_url)
        self.assertRedirects(
            foreign.post(self.claim_url, {"response": str(response.pk), "destination": "signup"}),
            self.thanks_url,
        )
        self.assertEqual(SurveyResponse.objects.count(), 1)

    def test_existing_verified_member_can_claim_and_receives_one_certificate(self):
        response = self.submit()
        self.assertEqual(self.certificate_post(response, "login").status_code, 302)
        user = User.objects.create_user(
            username="survey-member",
            email="member@example.test",
            first_name="Sample",
            last_name="Member",
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(user)

        with self.captureOnCommitCallbacks(execute=True):
            claimed = self.client.get(self.claim_url)
        self.assertContains(claimed, "Sample Member")
        self.assertContains(claimed, "Yes, send my certificate")
        self.assertFalse(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).exists())
        response.refresh_from_db()
        self.assertEqual(response.user, user)
        self.assertTrue(response.certificate_requested)
        self.assertIsNone(response.certificate_name_confirmed_at)
        self.assertEqual(ensure_learner_profile(user).country, "Germany")
        self.client.post(
            self.claim_url,
            {"destination": "confirm_name", "previewed_name": "Stale name"},
        )
        self.assertFalse(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).exists())
        self.client.post(
            self.claim_url,
            {
                "destination": "confirm_name",
                "previewed_name": "Sample Member",
                "name": "Ignored name",
            },
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.get(self.claim_url).status_code, 200)
        response.refresh_from_db()
        self.assertIsNotNone(response.certificate_name_confirmed_at)
        self.assertEqual(response.certificate_name, "Sample Member")
        self.assertEqual(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).count(), 1)

    def test_share_page_invites_visitors_with_an_ordinary_survey_link(self):
        response = self.submit()
        tree_page = reverse("surveys:tree", args=[self.survey.slug, response.share_id])
        self.assertEqual(Client().get(tree_page).status_code, 404)
        self.certificate_post(response, "login")
        user = User.objects.create_user(
            username="sharing-member",
            email="sharing@example.test",
            first_name="Sample",
            last_name="Member",
        )
        EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
        self.client.force_login(user)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.get(self.claim_url).status_code, 200)
        self.assertEqual(Client().get(tree_page).status_code, 404)
        self.client.post(
            self.claim_url, {"destination": "confirm_name", "previewed_name": "Sample Member"}
        )
        response.refresh_from_db()
        page = Client().get(tree_page)
        self.assertNotContains(page, "Sample Member")
        self.assertNotContains(page, f"/surveys/{self.survey.slug}/certificate/")
        self.assertContains(page, "Do you want to plant a tree with us?")
        for private_page in (self.client.get(self.claim_url), self.client.get(tree_page)):
            self.assertContains(private_page, "Sample Member")
            named_pdf_url = private_page.context["certificate_download_url"]
            named_png_url = private_page.context["certificate_image_download_url"]
            self.assert_certificate_url(named_pdf_url, response)
            self.assert_certificate_url(named_png_url, response, preview=True)
            self.assertContains(private_page, named_pdf_url)
            self.assertContains(private_page, named_png_url)
            self.assertIn("no-store", private_page["Cache-Control"])
        self.assertContains(page, f'href="{self.take_url}">Take part in our survey</a>')
