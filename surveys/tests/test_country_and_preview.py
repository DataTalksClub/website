"""The survey country question is the registration country dropdown, and the
Studio draft preview never stores anything.

Synthetic definitions only: the 2026 questionnaire lives outside the repository.
"""

import io
import json
import re
import uuid
from html.parser import HTMLParser

from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse

from accounts.models import User
from accounts.studio_test_support import make_studio_user
from core.countries import COUNTRY_COMBOBOX_WIDGET_ATTRS, ordered_countries
from courses.models import Cohort, RegistrationCampaign
from courses.views.registration_form import CourseRegistrationForm
from surveys import services
from surveys.definition import resolve_definition, validate_definition
from surveys.models import Survey, SurveyResponse, SurveyVersion

COUNTRY_QUESTION = {
    "id": "country",
    "type": "single",
    "prompt": "Where do you live?",
    "required": True,
    "options_source": "countries",
}
COUNTRY_DEFINITION = {
    "intro": "Synthetic country intro.",
    "thanks": "Synthetic thanks.",
    "questions": [
        COUNTRY_QUESTION,
        {
            "id": "role",
            "type": "single",
            "prompt": "Role?",
            "options": [{"value": "ds", "label": "DS"}, {"value": "other", "label": "Other"}],
        },
    ],
}


class _Inputs(HTMLParser):
    """Collect every <input> and the text of every <script type=application/json>."""

    def __init__(self):
        super().__init__()
        self.inputs = []
        self.json_scripts = {}
        self._script_id = None

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "input":
            self.inputs.append(attributes)
        if tag == "script" and attributes.get("type") == "application/json":
            self._script_id = attributes.get("id")

    def handle_data(self, data):
        if self._script_id:
            self.json_scripts[self._script_id] = data

    def handle_endtag(self, tag):
        if tag == "script":
            self._script_id = None


def _parse(response):
    parser = _Inputs()
    parser.feed(response.content.decode())
    return parser


def _country_input(parser):
    matches = [i for i in parser.inputs if "data-country-combobox-input" in i]
    assert len(matches) == 1, matches
    return matches[0]


class CountryDefinitionTests(TestCase):
    def test_country_source_resolves_to_the_registration_order(self):
        self.assertEqual(validate_definition(COUNTRY_DEFINITION), [])
        resolved = resolve_definition(COUNTRY_DEFINITION)
        options = [o["value"] for o in resolved["questions"][0]["options"]]
        self.assertEqual(options, ordered_countries())
        self.assertEqual(options[0], "United States")
        self.assertNotIn("options", COUNTRY_QUESTION)  # draft keeps the ref

    def test_unknown_source_or_wrong_type_is_refused(self):
        for question in (
            {"id": "c", "type": "single", "prompt": "C", "options_source": "planets"},
            {"id": "c", "type": "multiple", "prompt": "C", "options_source": "countries"},
        ):
            problems = validate_definition({"questions": [question]})
            self.assertTrue(any("options_source" in p for p in problems), problems)

    def test_publish_freezes_the_resolved_list_into_the_version(self):
        survey = services.create_survey(slug="syn-country", title="Synthetic")
        services.save_draft(survey, COUNTRY_DEFINITION)
        version = services.publish(survey)
        frozen = [o["value"] for o in version.definition["questions"][0]["options"]]
        self.assertEqual(frozen, ordered_countries())
        self.assertNotIn("options", Survey.objects.get().draft_definition["questions"][0])

    def test_historic_definitions_without_a_source_are_unchanged(self):
        plain = {"questions": [COUNTRY_DEFINITION["questions"][1]]}
        self.assertEqual(resolve_definition(plain), plain)


