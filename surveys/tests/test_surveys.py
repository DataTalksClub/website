import uuid

from django.test import TestCase
from django.urls import reverse

from accounts.studio_test_support import make_studio_user
from surveys import services
from surveys.definition import clean_submission, validate_definition
from surveys.models import Survey, SurveyResponse

DEFINITION = {
    "intro": "Synthetic intro.",
    "thanks": "Synthetic thanks.",
    "questions": [
        {
            "id": "role",
            "type": "single",
            "prompt": "Role?",
            "required": True,
            "options": [{"value": "ds", "label": "DS"}, {"value": "other", "label": "Other"}],
        },
        {
            "id": "other_text",
            "type": "text",
            "prompt": "Which?",
            "required": True,
            "show_if": {"question": "role", "equals": ["other"]},
        },
        {
            "id": "tools",
            "type": "multiple",
            "prompt": "Tools?",
            "options": [{"value": "a", "label": "A"}, {"value": "b", "label": "B"}],
        },
        {"id": "mood", "type": "scale", "prompt": "Mood?", "min": 1, "max": 5},
        {"id": "years", "type": "number", "prompt": "Years?"},
        {"id": "note", "type": "long_text", "prompt": "Note?"},
    ],
}


class Post(dict):
    def getlist(self, key):
        value = self.get(key, [])
        return value if isinstance(value, list) else [value]


class DefinitionTests(TestCase):
    def test_valid_definition_has_no_problems(self):
        self.assertEqual(validate_definition(DEFINITION), [])

    def test_rejects_forward_or_bad_branching_and_duplicates(self):
        bad = {
            "questions": [
                {
                    "id": "a",
                    "type": "text",
                    "prompt": "A",
                    "show_if": {"question": "b", "equals": ["x"]},
                },
                {"id": "a", "type": "text", "prompt": "dup"},
            ]
        }
        problems = validate_definition(bad)
        self.assertTrue(any("show_if" in p for p in problems))
        self.assertTrue(any("duplicate" in p for p in problems))
        self.assertEqual(validate_definition({"questions": []}), ["Add at least one question."])
        self.assertTrue(validate_definition([]))

    def test_branching_requires_hidden_question_only_when_shown(self):
        answers, errors = clean_submission(DEFINITION, Post({"q_role": "ds"}))
        self.assertEqual((answers, errors), ({"role": "ds"}, {}))
        _, errors = clean_submission(DEFINITION, Post({"q_role": "other"}))
        self.assertIn("other_text", errors)

    def test_hidden_answers_are_dropped(self):
        answers, _ = clean_submission(DEFINITION, Post({"q_role": "ds", "q_other_text": "leak"}))
        self.assertNotIn("other_text", answers)

    def test_value_validation(self):
        _, errors = clean_submission(
            DEFINITION,
            Post({"q_role": "nope", "q_tools": ["a", "zzz"], "q_mood": "9", "q_years": "x"}),
        )
        self.assertEqual(set(errors), {"role", "tools", "mood", "years"})


class PublicFlowTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-test", title="Synthetic survey")
        services.save_draft(self.survey, DEFINITION)

    def url(self):
        return reverse("surveys:take", args=["syn-test"])

    def test_draft_is_not_public(self):
        self.assertEqual(self.client.get(self.url()).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("surveys:thanks", args=["syn-test"])).status_code, 404
        )

    def test_publish_rejects_invalid_draft(self):
        services.save_draft(self.survey, {"questions": []})
        with self.assertRaises(services.SurveyError):
            services.publish(self.survey)

    def test_take_and_submit_stores_anonymous_response_once(self):
        services.publish(self.survey)
        page = self.client.get(self.url())
        self.assertContains(page, "Synthetic intro.")
        self.assertContains(page, 'content="noindex"')
        self.assertNotContains(page, "googletagmanager")
        token = str(uuid.uuid4())
        data = {"q_role": "ds", "q_tools": ["a", "b"], "q_mood": "4", "submission_token": token}
        done = self.client.post(self.url(), data)
        self.assertRedirects(done, reverse("surveys:thanks", args=["syn-test"]))
        self.client.post(self.url(), data)  # double submit
        response = SurveyResponse.objects.get()
        self.assertEqual(response.answers, {"role": "ds", "tools": ["a", "b"], "mood": 4})
        self.assertEqual(
            {f.name for f in SurveyResponse._meta.fields},
            {"id", "version", "submission_token", "answers", "submitted_at"},
        )

    def test_invalid_post_rerenders_with_errors_and_stores_nothing(self):
        services.publish(self.survey)
        page = self.client.post(self.url(), {"q_role": ""})
        self.assertContains(page, "This question is required.", status_code=400)
        self.assertEqual(SurveyResponse.objects.count(), 0)

    def test_published_version_is_frozen_and_closed_stops_answers(self):
        version = services.publish(self.survey)
        services.save_draft(self.survey, {"questions": []})
        self.client.post(self.url(), {"q_role": "ds", "submission_token": str(uuid.uuid4())})
        self.assertEqual(SurveyResponse.objects.get().version, version)
        services.close(self.survey)
        self.assertContains(self.client.get(self.url()), "closed")
        self.client.post(self.url(), {"q_role": "ds", "submission_token": str(uuid.uuid4())})
        self.assertEqual(SurveyResponse.objects.count(), 1)

    def test_aggregate_counts(self):
        services.publish(self.survey)
        for role in ("ds", "ds", "other"):
            self.client.post(
                self.url(),
                {"q_role": role, "q_other_text": "x", "submission_token": str(uuid.uuid4())},
            )
        stats = services.aggregate(Survey.objects.get())
        self.assertEqual(stats["total"], 3)
        role = next(q for q in stats["questions"] if q["id"] == "role")
        self.assertEqual({r["label"]: r["count"] for r in role["rows"]}, {"DS": 2, "Other": 1})


