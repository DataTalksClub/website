"""The tree certificate artwork: one template for the private PDF and the public sample."""

import uuid

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models.learner_profile import ensure_learner_profile
from surveys import services, tree
from surveys.models import SurveyResponse

from .test_signup_tree import DEFINITION


def _response(survey, name, *, user=None):
    return SurveyResponse.objects.create(
        version=survey.live_version,
        answers={"country": "Germany"},
        submitted_at=timezone.now(),
        submission_token=uuid.uuid4(),
        certificate_name=name,
        user=user,
        share_id=uuid.uuid4(),
    )


class CertificateDesignTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(
            slug="syn-cert", title="Synthetic Community Survey 2026-2027"
        )
        self.survey.edition = "2026-2027"
        self.survey.save()
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-cert"])

    def test_the_edition_shows_once_when_the_title_already_carries_it(self):
        sample = tree.sample_certificate_context(self.survey)
        html = tree.certificate_document_html(sample)
        self.assertEqual(sample["edition"], "")
        self.assertEqual(html.count("2026-2027"), 1)
        self.survey.title = "Synthetic Community Survey"
        sample = tree.sample_certificate_context(self.survey)
        self.assertEqual(sample["edition"], "2026-2027")
        self.assertIn(
            "Synthetic Community Survey 2026-2027.", tree.certificate_document_html(sample)
        )

    def test_wording_promises_a_planting_and_never_claims_one_happened(self):
        response = _response(self.survey, "Ada Lovelace")
        html = tree.certificate_document_html(tree.certificate_context(response))
        self.assertIn("Ada Lovelace", html)
        self.assertIn("for taking part in Synthetic Community Survey 2026-2027.", html)
        self.assertIn("will plant one tree in your name.", html)
        self.assertNotIn("certifies", html)
        self.assertNotIn("planted one", html)
        self.assertNotIn('chip-plain cert-stamp">Sample', html)

    def test_a_legacy_blank_name_leaves_no_empty_line_or_broken_sentence(self):
        response = _response(self.survey, "")
        html = tree.certificate_document_html(tree.certificate_context(response))
        self.assertNotIn("Thank you,", html)
        self.assertNotIn('<p class="cert-name', html)
        self.assertIn("Thank you for taking part in Synthetic Community Survey 2026-2027.", html)
        self.assertIn("will plant one tree.", html)
        self.assertNotIn("in your name", html)
        self.assertNotIn("None", html)

    def test_a_long_name_gets_the_smaller_size_and_is_escaped(self):
        long_name = "Dr. Przemysław Wojciechowski-Żółkiewski Fernández <b>de la Cruz</b>"
        response = _response(self.survey, long_name)
        html = tree.certificate_document_html(tree.certificate_context(response))
        self.assertIn("cert-name cert-name-long", html)
        self.assertIn("Żółkiewski", html)
        self.assertNotIn("<b>de la Cruz</b>", html)
        self.assertIn("&lt;b&gt;de la Cruz&lt;/b&gt;", html)

    def test_the_certificate_and_the_share_card_draw_the_same_tree(self):
        response = _response(self.survey, "Ada Lovelace")
        drawing = 'class="tree-canopy" d="M118 252c-48 4-74-36-50-70'
        self.assertIn(drawing, tree.certificate_document_html(tree.certificate_context(response)))
        self.assertIn(drawing, tree.document_html(tree.tree_context(response)))

    def test_the_cache_key_changes_with_the_certificate_design(self):
        response = _response(self.survey, "Ada Lovelace")
        with self.settings(BANNER_GENERATOR_URL="https://renderer.example.invalid/"):
            from unittest import mock

            with mock.patch.object(tree, "_render", return_value=b"%PDF") as render:
                tree.render_certificate(response)
        self.assertIn(f"surveys:certificate:{tree.CERTIFICATE_DESIGN}:", render.call_args.args[2])


class SamplePreviewTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-prev", title="Synthetic Community Survey")
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-prev"])

    def assertSampleOnly(self, page):
        self.assertContains(page, "Alex Morgan")
        self.assertContains(page, "cert-stamp")
        self.assertContains(page, "A sample with a made-up name.")
        self.assertContains(page, "will plant one tree in your name.")

    def test_guest_sees_the_made_up_sample_before_the_sign_in_and_questions(self):
        page = self.client.get(self.url)
        self.assertSampleOnly(page)
        body = page.content.decode()
        self.assertLess(body.index("cert-frame"), body.index("survey-account-heading"))
        self.assertLess(body.index("survey-account-heading"), body.index('name="q_country"'))
        self.assertContains(page, "Members who sign in can request their own.")
        self.assertContains(page, "You can also take the survey without an account.")

    def test_a_signed_in_form_never_shows_the_members_real_name(self):
        member = User.objects.create_user(
            username="m", email="m@example.com", first_name="Grace", last_name="Realname"
        )
        profile = ensure_learner_profile(member)
        profile.full_name = "Grace Realname"
        profile.save()
        self.client.force_login(member)
        page = self.client.get(self.url)
        self.assertSampleOnly(page)
        self.assertNotContains(page, "Realname")
        self.assertContains(page, "You can request your own at the end.")
        self.assertNotContains(page, "without an account")

    def test_the_edit_page_has_no_sample(self):
        _, edit_token = services.submit_response(
            self.survey.live_version, uuid.uuid4(), {"country": "Germany"}
        )
        page = self.client.get(reverse("surveys:edit", args=["syn-prev", edit_token]))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Alex Morgan")
        self.assertNotContains(page, 'class="cert-frame"')
