"""Signing up to fill in a survey, the newsletter box, the tree email and the tree (issue #596).

Synthetic definitions only: the 2026 questionnaire lives outside the repository.
"""

import re
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.tests.provider_fixtures import ALL_PROVIDERS, configure_site_providers
from courses.models.learner_profile import ensure_learner_profile
from surveys import respondents, services, tree
from surveys.definition import clean_submission, validate_definition
from surveys.models import SurveyResponse

from .test_country_and_preview import COUNTRY_QUESTION

PROFILE_COUNTRY = {**COUNTRY_QUESTION, "profile_field": "country"}
ACTIVITIES = {
    "id": "activities",
    "type": "multiple",
    "prompt": "Which activities have you joined?",
    "options": [
        {"value": "courses", "label": "Courses"},
        {"value": "podcasts", "label": "Podcasts"},
        {"value": "none", "label": "I haven't participated yet", "exclusive": True},
    ],
}
FEEDBACK = {"id": "feedback", "type": "long_text", "prompt": "Anything else?"}
DEFINITION = {
    "intro": "Synthetic intro.",
    "contact": {"purpose": "results_testimonial"},
    "questions": [PROFILE_COUNTRY, ACTIVITIES, FEEDBACK],
}
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
SURVEYS_DIR = Path(__file__).resolve().parents[1]


def _delivery():
    return EmailDelivery.objects.get(purpose=respondents.PURPOSE_TREE)


class DefinitionTests(TestCase):
    def test_exclusive_and_profile_field_validate(self):
        self.assertEqual(validate_definition(DEFINITION), [])
        bad = [
            {"questions": [{**FEEDBACK, "profile_field": "country"}]},
            {"questions": [{**COUNTRY_QUESTION, "profile_field": "salary"}]},
            {
                "questions": [
                    {
                        "id": "x",
                        "type": "single",
                        "prompt": "Years?",
                        "profile_field": "years_experience",
                        "options": [{"value": "lots", "label": "Lots"}],
                    }
                ]
            },
            {
                "questions": [
                    {**ACTIVITIES, "type": "single"},
                ]
            },
        ]
        for definition in bad:
            with self.subTest(definition=definition):
                self.assertNotEqual(validate_definition(definition), [])

    def test_an_exclusive_option_cannot_be_combined(self):
        definition = {"questions": [ACTIVITIES]}
        _, errors = clean_submission(definition, _post(activities=["none", "courses"]))
        self.assertIn("cannot be combined", errors["activities"])
        answers, errors = clean_submission(definition, _post(activities=["none"]))
        self.assertEqual((answers, errors), ({"activities": ["none"]}, {}))
        answers, _ = clean_submission(definition, _post(activities=["courses", "podcasts"]))
        self.assertEqual(answers, {"activities": ["courses", "podcasts"]})


def _post(**values):
    from django.http import QueryDict

    data = QueryDict(mutable=True)
    for key, value in values.items():
        data.setlist(f"q_{key}", value if isinstance(value, list) else [value])
    return data


# The "goes to your profile" hint was removed for every question and respondent.
PROFILE_HINT_COPY = (
    "Fills in this field",
    "in your profile",
    "Goes to your profile",
    "Can fill in this field",
)


@override_settings(BANNER_GENERATOR_URL="https://renderer.example.invalid/")
class FlowTestCase(TestCase):
    def assertNoProfileHint(self, page):
        text = page.content.decode() if hasattr(page, "content") else page
        for copy in PROFILE_HINT_COPY:
            self.assertNotIn(copy, text)

    def setUp(self):
        self.survey = services.create_survey(slug="syn-tree", title="Synthetic Survey")
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-tree"])

    def submit(self, **extra):
        data = {
            "q_country": "Germany",
            "q_activities": ["courses"],
            "q_feedback": "Great *community* [link](https://x.invalid)",
            "submission_token": str(uuid.uuid4()),
            **extra,
        }
        return self.client.post(self.url, data)


