"""The opt-in tree certificate, the signed-in end of the survey, and old links.

Synthetic definitions and example.invalid addresses only; no real mail is sent
(the durable delivery row is inspected, the renderer is mocked).
"""

import re
import uuid
from unittest import mock

from community_base.mail.models import EmailDelivery
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.navigation import login_url_for_path
from accounts.tests.test_signin_phases import count_round_trips
from course_management.package_mail import mail_idempotency_key
from courses.models.learner_profile import ensure_learner_profile
from surveys import respondents, services
from surveys.models import SurveyResponse

PDF = b"%PDF-1.7 synthetic"
WANT_MORE_OPTIONS = [
    {"value": "courses", "label": "Courses"},
    {"value": "podcasts", "label": "Podcasts"},
    {"value": "other", "label": "Other", "specify": True},
]
WANT_MORE = {
    "id": "want_more",
    "type": "multiple",
    "prompt": "What would you like more of? (Choose up to two)",
    "max_choices": 2,
    "options": WANT_MORE_OPTIONS,
}
TOOLS = {
    "id": "tools",
    "type": "multiple",
    "prompt": "Which tools?",
    "max_choices": 2,
    "options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}],
}
DEFINITION = {
    "contact": {"purpose": "results_testimonial"},
    "questions": [WANT_MORE, TOOLS],
}


def _path(url):
    return "/" + url.split("://", 1)[1].split("/", 1)[1]


def _edit_path(thanks):
    found = re.search(r"https?://[^<\s\"]+/edit/[^<\s\"]+", thanks.content.decode())
    assert found is not None
    return _path(found[0])


def _tree_section(page):
    """The end of the form: from "Your tree" to the submit button (not the site masthead)."""
    body = page.content.decode()
    return body[body.index("Your tree</h2>") : body.index('type="submit"')]


def _deliveries():
    return EmailDelivery.objects.filter(purpose=respondents.PURPOSE_TREE)


