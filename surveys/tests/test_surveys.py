import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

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

    def test_choice_info_links_are_local_site_paths(self):
        option = {"value": "course", "label": "Course", "info_path": "/courses/de-zoomcamp"}
        question = {"id": "course", "type": "multiple", "prompt": "Courses?", "options": [option]}
        self.assertEqual(validate_definition({"questions": [question]}), [])
        for path in (
            "//other.example/course",
            "https://other.example/course",
            "javascript:alert(1)",
        ):
            with self.subTest(path=path):
                bad_question = {**question, "options": [{**option, "info_path": path}]}
                problems = validate_definition({"questions": [bad_question]})
                self.assertTrue(any("info_path" in problem for problem in problems))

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

    def test_any_branch_can_come_from_either_visible_choice_question(self):
        definition = {
            "questions": [
                {
                    **DEFINITION["questions"][0],
                    "options": [
                        *DEFINITION["questions"][0]["options"],
                        {"value": "none", "label": "Neither"},
                    ],
                },
                {
                    **DEFINITION["questions"][2],
                    "show_if": {"question": "role", "equals": ["other"]},
                },
                {
                    **DEFINITION["questions"][4],
                    "min": 0,
                    "show_if_any": [
                        {"question": "role", "equals": ["ds"]},
                        {"question": "tools", "equals": ["a"]},
                    ],
                },
            ]
        }
        self.assertEqual(validate_definition(definition), [])

        for role, tools in (("ds", []), ("other", ["a"])):
            with self.subTest(role=role):
                answers, errors = clean_submission(
                    definition, Post({"q_role": role, "q_tools": tools, "q_years": "0"})
                )
                self.assertEqual(errors, {})
                self.assertEqual(answers["years"], 0)

        answers, errors = clean_submission(
            definition, Post({"q_role": "other", "q_tools": ["b"], "q_years": "-1"})
        )
        self.assertNotIn("years", answers)
        self.assertEqual(errors, {})
        self.assertEqual(
            clean_submission(
                definition, Post({"q_role": "none", "q_tools": ["a"], "q_years": "-1"})
            ),
            ({"role": "none"}, {}),
        )
        answers, errors = clean_submission(
            definition, Post({"q_role": "ds", "q_tools": ["a"], "q_years": "-1"})
        )
        self.assertNotIn("tools", answers)
        self.assertNotIn("years", answers)
        self.assertIn("years", errors)
        self.assertEqual(
            clean_submission(DEFINITION, Post({"q_role": "ds", "q_years": "-1"}))[0]["years"],
            -1,
        )

    def test_invalid_any_branch_conditions_are_reported(self):
        for condition in ([], [{}], [{"question": "tools", "equals": [{}]}]):
            with self.subTest(condition=condition):
                problems = validate_definition(
                    {
                        "questions": [
                            DEFINITION["questions"][2],
                            {**DEFINITION["questions"][4], "show_if_any": condition},
                        ]
                    }
                )
                self.assertTrue(any("show_if_any" in problem for problem in problems))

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
        self.assertContains(done, "Synthetic thanks.")
        self.client.post(self.url(), data)  # double submit
        response = SurveyResponse.objects.get()
        self.assertEqual(response.answers, {"role": "ds", "tools": ["a", "b"], "mood": 4})
        self.assertEqual(response.contact_email, "")

    def test_form_submission_stays_on_the_version_it_rendered(self):
        original = services.publish(self.survey)
        form = self.client.get(self.url())
        self.assertContains(form, 'type="hidden" name="survey_version"')
        fields = {
            "submission_token": str(form.context["token"]),
            "survey_version": form.context["version_marker"],
        }
        services.save_draft(self.survey, self._expanded_definition())
        latest = services.publish(self.survey)

        invalid = self.client.post(self.url(), {**fields, "q_role": "ds", "q_years": "abc"})
        self.assertContains(invalid, "Enter a whole number.", status_code=400)
        self.assertNotContains(invalid, "New required question", status_code=400)
        self.assertEqual(invalid.context["version_marker"], fields["survey_version"])
        self.assertEqual(str(invalid.context["token"]), fields["submission_token"])

        wrong_token = self.client.post(
            self.url(), {**fields, "submission_token": str(uuid.uuid4()), "q_role": "ds"}
        )
        self.assertContains(wrong_token, "Reopen the survey and try again.", status_code=400)
        self.assertFalse(SurveyResponse.objects.exists())
        self.assertEqual(self.client.post(self.url(), {**fields, "q_role": "ds"}).status_code, 200)
        self.assertEqual(SurveyResponse.objects.get().version, original)

        current = self.client.get(self.url())
        self.assertContains(current, "New required question")
        data = {
            "submission_token": str(current.context["token"]),
            "survey_version": current.context["version_marker"],
            "q_role": "ds",
            "q_new_detail": "Present",
        }
        self.assertEqual(self.client.post(self.url(), data).status_code, 200)
        self.assertTrue(SurveyResponse.objects.filter(version=latest).exists())

    def test_legacy_unmarked_transition_applies_only_during_2026_edition_cutover(self):
        self.survey.slug = "community-survey-2026"
        self.survey.save(update_fields=["slug"])
        url = reverse("surveys:take", args=[self.survey.slug])
        original = services.publish(self.survey)
        original.number = 7
        original.save(update_fields=["number"])
        services.save_draft(self.survey, self._expanded_definition())
        latest = services.publish(self.survey)
        data = {"submission_token": str(uuid.uuid4()), "q_role": "ds"}

        tampered = self.client.post(url, {**data, "survey_version": "tampered"})
        self.assertContains(tampered, "Reopen the survey and try again.", status_code=400)
        self.assertFalse(SurveyResponse.objects.exists())
        self.assertEqual(self.client.post(url, data).status_code, 200)
        self.assertEqual(SurveyResponse.objects.get().version, original)

        self.survey.versions.filter(pk=latest.pk).update(
            published_at=timezone.now() - timedelta(days=2)
        )
        after_cutover = self.client.post(url, {**data, "submission_token": str(uuid.uuid4())})
        self.assertContains(after_cutover, "New required question", status_code=400)
        self.assertEqual(SurveyResponse.objects.count(), 1)

    @staticmethod
    def _expanded_definition():
        new_question = {
            "id": "new_detail",
            "type": "text",
            "prompt": "New required question?",
            "required": True,
        }
        return {**DEFINITION, "questions": [*DEFINITION["questions"], new_question]}

    def test_members_only_survey_requires_sign_in_before_opening_or_submitting(self):
        self.survey.requires_account = True
        self.survey.save(update_fields=["requires_account"])
        services.publish(self.survey)

        page = self.client.get(self.url())
        self.assertContains(page, "This survey is for DataTalks.Club members.")
        self.assertContains(page, "Take part in our survey")
        self.assertContains(
            page, f'href="{page.context["sign_in_url"]}">Take part in our survey</a>'
        )
        self.assertNotContains(page, 'id="survey-account-heading"')
        self.assertContains(page, 'aria-label="Certificate preview"')
        self.assertNotContains(page, 'id="survey-form"')
        self.assertNotContains(page, "Your answers stay anonymous")

        data = {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        self.assertEqual(self.client.post(self.url(), data).status_code, 403)
        self.assertFalse(SurveyResponse.objects.exists())

        user = get_user_model().objects.create_user(username="survey-member")
        self.client.force_login(user)
        self.assertContains(self.client.get(self.url()), 'id="survey-form"')
        self.assertContains(self.client.post(self.url(), data), "Synthetic thanks.")
        self.assertEqual(SurveyResponse.objects.get().user, user)

    def test_members_only_survey_preserves_existing_guest_edit_links(self):
        services.publish(self.survey)
        data = {"q_role": "ds", "submission_token": str(uuid.uuid4())}
        done = self.client.post(self.url(), data)
        edit_url = done.context["edit_url"]

        self.survey.requires_account = True
        self.survey.save(update_fields=["requires_account"])

        self.assertContains(self.client.get(edit_url), "Save changes")
        self.client.post(edit_url, {"q_role": "other", "q_other_text": "Research"})
        self.assertEqual(SurveyResponse.objects.get().answers["other_text"], "Research")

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


EDIT_DEFINITION = {
    **DEFINITION,
    "contact": {"purpose": "results_update", "label": "Email me the results (optional)"},
}


def _extract_edit_path(page) -> str:
    import re

    match = re.search(
        r">https?://[^/<]+(/surveys/[^<]+/edit/[^<]+/)</textarea>", page.content.decode()
    )
    assert match, "confirmation must show the private link"
    return match.group(1)


class EditLinkTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-edit", title="Synthetic edit")
        services.save_draft(self.survey, EDIT_DEFINITION)
        self.version = services.publish(self.survey)
        self.url = reverse("surveys:take", args=["syn-edit"])

    def submit(self, **extra):
        data = {"q_role": "ds", "q_mood": "3", "submission_token": str(uuid.uuid4()), **extra}
        page = self.client.post(self.url, data)
        return page, _extract_edit_path(page)

    def test_guest_without_email_gets_link_and_can_edit_once_counted(self):
        page, path = self.submit()
        self.assertContains(page, "Referrer-Policy", count=0)
        self.assertEqual(page["Referrer-Policy"], "strict-origin")
        original = SurveyResponse.objects.get()
        self.assertEqual(original.contact_email, "")
        self.assertIsNone(original.updated_at)
        form = self.client.get(path)
        self.assertContains(form, "Save changes")
        self.assertNotContains(form, path.rstrip("/").rsplit("/", 1)[1])
        self.assertContains(form, 'value="3" checked')
        saved = self.client.post(path, {"q_role": "other", "q_other_text": "x", "q_mood": "5"})
        self.assertContains(saved, "Your changes were saved.")
        row = SurveyResponse.objects.get()  # still exactly one row
        self.assertEqual(row.pk, original.pk)
        self.assertEqual(row.answers, {"role": "other", "other_text": "x", "mood": 5})
        self.assertEqual(row.submitted_at, original.submitted_at)
        self.assertIsNotNone(row.updated_at)
        self.assertEqual(row.version, original.version)
        self.assertEqual(services.aggregate(self.survey)["total"], 1)

    def test_only_a_digest_is_stored_and_ids_do_not_authorize(self):
        _, path = self.submit()
        token = path.rstrip("/").rsplit("/", 1)[1]
        row = SurveyResponse.objects.get()
        self.assertNotEqual(row.edit_token_digest, token)
        self.assertEqual(row.edit_token_digest, services.token_digest(token))
        self.assertNotIn(token, str(row.__dict__))
        for guess in (str(row.pk), str(row.submission_token), "1", token[:-1] + "x"):
            for method in (self.client.get, lambda u: self.client.post(u, {"q_role": "ds"})):
                self.assertEqual(method(f"/surveys/syn-edit/edit/{guess}/").status_code, 404)
        self.assertEqual(self.client.get(f"/surveys/other-slug/edit/{token}/").status_code, 404)
        self.assertEqual(SurveyResponse.objects.get().answers, {"role": "ds", "mood": 3})

    def test_edit_revalidates_branching_and_values(self):
        _, path = self.submit()
        bad = self.client.post(path, {"q_role": "other", "q_mood": "9"})
        self.assertEqual(bad.status_code, 400)
        self.assertContains(bad, "This question is required.", status_code=400)
        bad_mail = self.client.post(path, {"q_role": "ds", "contact_email": "nope"})
        self.assertEqual(bad_mail.status_code, 200)
        self.assertEqual(SurveyResponse.objects.get().contact_email, "")
        leak = self.client.post(path, {"q_role": "ds", "q_other_text": "hidden"})
        self.assertEqual(leak.status_code, 200)
        self.assertEqual(SurveyResponse.objects.get().answers, {"role": "ds"})

    def test_closed_survey_refuses_edits_and_hides_answers(self):
        _, path = self.submit()
        services.close(self.survey)
        view = self.client.get(path)
        self.assertContains(view, "closed")
        self.assertNotContains(view, 'name="q_role"')
        refused = self.client.post(path, {"q_role": "other", "q_other_text": "x"})
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(SurveyResponse.objects.get().answers, {"role": "ds", "mood": 3})
        self.assertIsNone(SurveyResponse.objects.get().updated_at)

    def test_historic_imported_rows_have_no_edit_link(self):
        row = SurveyResponse.objects.create(
            version=self.version, submission_token=uuid.uuid4(), answers={}
        )
        self.assertIsNone(row.edit_token_digest)
        self.assertIsNone(services.find_editable("syn-edit", ""))

    def test_legacy_address_stays_private_and_unchanged_when_editing(self):
        row, token = services.submit_response(
            self.version, uuid.uuid4(), {"role": "ds"}, "ann@example.test"
        )
        path = reverse("surveys:edit", args=[self.survey.slug, token])
        page = self.client.get(path)
        self.assertNotContains(page, "ann@example.test")
        self.assertNotContains(page, 'name="contact_email"')
        self.assertNotIn("ann@example.test", str(services.aggregate(self.survey)))
        self.assertEqual(services.aggregate(self.survey)["with_results_address"], 1)
        self.client.post(path, {"q_role": "ds", "contact_email": "replacement@example.invalid"})
        row.refresh_from_db()
        self.assertEqual(
            (row.contact_email, row.contact_purpose), ("ann@example.test", "results_update")
        )

    def test_invalid_definition_contact_purpose_rejected(self):
        self.assertTrue(validate_definition({**DEFINITION, "contact": {"purpose": "newsletter"}}))
        self.assertEqual(validate_definition(EDIT_DEFINITION), [])


class AmendmentTests(TestCase):
    def test_max_choices_enforced_and_validated(self):
        definition = {
            "questions": [
                {
                    "id": "skills",
                    "type": "multiple",
                    "prompt": "Two skills?",
                    "max_choices": 2,
                    "options": [{"value": v, "label": v} for v in ("a", "b", "c")],
                }
            ]
        }
        survey = services.create_survey(slug="syn-amend", title="Synthetic")
        services.save_draft(survey, definition)
        services.publish(survey)
        url = reverse("surveys:take", args=["syn-amend"])
        bad = self.client.post(
            url, {"q_skills": ["a", "b", "c"], "submission_token": str(uuid.uuid4())}
        )
        self.assertContains(bad, "Choose at most 2.", status_code=400)
        ok = self.client.post(url, {"q_skills": ["a", "c"], "submission_token": str(uuid.uuid4())})
        self.assertEqual(ok.status_code, 200)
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


class PrivacyTests(TestCase):
    def test_survey_and_edit_paths_are_never_measured(self):
        from core.source_policy import umami_public_path

        for path in ("/surveys/x/", "/surveys/x/edit/abc/", "/surveys/x/results/"):
            self.assertFalse(umami_public_path(path), path)


class CsrfFlowTests(TestCase):
    def test_guest_can_submit_and_edit_with_csrf_enforced(self):
        import re

        survey = services.create_survey(slug="syn-csrf", title="Synthetic csrf")
        services.save_draft(survey, EDIT_DEFINITION)
        services.publish(survey)
        client = self.client_class(enforce_csrf_checks=True)
        url = reverse("surveys:take", args=["syn-csrf"])
        page = client.get(url)
        self.assertIn("csrftoken", client.cookies)
        found = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', page.content.decode())
        assert found is not None
        token = found.group(1)
        done = client.post(
            url,
            {"csrfmiddlewaretoken": token, "q_role": "ds", "submission_token": str(uuid.uuid4())},
        )
        self.assertEqual(done.status_code, 200)
        self.assertEqual(client.post(url, {"q_role": "ds"}).status_code, 403)