class SignedOutTests(FlowTestCase):
    def test_guest_sees_the_plain_country_question_without_profile_language(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="q_country"')
        self.assertContains(page, "country_combobox.js")
        self.assertNoProfileHint(page)

    def test_page_uses_the_standard_auth_choices_and_asks_no_guest_contact(self):
        cache.delete("available_providers")
        self.addCleanup(cache.delete, "available_providers")
        configure_site_providers(*ALL_PROVIDERS)

        page = self.client.get(self.url)
        self.assertTemplateUsed(page, "account/_auth_card_styles.html")
        self.assertTemplateUsed(page, "account/_social_provider_choices.html")
        self.assertContains(page, 'class="auth-choices"')
        self.assertContains(page, "Already a community member?")
        self.assertContains(page, "to keep your answers and get a tree certificate. New here?")
        for provider, name in ALL_PROVIDERS:
            self.assertContains(page, f"Continue with {name}")
            self.assertContains(page, f"/accounts/{provider}/login/?next=%2Fsurveys%2Fsyn-tree%2F")
        self.assertContains(page, 'data-exclusive="none"')
        for field in (
            "contact_email",
            "respondent_name",
            "certificate_name",
            "certificate",
            "newsletter",
        ):
            self.assertNotContains(page, f'name="{field}"')

    def test_no_email_stays_anonymous_and_still_gets_a_tree(self):
        response = self.submit(certificate_name="Ada")
        self.assertEqual(response.status_code, 200)
        saved = SurveyResponse.objects.get()
        self.assertIsNone(saved.user)
        self.assertIsNotNone(saved.share_id)
        # No certificate asked for: the name is not kept, and the public card is nameless.
        self.assertEqual((saved.respondent_name, saved.certificate_name), ("", ""))
        self.assertFalse(saved.certificate_requested)
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertContains(response, "Tree Planting Certificate")
        self.assertContains(response, f"/surveys/syn-tree/tree/{saved.share_id}/pdf/")

    def test_forged_contact_and_consent_are_ignored(self):
        page = self.submit(
            contact_email="other@example.invalid",
            certificate_name="Ada",
            newsletter="yes",
            certificate="yes",
        )
        self.assertContains(page, "Get your tree certificate")
        saved = SurveyResponse.objects.get()
        self.assertEqual(
            (saved.contact_email, saved.contact_purpose, saved.certificate_name), ("", "", "")
        )
        self.assertFalse(saved.newsletter_requested)
        self.assertFalse(saved.certificate_requested)
        self.assertFalse(EmailDelivery.objects.exists())


class LegacyConfirmationTests(FlowTestCase):
    def legacy_confirmation(self, email, **extra):
        # The response and email link predate the account-only survey.
        response, _ = services.submit_response(
            self.survey.live_version, uuid.uuid4(), {"country": "Germany"}, email, **extra
        )
        return reverse(
            "surveys:confirm", args=[self.survey.slug, respondents.confirmation_token(response)]
        )

    def test_confirm_page_get_changes_nothing_post_creates_the_account(self):
        path = self.legacy_confirmation(
            "new@example.com",
            newsletter_requested=True,
            certificate_requested=True,
            certificate_name="Ada Lovelace",
        )
        page = self.client.get(path)
        self.assertContains(page, "Confirm my email")
        self.assertNotContains(page, path.rstrip("/").rsplit("/", 1)[1])
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

        done = self.client.post(path)
        self.assertContains(done, "Your free DataTalks.Club account is ready")
        user = User.objects.get(email="new@example.com")
        self.assertFalse(user.has_usable_password())
        self.assertEqual(user.first_name, "Ada")
        self.assertTrue(EmailAddress.objects.get(user=user).verified)
        self.assertEqual(user.learner_profile.country, "Germany")
        self.assertTrue(user.newsletter_subscribed)
        self.assertEqual(user.newsletter_consent_source, respondents.SURVEY_CONSENT_SOURCE)
        saved = SurveyResponse.objects.get()
        self.assertEqual(saved.user, user)
        self.assertIsNotNone(saved.confirmed_at)
        self.assertEqual(int(self.client.session["_auth_user_id"]), user.pk)
        # A second click is harmless.
        again = self.client.post(path)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(User.objects.filter(email="new@example.com").count(), 1)

    def test_confirm_links_an_existing_account_without_signing_in_or_overwriting(self):
        member = User.objects.create_user(
            username="m", email="member@example.com", newsletter_subscribed=True
        )
        profile = ensure_learner_profile(member)
        profile.country = "France"
        profile.save()
        path = self.legacy_confirmation("member@example.com", newsletter_requested=True)
        done = self.client.post(path)
        self.assertContains(done, "linked to your DataTalks.Club account")
        member.refresh_from_db()
        self.assertEqual(member.learner_profile.country, "France")
        self.assertEqual(SurveyResponse.objects.get().user, member)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(EmailAddress.objects.get(user=member).verified)

    def test_a_forged_or_tampered_link_is_404(self):
        path = self.legacy_confirmation("new@example.com")
        self.assertEqual(self.client.get(path[:-4] + "xyz/").status_code, 404)
        other = reverse("surveys:confirm", args=["syn-tree", "not-a-token"])
        self.assertEqual(self.client.post(other).status_code, 404)


class GuestContinuationTests(FlowTestCase):
    PASSWORD = "a-sufficiently-long-survey-password-1"

    def begin(self):
        thanks = self.submit()
        response = SurveyResponse.objects.latest("submitted_at")
        path = reverse("surveys:continue", args=[self.survey.slug, response.share_id])
        self.assertContains(thanks, thanks.context["sign_in_url"])
        self.assertContains(thanks, thanks.context["sign_up_url"])
        return thanks, response, path

    def test_password_sign_in_and_explicit_certificate_attach_once(self):
        member = User.objects.create_user(
            username="survey-member",
            email="survey-member@example.invalid",
            password=self.PASSWORD,
        )
        profile = ensure_learner_profile(member)
        profile.certificate_name = "Augusta Ada King"
        profile.save()
        EmailAddress.objects.create(user=member, email=member.email, primary=True, verified=True)

        thanks, response, path = self.begin()
        page = self.client.post(
            thanks.context["sign_in_url"],
            {"login": member.email, "password": self.PASSWORD, "next": path},
            follow=True,
        )
        self.assertContains(page, "Save to my account")
        self.assertContains(page, member.email)
        certificate = re.search(r'<input[^>]*name="certificate"[^>]*>', page.content.decode())
        self.assertIsNotNone(certificate)
        self.assertNotIn("checked", certificate[0])
        response.refresh_from_db()
        self.assertIsNone(response.user_id)
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertEqual(self.client.post(path, {"account": member.pk + 1}).status_code, 404)

        payload = {
            "account": member.pk,
            "certificate": "yes",
            "contact_email": "bad@example.invalid",
        }
        done = self.client.post(path, payload, follow=True)
        self.assertContains(done, "Your answers are saved to your DataTalks.Club account.")
        self.assertContains(done, "We’ll email your tree certificate")
        self.assertEqual(self.client.post(path, payload).status_code, 302)
        response.refresh_from_db()
        self.assertEqual(response.user, member)
        self.assertEqual(response.contact_email, "")
        self.assertEqual(response.certificate_name, profile.certificate_name)
        self.assertFalse(response.newsletter_requested)
        self.assertEqual(SurveyResponse.objects.count(), 1)
        self.assertEqual(_delivery().recipient_email, member.email)
        self.assertEqual(
            urlsplit(_delivery().context_data["edit_url"]).path,
            reverse("surveys:edit-account-response", args=[self.survey.slug, response.share_id]),
        )
        self.assertEqual(_delivery().context_data["confirm_url"], "")
        profile.refresh_from_db()
        self.assertEqual(profile.country, "Germany")

        edit_url = urlsplit(thanks.context["edit_url"]).path
        self.assertContains(self.client.get(edit_url), "Save changes")
        edited = self.client.post(edit_url, {"q_country": "France", "q_activities": ["courses"]})
        self.assertContains(edited, "Your changes were saved.")
        response.refresh_from_db()
        self.assertEqual(response.answers["country"], "France")
        self.assertEqual(response.user, member)

    def test_password_signup_returns_to_the_original_response(self):
        thanks, response, path = self.begin()
        signup = self.client.post(
            thanks.context["sign_up_url"],
            {
                "email": "survey-new@example.invalid",
                "password1": self.PASSWORD,
                "password2": self.PASSWORD,
                "next": path,
            },
        )
        self.assertEqual(signup.status_code, 302)
        verify = urlsplit(
            EmailDelivery.objects.get(purpose="account-verify-email").context_data["verify_url"]
        )
        confirmation = self.client.get(verify.path + ("?" + verify.query if verify.query else ""))
        self.assertContains(confirmation, "Confirm my email")
        welcome = self.client.post(verify.path, follow=True)
        self.assertTemplateUsed(welcome, "account/welcome.html")
        self.assertEqual(welcome.context["next_url"], path)
        page = self.client.post(
            reverse("account_welcome"),
            {
                "next": welcome.context["next_url"],
                "onboarding": "1",
                "certificate_name": "Nia Newcomer",
                "country": "France",
                "registration_role": "data_analyst",
                "newsletter": "on",
            },
            follow=True,
        )
        self.assertContains(page, "Save to my account")
        user = User.objects.get(email="survey-new@example.invalid")
        self.assertEqual(self.client.post(path, {"account": user.pk}).status_code, 302)
        response.refresh_from_db()
        self.assertEqual(response.user, user)
        self.assertFalse(response.certificate_requested)
        self.assertEqual(SurveyResponse.objects.count(), 1)
        self.assertFalse(EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE).exists())

    def test_scope_and_expiry_and_replay_from_another_account(self):
        _, response, path = self.begin()
        _, other_response, other_path = self.begin()
        user = User.objects.create_user(username="survey-owner", email="owner@example.invalid")
        outsider = User.objects.create_user(
            username="survey-outsider", email="other@example.invalid"
        )

        self.assertEqual(self.client.post(path, {"account": user.pk}).status_code, 404)
        elsewhere = Client()
        elsewhere.force_login(outsider)
        self.assertEqual(elsewhere.get(path).status_code, 404)
        self.assertEqual(
            elsewhere.post(path, {"account": outsider.pk, "certificate": "yes"}).status_code, 404
        )
        self.client.force_login(user)
        wrong_token = reverse("surveys:continue", args=[self.survey.slug, uuid.uuid4()])
        self.assertEqual(self.client.get(wrong_token).status_code, 404)
        self.assertEqual(self.client.get(path.replace("syn-tree", "wrong-survey")).status_code, 404)
        self.assertEqual(self.client.post(path, {"account": user.pk}).status_code, 302)
        response.refresh_from_db()
        other_response.refresh_from_db()
        self.assertEqual(response.user, user)
        self.assertIsNone(other_response.user_id)

        # Even with stale browser capability state, the row can only be attached once.
        from surveys.views import CONTINUATION_MAX_AGE, CONTINUATION_SESSION_KEY

        session = elsewhere.session
        session[CONTINUATION_SESSION_KEY] = [str(response.share_id)]
        session.save()
        self.assertEqual(elsewhere.post(path, {"account": outsider.pk}).status_code, 404)
        SurveyResponse.objects.filter(pk=other_response.pk).update(
            submitted_at=timezone.now() - CONTINUATION_MAX_AGE * 2,
        )
        self.assertEqual(self.client.get(other_path).status_code, 404)
        self.assertFalse(EmailDelivery.objects.exists())


class SignedInTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.member = User.objects.create_user(
            username="s", email="s@example.com", first_name="Sam"
        )
        self.client.force_login(self.member)

    def test_profile_country_is_silently_skipped_and_is_recorded(self):
        profile = ensure_learner_profile(self.member)
        profile.country = "Spain"
        profile.save()
        response = self.client.get(self.url)
        page = response.content.decode()
        self.assertNoProfileHint(response)
        self.assertNotIn('name="q_country"', page)
        # Nothing on the page lists what the profile holds.
        self.assertNotIn("From your profile", page)
        self.assertNotIn('id="survey-known"', page)
        self.assertNotIn("Spain", page)
        self.assertNotIn("country_combobox.js", page)
        # A hand-crafted different country never replaces the profile's.
        self.client.post(
            self.url,
            {
                "q_country": "France",
                "q_activities": ["courses"],
                "submission_token": str(uuid.uuid4()),
            },
        )
        saved = SurveyResponse.objects.get()
        self.assertEqual(saved.answers["country"], "Spain")
        self.assertEqual(saved.user, self.member)
        profile.refresh_from_db()
        self.assertEqual(profile.country, "Spain")

    def test_missing_country_is_asked_with_the_shared_dropdown_and_saved(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="q_country"')
        self.assertContains(page, "country_combobox.js")
        self.assertContains(page, "data-country-combobox-panel")
        self.assertNotContains(page, "From your profile")
        self.assertNoProfileHint(page)
        self.submit(q_country="Portugal")
        self.assertEqual(SurveyResponse.objects.get().answers["country"], "Portugal")
        self.member.refresh_from_db()
        self.assertEqual(self.member.learner_profile.country, "Portugal")

    def test_a_listed_country_spelled_differently_is_recorded_in_the_list_spelling(self):
        profile = ensure_learner_profile(self.member)
        profile.country = "  spain "
        profile.save()
        self.assertNotContains(self.client.get(self.url), 'name="q_country"')
        self.client.post(
            self.url, {"q_activities": ["courses"], "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(SurveyResponse.objects.get().answers["country"], "Spain")
        profile.refresh_from_db()
        self.assertEqual(profile.country, "  spain ")

    def test_an_older_unlisted_profile_country_is_hidden_and_never_blocks_or_overwrites(self):
        survey = services.create_survey(slug="syn-required", title="Required country")
        services.save_draft(
            survey, {"questions": [{**PROFILE_COUNTRY, "required": True}, ACTIVITIES]}
        )
        services.publish(survey)
        url = reverse("surveys:take", args=["syn-required"])
        profile = ensure_learner_profile(self.member)
        profile.country = "Atlantis"
        profile.save()
        page = self.client.get(url).content.decode()
        self.assertNotIn('name="q_country"', page)
        self.assertNotIn("Atlantis", page)
        self.assertNotIn("From your profile", page)
        posted = self.client.post(
            url,
            {
                "q_country": "Portugal",
                "q_activities": ["courses"],
                "submission_token": str(uuid.uuid4()),
            },
        )
        self.assertEqual(posted.status_code, 200)
        self.assertNotContains(posted, "Check the highlighted questions")
        saved = SurveyResponse.objects.get()
        self.assertNotIn("country", saved.answers)
        self.assertEqual(saved.answers["activities"], ["courses"])
        profile.refresh_from_db()
        self.assertEqual(profile.country, "Atlantis")

    def test_blank_profile_is_filled_and_no_email_without_the_certificate_box(self):
        self.submit(respondent_name="Sam")
        self.member.refresh_from_db()
        self.assertEqual(self.member.learner_profile.country, "Germany")
        self.assertFalse(EmailDelivery.objects.exists())
        saved = SurveyResponse.objects.get()
        self.assertEqual((saved.respondent_name, saved.certificate_name), ("", ""))

    def test_undecided_member_sees_the_box_and_a_tick_stays_pending(self):
        self.assertContains(self.client.get(self.url), 'name="newsletter"')
        self.submit(newsletter="yes")
        self.member.refresh_from_db()
        self.assertFalse(self.member.newsletter_subscribed)
        self.assertIsNotNone(self.member.newsletter_confirmation_sent_at)
        confirm_url = urlsplit(_delivery().context_data["confirm_url"])
        self.assertIn("/newsletter", confirm_url.path)
        # Only the one tree email: no separate newsletter-confirm message.
        self.assertEqual(EmailDelivery.objects.count(), 1)
        self.client.get(f"{confirm_url.path}?{confirm_url.query}")
        self.member.refresh_from_db()
        self.assertTrue(self.member.newsletter_subscribed)

    def test_subscriber_is_not_asked(self):
        self.member.newsletter_subscribed = True
        self.member.save()
        self.assertNotContains(self.client.get(self.url), 'name="newsletter"')


class TreeTests(FlowTestCase):
    def setUp(self):
        super().setUp()
        self.submit()
        # A response from before the certificate box: the first name its
        # respondent typed "to be shown on the tree picture" stays on its card.
        SurveyResponse.objects.update(respondent_name="Ada")
        self.saved = SurveyResponse.objects.get()

    def test_tree_page_shows_the_card_and_one_survey_cta(self):
        page = self.client.get(reverse("surveys:tree", args=["syn-tree", self.saved.share_id]))
        self.assertContains(page, "Tree Planting Certificate")
        self.assertContains(page, '<p class="cert-name">Ada</p>')
        self.assertContains(page, self.saved.submitted_at.strftime("%-d %B %Y"))
        self.assertContains(page, "DataTalks.Club will plant a tree for this survey response.")
        self.assertNotContains(page, ">+1<")
        self.assertNotContains(page, "Synthetic Survey")
        image_url = f"{tree.site_url()}/surveys/syn-tree/tree/{self.saved.share_id}/png/"
        self.assertContains(page, f'<meta property="og:image" content="{image_url}">', count=1)
        self.assertContains(page, f'<meta name="twitter:image" content="{image_url}">', count=1)
        self.assertContains(page, '<meta property="og:image" ', count=1)
        self.assertEqual(page.content.decode().count("Take the survey</a>"), 1)
        missing = reverse("surveys:tree", args=["syn-tree", uuid.uuid4()])
        self.assertEqual(self.client.get(missing).status_code, 404)

    def test_files_are_rendered_by_the_banner_generator_from_the_site_document(self):
        with mock.patch("core.banner_generator._post", return_value=PNG) as post:
            file = self.client.get(
                reverse("surveys:tree-file", args=["syn-tree", self.saved.share_id, "png"])
            )
        self.assertEqual(file.status_code, 200)
        self.assertEqual(file["Content-Type"], "image/png")
        self.assertEqual(file["Cross-Origin-Resource-Policy"], "cross-origin")
        payload = post.call_args.args[0]
        self.assertEqual((payload["width"], payload["height"]), (800, 420))
        self.assertEqual(payload["image"], {"device_scale_factor": 1.5})
        self.assertIn("Ada", payload["html"])
        self.assertNotIn("${", payload["html"])

    def test_the_square_uses_a_square_canvas_and_the_new_art(self):
        with mock.patch("core.banner_generator._post", return_value=PNG) as post:
            self.client.get(
                reverse("surveys:tree-file", args=["syn-tree", self.saved.share_id, "square"])
            )
        payload = post.call_args.args[0]
        self.assertEqual((payload["width"], payload["height"]), (600, 600))
        self.assertEqual(payload["image"], {"device_scale_factor": 1.8})
        self.assertIn('src="data:image/svg+xml;base64,', payload["html"])
        self.assertNotIn(">+1<", payload["html"])

    def test_renderer_failure_is_a_503_not_an_error_page(self):
        from core.banner_generator import BannerGeneratorError

        with mock.patch(
            "core.banner_generator._post", side_effect=BannerGeneratorError("renderer_error", "x")
        ):
            file = self.client.get(
                reverse("surveys:tree-file", args=["syn-tree", self.saved.share_id, "pdf"])
            )
        self.assertEqual(file.status_code, 503)
        unknown = reverse("surveys:tree-file", args=["syn-tree", self.saved.share_id, "gif"])
        self.assertEqual(self.client.get(unknown).status_code, 404)

    def test_the_document_loads_nothing_external(self):
        # The design system's own @font-face (a /static/ or relative ../fonts/
        # URL) is superseded by the inlined face and blocked by the renderer anyway.
        html = (
            tree.document_html(tree.tree_context(self.saved))
            .replace("/static/core/fonts/quicksand-latin-var.woff2", "data:superseded")
            .replace("../fonts/quicksand-latin-var.woff2", "data:superseded")
        )
        self.assertIn("data:font/woff2;base64,", html)
        for reference in re.findall(r'(?:src|href)="([^"]+)"|url\("?([^")]+)', html):
            target = next(r for r in reference if r)
            with self.subTest(target=target[:40]):
                self.assertTrue(
                    target.startswith(("data:", "#")) or "/surveys/syn-tree/" in target,
                    target[:80],
                )
        self.assertIn('src="data:image/svg+xml;base64,', html)

    def test_card_markup_and_styles_carry_no_raw_colours(self):
        for name in ("_certificate.html", "_certificate_styles.html", "tree_document.html"):
            text = (SURVEYS_DIR / "templates" / "surveys" / name).read_text()
            with self.subTest(template=name):
                self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", text))
