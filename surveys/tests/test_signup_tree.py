"""Signing up to fill in a survey, the newsletter box, the tree email and the tree (issue #596).

Synthetic definitions only: the 2026 questionnaire lives outside the repository.
"""

import re
import uuid
from pathlib import Path
from unittest import mock

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import User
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


@override_settings(BANNER_GENERATOR_URL="https://renderer.example.invalid/")
class FlowTestCase(TestCase):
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
    def test_page_offers_sign_in_email_and_newsletter(self):
        body = self.client.get(self.url).content.decode()
        self.assertIn("Save your answers to your profile", body)
        self.assertIn('name="contact_email"', body)
        self.assertIn('name="newsletter"', body)
        self.assertIn("Goes to your profile too, if you sign in or confirm your email.", body)
        self.assertIn('data-exclusive="none"', body)
        self.assertNotIn('name="newsletter" value="yes" checked', body)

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
        self.assertContains(response, "I planted one tree together with")
        self.assertContains(response, f"/surveys/syn-tree/tree/{saved.share_id}/pdf/")

    def test_email_sends_one_tree_email_and_creates_nothing_until_confirmed(self):
        response = self.submit(contact_email="New@Example.com", newsletter="yes")
        self.assertContains(response, "Check your inbox")
        saved = SurveyResponse.objects.get()
        self.assertEqual(saved.contact_email, "new@example.com")
        self.assertEqual(saved.contact_purpose, "results_testimonial")
        self.assertTrue(saved.newsletter_requested)
        self.assertIsNone(saved.user)
        self.assertFalse(User.objects.filter(email="new@example.com").exists())
        delivery = _delivery()
        self.assertEqual(delivery.recipient_email, "new@example.com")
        context = delivery.context_data
        self.assertIn("/surveys/syn-tree/confirm/", context["confirm_url"])
        self.assertIn("newsletter", context["confirm_note"])
        self.assertIn("your country", context["confirm_note"])
        self.assertTrue(context["tree_image_url"].endswith(f"/tree/{saved.share_id}/png/"))
        # No copy of the answers is promised or sent; no certificate was asked for.
        self.assertNotIn("answers_summary", context)
        self.assertEqual(context["certificate_url"], "")

    def test_confirm_page_get_changes_nothing_post_creates_the_account(self):
        self.submit(
            contact_email="new@example.com",
            newsletter="yes",
            certificate="yes",
            certificate_name="Ada Lovelace",
        )
        path = _confirm_path(_delivery().context_data["confirm_url"])
        page = self.client.get(path)
        self.assertContains(page, "Confirm my email")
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
        self.submit(contact_email="member@example.com", newsletter="yes")
        path = _confirm_path(_delivery().context_data["confirm_url"])
        done = self.client.post(path)
        self.assertContains(done, "linked to your DataTalks.Club account")
        member.refresh_from_db()
        self.assertEqual(member.learner_profile.country, "France")
        self.assertEqual(SurveyResponse.objects.get().user, member)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertTrue(EmailAddress.objects.get(user=member).verified)

    def test_a_forged_or_tampered_link_is_404(self):
        self.submit(contact_email="new@example.com")
        path = _confirm_path(_delivery().context_data["confirm_url"])
        self.assertEqual(self.client.get(path[:-4] + "xyz/").status_code, 404)
        other = reverse("surveys:confirm", args=["syn-tree", "not-a-token"])
        self.assertEqual(self.client.post(other).status_code, 404)


def _confirm_path(url):
    return "/" + url.split("://", 1)[1].split("/", 1)[1]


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
        page = self.client.get(self.url).content.decode()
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
        self.assertIn("/newsletter", _delivery().context_data["confirm_url"])
        # Only the one tree email: no separate newsletter-confirm message.
        self.assertEqual(EmailDelivery.objects.count(), 1)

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
        self.assertContains(page, "Ada planted a tree")
        self.assertContains(page, "Plant one too: fill in the survey")
        og_image = f'content="{tree.site_url()}/surveys/syn-tree/tree/{self.saved.share_id}/png/"'
        self.assertContains(page, og_image)
        self.assertEqual(page.content.decode().count("Plant one too: fill in the survey</a>"), 1)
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
        self.assertNotIn("<img", html)

    def test_card_markup_and_styles_carry_no_raw_colours(self):
        for name in ("_tree_card.html", "_tree_card_styles.html", "tree_document.html"):
            text = (SURVEYS_DIR / "templates" / "surveys" / name).read_text()
            with self.subTest(template=name):
                self.assertIsNone(re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsla?\(", text))