@override_settings(BANNER_GENERATOR_URL="https://renderer.example.invalid/")
class CertificateTestCase(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-cert", title="Synthetic Survey")
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-cert"])

    def submit(self, token=None, **extra):
        data = {
            "q_want_more": ["courses", "other"],
            "q_want_more_specify": "Meetups",
            "submission_token": token or str(uuid.uuid4()),
            **extra,
        }
        return self.client.post(self.url, data)

    def member(self, **fields):
        user = User.objects.create_user(username="member", email="member@example.invalid", **fields)
        self.client.force_login(user)
        return user

    def certificate_pdf(self):
        url = _deliveries().get().context_data["certificate_url"]
        with mock.patch("core.banner_generator._post", return_value=PDF) as post:
            file = self.client.get(_path(url))
        return file, post


class QuestionTests(CertificateTestCase):
    def test_other_write_in_counts_once_against_the_two_choice_limit(self):
        self.submit()
        saved = SurveyResponse.objects.get()
        self.assertEqual(saved.answers["want_more"], ["courses", "other"])
        self.assertEqual(saved.answers["want_more.specify"], "Meetups")
        too_many = self.client.post(
            self.url,
            {
                "q_want_more": ["courses", "podcasts", "other"],
                "submission_token": str(uuid.uuid4()),
            },
        )
        self.assertContains(too_many, "Choose at most 2.", status_code=400)

    def test_the_limit_is_said_once(self):
        page = self.client.get(self.url).content.decode()
        # The prompt already says it, so no second "Choose up to 2." under it ...
        want_more = page[page.index("What would you like more of") : page.index("Which tools?")]
        self.assertNotIn("Choose up to 2.", want_more)
        # ... while a prompt that does not say it keeps the hint.
        self.assertIn("Choose up to 2.", page[page.index("Which tools?") :])


class SignedInTests(CertificateTestCase):
    def test_page_asks_no_name_or_address_and_the_box_is_unticked(self):
        user = self.member(first_name="Ada", last_name="Lovelace")
        page = self.client.get(self.url)
        body = page.content.decode()
        self.assertNotIn('name="contact_email"', body)
        self.assertNotIn('name="certificate_name"', body)
        self.assertNotIn('name="respondent_name"', body)
        self.assertNotIn("Used only for this purpose", body)
        self.assertNotIn("with a copy of your answers", body)
        self.assertIn("For every response we plant one tree.", body)
        box = re.search(r'<input[^>]*name="certificate"[^>]*>', body)
        assert box is not None
        self.assertIn('value="yes"', box[0])
        self.assertNotIn("checked", box[0])
        # Nothing the account already holds is printed back.
        section = _tree_section(page)
        self.assertNotIn("Lovelace", section)
        self.assertNotIn(user.email, section)
        self.assertNotIn('id="certificate-hint"', section)
        self.assertEqual(body.count('type="submit"'), 1)

    def test_profile_full_name_wins_over_the_account_name(self):
        user = self.member(first_name="Ada", last_name="Lovelace")
        profile = ensure_learner_profile(user)
        profile.certificate_name = "Augusta Ada King"
        profile.save()
        self.assertEqual(respondents.profile_full_name(user), "Augusta Ada King")

    def test_no_box_no_email_and_no_name_kept(self):
        self.member(first_name="Ada", last_name="Lovelace")
        self.submit()
        saved = SurveyResponse.objects.get()
        self.assertFalse(saved.certificate_requested)
        self.assertEqual((saved.certificate_name, saved.respondent_name), ("", ""))
        self.assertFalse(_deliveries().exists())

    def test_ticked_box_sends_one_email_with_a_named_pdf_to_the_account(self):
        user = self.member(first_name="Ada", last_name="Lovelace")
        token = str(uuid.uuid4())
        thanks = self.submit(token=token, certificate="yes", certificate_name="Mallory")
        self.assertContains(thanks, "We’ll email your tree certificate to your account address.")
        # A double submit stores nothing new and sends nothing new.
        self.submit(token=token, certificate="yes")
        saved = SurveyResponse.objects.get()
        self.assertTrue(saved.certificate_requested)
        # The form cannot name the certificate for a signed-in respondent.
        self.assertEqual(saved.certificate_name, "Ada Lovelace")
        self.assertEqual(saved.respondent_name, "")
        delivery = _deliveries().get()
        self.assertEqual(delivery.recipient_email, user.email)
        self.assertEqual(
            _path(delivery.context_data["tree_image_url"]),
            reverse("surveys:tree-file", args=["syn-cert", saved.share_id, "png"]),
        )
        self.assertEqual(
            _path(delivery.context_data["edit_url"]),
            reverse("surveys:edit-account-response", args=["syn-cert", saved.share_id]),
        )

        file, post = self.certificate_pdf()
        self.assertEqual(file.status_code, 200)
        self.assertEqual(file["Content-Type"], "application/pdf")
        self.assertIn("attachment;", file["Content-Disposition"])
        self.assertIn("noindex", file["X-Robots-Tag"])
        self.assertEqual(file.content, PDF)
        payload = post.call_args.args[0]
        self.assertEqual(payload["format"] if "format" in payload else "pdf", "pdf")
        self.assertIn("Ada Lovelace", payload["html"])

        page_path = reverse("surveys:tree", args=["syn-cert", saved.share_id])
        owner_page = self.client.get(page_path)
        self.assertContains(owner_page, "Ada Lovelace")
        self.assertIn("no-store", owner_page["Cache-Control"])

        # Public versions still use only the name explicitly opted into for sharing.
        self.client.logout()
        public = self.client.get(page_path)
        self.assertNotContains(public, "Lovelace")
        self.assertContains(public, "Tree Planting Certificate")
        self.assertContains(public, "Community member")
        self.assertContains(public, "DataTalks.Club will plant a tree for this survey response.")
        with mock.patch("core.banner_generator._post", return_value=PDF) as share:
            self.client.get(reverse("surveys:tree-file", args=["syn-cert", saved.share_id, "pdf"]))
        self.assertNotIn("Lovelace", share.call_args.args[0]["html"])

    def test_emailed_edit_link_requires_the_response_owner(self):
        owner = self.member()
        self.submit(certificate="yes")
        path = _path(_deliveries().get().context_data["edit_url"])

        self.client.logout()
        self.assertRedirects(
            self.client.get(path), login_url_for_path(path), fetch_redirect_response=False
        )
        self.assertRedirects(
            self.client.post(path, {"q_want_more": ["podcasts"]}),
            login_url_for_path(path),
            fetch_redirect_response=False,
        )

        other = User.objects.create_user(username="other", email="other@example.invalid")
        self.client.force_login(other)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post(path, {"q_want_more": ["podcasts"]}).status_code, 404)

        self.client.force_login(owner)
        self.assertContains(self.client.get(path), "Save changes")
        saved = self.client.post(path, {"q_want_more": ["podcasts"]})
        self.assertContains(saved, "Your changes were saved.")
        self.assertEqual(SurveyResponse.objects.get().answers["want_more"], ["podcasts"])
        self.assertEqual(_deliveries().count(), 1)

    def test_no_name_on_the_profile_links_to_settings_and_sends_unnamed(self):
        self.member()
        page = self.client.get(self.url)
        self.assertContains(page, "Add your full name in your account settings")
        self.assertContains(page, reverse("account_settings"))
        self.assertNotIn("member@example.invalid", _tree_section(page))
        self.submit(certificate="yes")
        saved = SurveyResponse.objects.get()
        self.assertEqual(saved.certificate_name, "")
        self.assertTrue(_deliveries().get().context_data["certificate_url"])

    def test_an_account_without_an_address_is_not_offered_the_certificate(self):
        user = User.objects.create_user(username="noaddress", email="", first_name="Ada")
        self.client.force_login(user)
        page = self.client.get(self.url)
        self.assertNotContains(page, 'name="certificate"')
        self.assertNotRegex(page.content.decode(), r'name="certificate"\s')
        self.assertContains(page, "add an email address in your account settings")
        self.assertNotContains(page, 'name="newsletter"')
        thanks = self.submit(certificate="yes", newsletter="yes")
        self.assertNotContains(thanks, "We’ll email your tree certificate")
        saved = SurveyResponse.objects.get()
        self.assertFalse(saved.certificate_requested)
        self.assertFalse(saved.newsletter_requested)
        self.assertEqual(saved.certificate_name, "")
        self.assertFalse(_deliveries().exists())