class CountryDropdownEquivalenceTests(TestCase):
    """Registration, onboarding and the survey render one dropdown, option for option."""

    def setUp(self):
        self.survey = services.create_survey(slug="syn-country", title="Synthetic")
        services.save_draft(self.survey, COUNTRY_DEFINITION)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-country"])

    def _campaign(self):
        course = Cohort.objects.create(slug="cc-zoomcamp", title="CC", description="d")
        return RegistrationCampaign.objects.create(
            slug="cc",
            title="CC",
            edition_label="2026",
            current_course=course,
            marketing_markdown="## x",
        )

    def _registration_gate_page(self):
        """A member without a profile country registering: the course page's
        #register section draws the registration country dropdown inline."""
        self._campaign()
        member = User.objects.create_user(username="cc@example.invalid", email="cc@example.invalid")
        self.client.force_login(member)
        page = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": "cc"}), follow=True
        )
        self.client.logout()
        return page

    # Per-field differences that are not the dropdown: identity, current value,
    # the field's own help/required wiring and the model column's length.
    IGNORED = {"name", "id", "value", "aria-describedby", "required", "maxlength"}

    def _hooks(self, attributes):
        return {k: v for k, v in attributes.items() if k not in self.IGNORED}

    def test_same_input_hooks_and_same_options_in_the_same_order(self):
        gate = self._registration_gate_page()
        self.assertTemplateUsed(gate, "courses/_registration_panel.html")
        registration = _parse(gate)
        survey = _parse(self.client.get(self.url))

        reg_input, survey_input = _country_input(registration), _country_input(survey)
        self.assertEqual(self._hooks(reg_input), self._hooks(survey_input))
        for key, value in COUNTRY_COMBOBOX_WIDGET_ATTRS.items():
            self.assertEqual(survey_input[key] or "", value)
        self.assertEqual(survey_input["name"], "q_country")
        self.assertEqual(survey_input["id"], "q_country")

        reg_options = json.loads(registration.json_scripts["country-options-json"])
        survey_options = json.loads(survey.json_scripts["country-options-json"])
        self.assertEqual(reg_options, survey_options)
        self.assertEqual(survey_options, ordered_countries())

    def test_registration_form_country_widget_is_the_same_widget(self):
        form = CourseRegistrationForm(campaign=self._campaign())
        parser = _Inputs()
        parser.feed(str(form["country"]))
        survey = _parse(self.client.get(self.url))
        self.assertEqual(self._hooks(_country_input(parser)), self._hooks(_country_input(survey)))

    def test_survey_page_loads_the_registration_script_and_panel(self):
        page = self.client.get(self.url)
        self.assertContains(page, "country_combobox.js")
        self.assertContains(page, "data-country-combobox-panel")
        self.assertContains(page, '<label class="field-label" for="q_country">')

    def test_page_styles_are_not_nested_inside_the_parent_style(self):
        # A nested <style> silently drops the first rule (the fieldset reset).
        html = self.client.get(self.url).content.decode()
        for block in re.findall(r"<style>(.*?)</style>", html, re.S):
            self.assertNotIn("<style", block)
        self.assertIn(".cmp-form fieldset.survey-q { border: 0;", html)

    def test_a_survey_without_a_country_question_loads_no_combobox(self):
        survey = services.create_survey(slug="syn-plain", title="Plain")
        services.save_draft(survey, {"questions": [COUNTRY_DEFINITION["questions"][1]]})
        services.publish(survey)
        page = self.client.get(reverse("surveys:take", args=["syn-plain"]))
        self.assertNotContains(page, "country_combobox.js")
        self.assertNotContains(page, "country-options-json")


class CountryValidationTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(
            slug="syn-country-v",
            title="Synthetic",
        )
        services.save_draft(
            self.survey, {**COUNTRY_DEFINITION, "contact": {"purpose": "results_update"}}
        )
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-country-v"])

    def test_unlisted_country_is_refused_with_the_registration_message(self):
        page = self.client.post(
            self.url, {"q_country": "Atlantis", "submission_token": str(uuid.uuid4())}
        )
        self.assertContains(page, "Select a valid country.", status_code=400)
        self.assertContains(page, 'aria-errormessage="q_country-error"', status_code=400)
        self.assertContains(page, 'value="Atlantis"', status_code=400)  # typed value kept
        self.assertContains(page, 'href="#q_country-group"', status_code=400)
        self.assertEqual(SurveyResponse.objects.count(), 0)

    def test_required_country_is_enforced(self):
        page = self.client.post(self.url, {"submission_token": str(uuid.uuid4())})
        self.assertContains(page, "This question is required.", status_code=400)

    def test_listed_country_is_stored_and_prefilled_on_edit(self):
        page = self.client.post(
            self.url, {"q_country": "Germany", "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(SurveyResponse.objects.get().answers, {"country": "Germany"})
        match = re.search(
            r">https?://[^/<]+(/surveys/[^<]+/edit/[^<]+/)</textarea>", page.content.decode()
        )
        assert match, "the confirmation shows the private edit link"
        path = match.group(1)
        form = _parse(self.client.get(path))
        self.assertEqual(_country_input(form)["value"], "Germany")
        self.client.post(path, {"q_country": "Brazil"})
        self.assertEqual(SurveyResponse.objects.get().answers, {"country": "Brazil"})


class DraftPreviewTests(TestCase):
    def setUp(self):
        self.staff = make_studio_user(username="preview-staff", roles=("site_admin",))
        self.survey = services.create_survey(slug="syn-draft", title="Synthetic draft")
        services.save_draft(self.survey, COUNTRY_DEFINITION)
        self.preview = reverse("studio:survey-preview", args=["syn-draft"])

    def test_preview_requires_staff_and_draft_stays_private(self):
        self.assertEqual(self.client.get(self.preview).status_code, 302)
        member = User.objects.create_user(username="m@example.invalid", email="m@example.invalid")
        self.client.force_login(member)
        self.assertNotEqual(self.client.get(self.preview).status_code, 200)
        self.client.logout()
        self.assertEqual(self.client.get("/surveys/syn-draft/").status_code, 404)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get("/surveys/syn-draft/").status_code, 404)

    def test_preview_uses_the_take_template_and_never_stores(self):
        self.client.force_login(self.staff)
        page = self.client.get(self.preview)
        self.assertTemplateUsed(page, "surveys/take.html")
        self.assertContains(page, "Staff preview of the draft")
        self.assertContains(page, "Check answers")
        self.assertNotContains(page, 'name="submission_token"')
        self.assertContains(page, "country-options-json")
        self.assertIn("no-store", page["Cache-Control"])

        draft_before = Survey.objects.get().draft_definition
        bad = self.client.post(self.preview, {"q_country": "Atlantis"})
        self.assertContains(bad, "Select a valid country.", status_code=400)
        good = self.client.post(
            self.preview, {"q_country": "Germany", "submission_token": str(uuid.uuid4())}
        )
        self.assertContains(good, "Every answer passed validation")
        self.assertEqual(SurveyResponse.objects.count(), 0)
        self.assertEqual(SurveyVersion.objects.count(), 0)
        survey = Survey.objects.get()
        self.assertEqual(survey.status, Survey.Status.DRAFT)
        self.assertEqual(survey.draft_definition, draft_before)

    def test_empty_and_invalid_drafts_render_states_not_a_form(self):
        self.client.force_login(self.staff)
        services.save_draft(self.survey, {})
        empty = self.client.get(self.preview)
        self.assertContains(empty, "This draft has no questions yet")
        self.assertNotContains(empty, 'id="survey-form"')
        services.save_draft(self.survey, {"questions": [{"id": "x", "type": "nope"}]})
        invalid = self.client.get(self.preview)
        self.assertContains(invalid, "Fix the draft before it can be previewed")
        self.assertNotContains(invalid, 'id="survey-form"')
        self.assertEqual(
            self.client.get(reverse("studio:survey-preview", args=["nope"])).status_code, 404
        )

    def test_studio_detail_links_to_the_preview(self):
        self.client.force_login(self.staff)
        detail = self.client.get(reverse("studio:survey-detail", args=["syn-draft"]))
        self.assertContains(detail, self.preview)


class LoadSurveyDraftCommandTests(TestCase):
    def _run(self, definition, *extra):
        out = io.StringIO()
        source = io.StringIO(json.dumps(definition))
        import sys

        stdin, sys.stdin = sys.stdin, source
        try:
            call_command(
                "load_survey_draft",
                "-",
                "--slug",
                "syn-load",
                "--title",
                "Synthetic load",
                "--edition",
                "2026",
                *extra,
                stdout=out,
            )
        finally:
            sys.stdin = stdin
        return json.loads(out.getvalue())

    def test_dry_run_writes_nothing_and_apply_creates_an_unpublished_draft(self):
        self.assertEqual(self._run(COUNTRY_DEFINITION)["outcome"], "create")
        self.assertFalse(Survey.objects.exists())
        report = self._run(COUNTRY_DEFINITION, "--apply")
        self.assertEqual((report["outcome"], report["applied"]), ("create", True))
        survey = Survey.objects.get()
        self.assertEqual(survey.status, Survey.Status.DRAFT)
        self.assertEqual(survey.draft_definition, COUNTRY_DEFINITION)
        self.assertFalse(survey.versions.exists())
        self.assertEqual(self.client.get("/surveys/syn-load/").status_code, 404)
        self.assertEqual(self._run(COUNTRY_DEFINITION, "--apply")["outcome"], "unchanged")

    def test_staff_edits_are_kept_unless_replace_is_asked(self):
        self._run(COUNTRY_DEFINITION, "--apply")
        edited = {**COUNTRY_DEFINITION, "intro": "Edited in Studio."}
        services.save_draft(Survey.objects.get(), edited)
        report = self._run(COUNTRY_DEFINITION, "--apply")
        self.assertEqual((report["outcome"], report["applied"]), ("kept_staff_edits", False))
        self.assertEqual(Survey.objects.get().draft_definition, edited)
        self._run(COUNTRY_DEFINITION, "--apply", "--replace-draft")
        self.assertEqual(Survey.objects.get().draft_definition, COUNTRY_DEFINITION)

    def test_refuses_invalid_definitions_and_published_surveys(self):
        with self.assertRaises(CommandError):
            self._run({"questions": []}, "--apply")
        self._run(COUNTRY_DEFINITION, "--apply")
        services.publish(Survey.objects.get())
        with self.assertRaises(CommandError):
            self._run({**COUNTRY_DEFINITION, "intro": "x"}, "--apply", "--replace-draft")

    def test_report_carries_counts_not_question_text(self):
        report = self._run(COUNTRY_DEFINITION)
        self.assertNotIn("Where do you live", json.dumps(report))
        self.assertEqual(report["questions"], 2)