class StudioTests(TestCase):
    def setUp(self):
        self.staff = make_studio_user(username="survey-staff", roles=("site_admin",))

    def test_anonymous_is_redirected_and_staff_can_run_lifecycle(self):
        list_url = reverse("studio:survey-list")
        self.assertEqual(self.client.get(list_url).status_code, 302)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(list_url).status_code, 200)
        self.client.post(list_url, {"title": "Synthetic 2026", "slug": "synthetic-2026"})
        detail = reverse("studio:survey-detail", args=["synthetic-2026"])
        self.assertEqual(self.client.get(detail).status_code, 200)
        import json

        self.client.post(detail, {"definition": json.dumps(DEFINITION)})
        self.client.post(reverse("studio:survey-action", args=["synthetic-2026", "publish"]))
        self.assertEqual(Survey.objects.get().status, "open")
        self.assertEqual(self.client.get("/surveys/synthetic-2026/").status_code, 200)
        self.client.post(reverse("studio:survey-action", args=["synthetic-2026", "close"]))
        self.assertEqual(Survey.objects.get().status, "closed")


class FollowUpTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-fu", title="Synthetic")
        definition = {
            **DEFINITION,
            "follow_ups": [
                {"purpose": "results_update", "label": "Results"},
                {"purpose": "raffle", "label": "Draw"},
            ],
        }
        services.save_draft(self.survey, definition)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-fu"])

    def test_contacts_are_optional_separate_and_unlinked(self):
        from surveys.models import SurveyContact

        self.client.post(
            self.url,
            {
                "q_role": "ds",
                "contact_raffle": "Ann@Example.test",
                "submission_token": str(uuid.uuid4()),
            },
        )
        contact = SurveyContact.objects.get()
        self.assertEqual((contact.purpose, contact.email), ("raffle", "ann@example.test"))
        self.assertNotIn("ann@example.test", str(SurveyResponse.objects.get().answers))
        self.assertEqual(
            {f.name for f in SurveyContact._meta.fields} & {"response", "submission_token"}, set()
        )

    def test_blank_is_fine_and_bad_email_blocks(self):
        from surveys.models import SurveyContact

        self.client.post(self.url, {"q_role": "ds", "submission_token": str(uuid.uuid4())})
        self.assertEqual(SurveyContact.objects.count(), 0)
        bad = self.client.post(
            self.url,
            {"q_role": "ds", "contact_raffle": "nope", "submission_token": str(uuid.uuid4())},
        )
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(SurveyResponse.objects.count(), 1)


class AmendmentTests(TestCase):
    def setUp(self):
        definition = {
            "questions": [
                {
                    "id": "skills",
                    "type": "multiple",
                    "prompt": "Two skills?",
                    "max_choices": 2,
                    "options": [{"value": v, "label": v} for v in ("a", "b", "c")],
                },
            ],
            "follow_ups": [{"purpose": "results_update", "label": "Results", "after_submit": True}],
        }
        self.survey = services.create_survey(slug="syn-amend", title="Synthetic")
        services.save_draft(self.survey, definition)
        services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-amend"])

    def test_max_choices_enforced_and_validated(self):
        bad = self.client.post(
            self.url, {"q_skills": ["a", "b", "c"], "submission_token": str(uuid.uuid4())}
        )
        self.assertContains(bad, "Choose at most 2.", status_code=400)
        ok = self.client.post(
            self.url, {"q_skills": ["a", "c"], "submission_token": str(uuid.uuid4())}
        )
        self.assertEqual(ok.status_code, 302)
        self.assertTrue(
            validate_definition(
                {
                    "questions": [
                        {
                            "id": "x",
                            "type": "single",
                            "prompt": "p",
                            "max_choices": 2,
                            "options": [{"value": "a", "label": "a"}],
                        }
                    ]
                }
            )
        )

    def test_after_submit_optin_is_not_on_the_form_and_is_unlinked(self):
        from surveys.models import SurveyContact

        self.assertNotContains(self.client.get(self.url), "contact_results_update")
        self.client.post(self.url, {"q_skills": ["a"], "submission_token": str(uuid.uuid4())})
        thanks = reverse("surveys:thanks", args=["syn-amend"])
        self.assertContains(self.client.get(thanks), "contact_results_update")
        bad = self.client.post(thanks, {"contact_results_update": "nope"})
        self.assertEqual(bad.status_code, 400)
        self.client.post(thanks, {"contact_results_update": "Z@Example.test"})
        self.assertEqual(SurveyContact.objects.get().email, "z@example.test")
        self.assertEqual(SurveyResponse.objects.get().answers, {"skills": ["a"]})