class SignedOutTests(CertificateTestCase):
    def test_guest_can_still_submit_anonymously(self):
        response = self.submit()
        self.assertEqual(response.status_code, 200)
        saved = SurveyResponse.objects.get()
        self.assertIsNone(saved.user)
        self.assertEqual(saved.contact_email, "")
        self.assertFalse(_deliveries().exists())

    def test_named_png_uses_the_private_certificate_and_its_own_cache_entry(self):
        self.member(first_name="Ada", last_name="Lovelace")
        self.submit(certificate="yes")
        delivery = _deliveries().get()
        png_path = _path(delivery.context_data["certificate_image_url"])
        pdf_path = _path(delivery.context_data["certificate_url"])
        png = b"\x89PNG\r\n\x1a\nsynthetic"
        self.client.logout()  # Mail image proxies never have the website's session cookie.

        with mock.patch("core.banner_generator._post", side_effect=[PDF, png]) as post:
            self.assertEqual(self.client.get(pdf_path).content, PDF)
            image = self.client.get(png_path)
            self.assertEqual(self.client.get(png_path).content, png)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(post.call_args.args[0]["format"], "png")
        self.assertIn("Ada Lovelace", post.call_args.args[0]["html"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.content, png)
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertIn("inline;", image["Content-Disposition"])
        self.assertIn("no-store", image["Cache-Control"])
        self.assertIn("noindex", image["X-Robots-Tag"])
        self.assertEqual(image["Cross-Origin-Resource-Policy"], "cross-origin")

    def test_certificate_links_cannot_be_forged_or_reused_elsewhere(self):
        self.member(first_name="Ada")
        self.submit(certificate="yes")
        path = _path(_deliveries().get().context_data["certificate_url"])
        token = path.rstrip("/").rsplit("/", 1)[1]
        self.assertEqual(self.client.get(path[:-4] + "xyz").status_code, 404)
        other = services.create_survey(slug="syn-other", title="Other")
        services.save_draft(other, DEFINITION)
        services.publish(other)
        self.assertEqual(
            self.client.get(reverse("surveys:certificate", args=["syn-other", token])).status_code,
            404,
        )
        # A response that did not ask for one has no certificate, even with a valid signature.
        SurveyResponse.objects.update(certificate_requested=False)
        self.assertEqual(self.client.get(path).status_code, 404)
        for slug, variant in (("syn-cert", "forged"), ("syn-other", token), ("syn-cert", token)):
            with self.subTest(slug=slug, variant=variant):
                preview = reverse("surveys:certificate-preview", args=[slug, variant])
                self.assertEqual(self.client.get(preview).status_code, 404)


class OldLinkTests(CertificateTestCase):
    def test_an_earlier_version_edit_link_keeps_its_definition(self):
        thanks = self.submit()
        edit_path = _edit_path(thanks)
        # A new version drops an option the earlier response used.
        services.save_draft(
            self.survey,
            {
                **DEFINITION,
                "questions": [{**WANT_MORE, "options": WANT_MORE_OPTIONS[1:]}, TOOLS],
            },
        )
        services.publish(self.survey)
        page = self.client.get(edit_path)
        self.assertContains(page, 'value="courses"')
        saved = self.client.post(edit_path, {"q_want_more": ["courses"], "q_tools": ["a"]})
        self.assertContains(saved, "Your changes were saved.")
        response = SurveyResponse.objects.get()
        self.assertEqual(response.version.number, 1)
        self.assertEqual(response.answers["want_more"], ["courses"])
        stats = services.aggregate(self.survey)
        self.assertEqual(stats["total"], 1)
        self.assertEqual(stats["per_version"], [(1, 1)])

    def test_a_signed_in_response_edit_neither_shows_nor_takes_an_address(self):
        user = self.member(first_name="Ada")
        thanks = self.submit()
        edit_path = _edit_path(thanks)
        page = self.client.get(edit_path)
        self.assertNotContains(page, 'name="contact_email"')
        self.client.post(
            edit_path, {"q_want_more": ["podcasts"], "contact_email": "x@example.invalid"}
        )
        response = SurveyResponse.objects.get()
        self.assertEqual(response.contact_email, user.email)
        self.assertEqual(response.answers["want_more"], ["podcasts"])


class QueuePendingCertificatesTests(TransactionTestCase):
    """The queue's round-trip shape: no transaction while nothing waits.

    Every address verification and account creation calls
    ``queue_pending_certificates``; the overwhelming answer is "nothing
    pending".  That answer must cost one unlocked read -- no ``BEGIN``/``COMMIT``
    pair around it -- while a waiting response still queues through the
    locked pass (transactions.py owns the confirmed-address flow this rides).
    """

    def _verified_member(self, email: str) -> User:
        from allauth.account.models import EmailAddress

        user = User.objects.create_user(username=email.split("@")[0], email=email, password="x")
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
        return user

    def _named_response(self, user: User) -> SurveyResponse:
        from surveys.models import Survey, SurveyVersion

        survey = Survey.objects.create(
            slug="queue-cert", title="Queue Survey", account_after_submit=True
        )
        version = SurveyVersion.objects.create(survey=survey, number=1, definition={})
        return SurveyResponse.objects.create(
            version=version,
            user=user,
            submission_token=str(uuid.uuid4()),
            share_id=uuid.uuid4(),
            submitted_at=timezone.now(),
            certificate_requested=True,
            certificate_name="Ada Lovelace",
            certificate_name_confirmed_at=timezone.now(),
        )

    @staticmethod
    def _seen(trips) -> str:
        return "\n".join(f"commit={trips.commits} {sql[:120]}" for sql in trips.statements)

    def test_empty_queue_opens_no_transaction(self) -> None:
        user = self._verified_member("queue-empty@example.invalid")
        with count_round_trips() as trips:
            respondents.queue_pending_certificates(user.pk)
        survey_statements = [sql for sql in trips.statements if "surveys_surveyresponse" in sql]
        self.assertEqual(len(survey_statements), 1, self._seen(trips))
        self.assertTrue(
            survey_statements[0].lstrip().upper().startswith("SELECT"), self._seen(trips)
        )
        self.assertEqual(trips.commits, 0, self._seen(trips))
        self.assertFalse(_deliveries().exists())

    def test_waiting_response_still_queues_through_the_locked_pass(self) -> None:
        user = self._verified_member("queue-waiting@example.invalid")
        response = self._named_response(user)
        with count_round_trips() as trips:
            respondents.queue_pending_certificates(user.pk)
        key = mail_idempotency_key(respondents.PURPOSE_TREE, str(response.pk))
        self.assertTrue(
            EmailDelivery.objects.filter(idempotency_key=key).exists(), self._seen(trips)
        )
        survey_statements = [sql for sql in trips.statements if "surveys_surveyresponse" in sql]
        # The unlocked pre-check plus the locked pass's own read of the rows
        # it takes (SQLite drops the FOR UPDATE clause from its rendering,
        # PostgreSQL keeps it).
        self.assertEqual(len(survey_statements), 2, self._seen(trips))
        self.assertEqual(trips.commits, 1, self._seen(trips))

    def test_unknown_user_id_opens_no_transaction(self) -> None:
        self._verified_member("queue-someone@example.invalid")
        other = self._verified_member("queue-other@example.invalid")
        self._named_response(other)
        with count_round_trips() as trips:
            respondents.queue_pending_certificates(other.pk + 1000)
        self.assertEqual(trips.commits, 0, self._seen(trips))
        self.assertFalse(_deliveries().exists())
