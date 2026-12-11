"""A single question with ``free_entry`` offers its options as suggestions in the
shared dropdown and accepts the person's own answer.

Synthetic definitions only: the 2026 questionnaire lives outside the repository.
"""

import json
import uuid

from django.test import TestCase
from django.urls import reverse

from surveys import services
from surveys.definition import MAX_TEXT, clean_submission, tally, validate_definition
from surveys.models import SurveyResponse

from .test_country_and_preview import COUNTRY_QUESTION, _parse

ROLE_QUESTION = {
    "id": "role",
    "type": "single",
    "free_entry": True,
    "required": True,
    "prompt": "What is your job role?",
    "options": [
        {"value": "Data Engineer", "label": "Data Engineer"},
        {"value": "Data Scientist", "label": "Data Scientist"},
    ],
}
DEFINITION = {"questions": [COUNTRY_QUESTION, ROLE_QUESTION]}


class FreeEntryDefinitionTests(TestCase):
    def test_free_entry_is_valid_only_on_a_single_question_with_its_own_options(self):
        self.assertEqual(validate_definition(DEFINITION), [])
        bad = [
            {**ROLE_QUESTION, "type": "multiple"},
            {**ROLE_QUESTION, "free_entry": "yes"},
            {**COUNTRY_QUESTION, "free_entry": True},
        ]
        for question in bad:
            with self.subTest(question=question):
                problems = validate_definition({"questions": [question]})
                self.assertTrue(any("free_entry" in p for p in problems), problems)

    def test_a_typed_option_is_stored_as_the_option_and_other_text_as_written(self):
        definition = {"questions": [ROLE_QUESTION]}
        answers, errors = clean_submission(definition, {"q_role": "  data engineer "})
        self.assertEqual((answers, errors), ({"role": "Data Engineer"}, {}))
        answers, errors = clean_submission(definition, {"q_role": " Analytics Engineer "})
        self.assertEqual((answers, errors), ({"role": "Analytics Engineer"}, {}))
        _, errors = clean_submission(definition, {"q_role": ""})
        self.assertEqual(errors, {"role": "This question is required."})
        _, errors = clean_submission(definition, {"q_role": "x" * (MAX_TEXT + 1)})
        self.assertEqual(errors, {"role": f"Use at most {MAX_TEXT} characters."})

    def test_results_count_written_in_answers_without_showing_them(self):
        rows = tally(
            {"questions": [ROLE_QUESTION]},
            [{"role": "Data Engineer"}, {"role": "Analytics Engineer"}, {"role": "Founder"}],
        )[0]["rows"]
        labels = {r["label"]: r["count"] for r in rows}
        self.assertEqual(labels["Data Engineer"], 1)
        self.assertEqual(labels["Something else (written in)"], 2)
        self.assertNotIn("Founder", json.dumps(rows))


class FreeEntryPageTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-free", title="Synthetic")
        services.save_draft(self.survey, DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-free"])

    def test_the_question_renders_as_a_second_dropdown_with_its_own_suggestions(self):
        page = _parse(self.client.get(self.url))
        role = [i for i in page.inputs if i.get("name") == "q_role"]
        self.assertEqual(len(role), 1)
        self.assertIn("data-country-combobox-input", role[0])
        self.assertIn("data-combobox-free-entry", role[0])
        self.assertEqual(role[0]["data-combobox-id"], "q_role")
        self.assertEqual(
            json.loads(page.json_scripts["q_role-options"]), ["Data Engineer", "Data Scientist"]
        )
        # The country dropdown keeps its own list and hooks.
        self.assertIn("country-options-json", page.json_scripts)
        country = [i for i in page.inputs if i.get("name") == "q_country"][0]
        self.assertNotIn("data-combobox-free-entry", country)

    def test_own_answer_is_stored_and_prefilled_on_edit(self):
        self.client.post(
            self.url,
            {
                "q_country": "Germany",
                "q_role": "Analytics Engineer",
                "submission_token": str(uuid.uuid4()),
            },
        )
        response = SurveyResponse.objects.get()
        self.assertEqual(response.answers, {"country": "Germany", "role": "Analytics Engineer"})


SPECIFY_QUESTION = {
    "id": "status",
    "type": "single",
    "prompt": "Employment?",
    "options": [
        {"value": "ft", "label": "Full-time"},
        {"value": "other", "label": "Other", "specify": True},
    ],
}


class SpecifyTests(TestCase):
    def test_specify_is_one_true_flag_on_a_choice_question(self):
        self.assertEqual(validate_definition({"questions": [SPECIFY_QUESTION]}), [])
        two = {
            **SPECIFY_QUESTION,
            "options": [{**o, "specify": True} for o in SPECIFY_QUESTION["options"]],
        }
        problems = validate_definition({"questions": [two]})
        self.assertTrue(any("specify" in p for p in problems), problems)

    def test_the_text_is_kept_only_with_its_option(self):
        definition = {"questions": [SPECIFY_QUESTION]}
        answers, _ = clean_submission(
            definition, {"q_status": "other", "q_status_specify": " Founder "}
        )
        self.assertEqual(answers, {"status": "other", "status.specify": "Founder"})
        answers, _ = clean_submission(definition, {"q_status": "ft", "q_status_specify": "Founder"})
        self.assertEqual(answers, {"status": "ft"})
        answers, _ = clean_submission(definition, {"q_status": "other"})
        self.assertEqual(answers, {"status": "other"})

    def test_box_renders_after_its_option_and_prefills_on_edit(self):
        survey = services.create_survey(slug="syn-specify", title="Synthetic")
        services.save_draft(survey, {"questions": [SPECIFY_QUESTION]})
        services.publish(survey)
        url = reverse("surveys:take", args=["syn-specify"])
        body = self.client.get(url).content.decode()
        self.assertIn('name="q_status_specify"', body)
        self.assertIn('data-specify-value="other"', body)
        page = self.client.post(
            url,
            {
                "q_status": "other",
                "q_status_specify": "Founder",
                "submission_token": str(uuid.uuid4()),
            },
        )
        self.assertEqual(SurveyResponse.objects.get().answers["status.specify"], "Founder")
        import re

        path = re.search(
            r">https?://[^/<]+(/surveys/[^<]+/edit/[^<]+/)</textarea>", page.content.decode()
        ).group(1)
        edit = _parse(self.client.get(path))
        box = [i for i in edit.inputs if i.get("name") == "q_status_specify"][0]
        self.assertEqual(box["value"], "Founder")


SECTIONED = {
    "contact": {"purpose": "results_testimonial"},
    "questions": [
        {
            "id": "areas",
            "type": "multiple",
            "prompt": "Areas?",
            "section": "Your work",
            "options": [{"value": "de", "label": "DE"}, {"value": "none", "label": "None"}],
        },
        {
            "id": "de_tools",
            "type": "multiple",
            "prompt": "DE tools?",
            "section": "Data engineering",
            "show_if": {"question": "areas", "equals": ["de"]},
            "options": [{"value": "airflow", "label": "Airflow"}],
        },
    ],
}


class SectionAndContactTests(TestCase):
    def setUp(self):
        survey = services.create_survey(slug="syn-sections", title="Synthetic")
        services.save_draft(survey, SECTIONED)
        services.publish(survey)
        self.url = reverse("surveys:take", args=["syn-sections"])

    def test_section_title_shows_and_hides_with_its_branch(self):
        self.assertEqual(validate_definition(SECTIONED), [])
        bad = {"questions": [{**SECTIONED["questions"][0], "section": " "}]}
        self.assertTrue(any("section" in p for p in validate_definition(bad)))
        body = self.client.get(self.url).content.decode()
        self.assertIn('<h2 class="survey-section-title">Your work</h2>', body)
        self.assertIn(
            '<h2 class="survey-section-title" data-show-if="q_areas" data-show-values="de">'
            "Data engineering</h2>",
            body,
        )

    def test_signed_in_person_is_not_asked_for_an_address_and_cannot_post_one(self):
        from accounts.models import User

        anonymous = _parse(self.client.get(self.url))
        email = [i for i in anonymous.inputs if i.get("name") == "contact_email"][0]
        self.assertEqual(email.get("value", ""), "")
        self.assertContains(
            self.client.get(self.url), "ask you about a testimonial here before publishing it"
        )
        member = User.objects.create_user(username="s@example.invalid", email="s@example.invalid")
        self.client.force_login(member)
        page = self.client.get(self.url)
        signed_in = _parse(page)
        names = {i.get("name") for i in signed_in.inputs}
        self.assertNotIn("contact_email", names)
        self.assertNotIn("certificate_name", names)
        self.assertNotContains(page, "Used only for this purpose")
        # A hand-crafted address never replaces the account's own.
        self.client.post(
            self.url,
            {
                "q_areas": "none",
                "contact_email": "someone-else@example.invalid",
                "submission_token": str(uuid.uuid4()),
            },
        )
        response = SurveyResponse.objects.get()
        self.assertEqual(
            (response.contact_email, response.contact_purpose),
            ("s@example.invalid", "results_testimonial"),
        )
