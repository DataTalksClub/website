"""Reviewed question patches reach a live survey as a new version, losing nothing.

Synthetic definitions and patches only: the real questionnaire and its patches
live outside the repository.
"""

import copy
import io
import json
import tempfile
import uuid
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.urls import reverse

from surveys import services
from surveys.definition_patch import ALREADY_APPLIED, APPLIED, PatchError, apply_patch
from surveys.models import Survey, SurveyResponse


def _q(qid, prompt="Prompt?", options=("a", "b", "other"), **extra):
    return {
        "id": qid,
        "type": extra.pop("type", "multiple"),
        "prompt": prompt,
        "options": [{"value": v, "label": v.upper()} for v in options],
        **extra,
    }


BASE = {
    "intro": "Synthetic intro.",
    "questions": [
        _q("areas", "Areas?", ("de", "ai")),
        _q("old", "Old prompt?", ("x", "y", "other")),
        _q("learn", "Did you learn?", ("yes", "no"), type="single"),
        _q("challenges", "Challenges?", ("slow", "other")),
    ],
}
NEW_Q = _q("fresh", "Fresh?", ("p", "q"), show_if={"question": "areas", "equals": ["ai"]})

REPLACE = {
    "survey": "syn-patch",
    "edition": "2030",
    "replace_question_id": "old",
    "expected_prompt": "Old prompt?",
    "new_question": _q("new", "New prompt?", ("m", "n")),
}
MODIFY = {
    "survey": "syn-patch",
    "edition": "2030",
    "question_id": "learn",
    "before": {"prompt": "Did you learn?", "options": _q("l", options=("yes", "no"))["options"]},
    "after": {
        "prompt": "How often did you learn?",
        "options": _q("l", options=("often", "rarely", "no"))["options"],
    },
}
INSERT = {
    "survey": "syn-patch",
    "edition": "2030",
    "after_question_id": "learn",
    "new_questions": [NEW_Q],
}
CHANGES = {
    "survey": "syn-patch",
    "edition": "2030",
    "changes": [
        {
            "question_id": "challenges",
            "operation": "insert_option_before",
            "before_value": "other",
            "option": {"value": "slop", "label": "Cleaning AI slop"},
        },
        {
            "question_id": "areas",
            "option_value": "ai",
            "field": "label",
            "before": "AI",
            "after": "AI engineering",
        },
    ],
}
INTRO = {
    "survey": "syn-patch",
    "edition": "2030",
    "definition_field": "intro",
    "before": "Synthetic intro.",
    "after": "Shorter intro.",
}


class EngineTests(TestCase):
    def test_the_intro_text_is_patched_guarded_and_replay_safe(self):
        patched, _ = apply_patch(BASE, INTRO)
        self.assertEqual(patched["intro"], "Shorter intro.")
        with self.assertRaises(PatchError) as raised:
            apply_patch({**BASE, "intro": "Edited"}, INTRO)
        self.assertEqual(raised.exception.code, "patch_conflict")
        with self.assertRaises(PatchError) as raised:
            apply_patch(BASE, {**INTRO, "definition_field": "questions"})
        self.assertEqual(raised.exception.code, "patch_unsupported")

    def test_each_operation_applies_then_replays_as_a_no_op(self):
        for patch in (REPLACE, MODIFY, INSERT, CHANGES, INTRO):
            patched, statuses = apply_patch(BASE, patch)
            self.assertEqual(set(statuses), {APPLIED}, patch)
            again, statuses = apply_patch(patched, patch)
            self.assertEqual(set(statuses), {ALREADY_APPLIED}, patch)
            self.assertEqual(again, patched)

    def test_replace_questions_reorders_and_removes_with_exact_guard(self):
        before = BASE["questions"]
        after = [before[1], before[0], *before[3:]]
        patch = {"operation": "replace_questions", "before": before, "after": after}
        updated, statuses = apply_patch(BASE, patch)
        self.assertEqual(statuses, [APPLIED])
        self.assertEqual(updated["questions"], after)
        self.assertEqual(apply_patch(updated, patch), (updated, [ALREADY_APPLIED]))
        drifted = copy.deepcopy(BASE)
        drifted["questions"][1]["prompt"] = "Edited before publication"
        with self.assertRaises(PatchError) as raised:
            apply_patch(drifted, patch)
        self.assertEqual(raised.exception.code, "patch_conflict")

    def test_the_input_definition_is_never_changed(self):
        before = copy.deepcopy(BASE)
        apply_patch(BASE, REPLACE)
        self.assertEqual(BASE, before)

    def test_replace_keeps_the_position_and_insert_goes_after_its_anchor(self):
        patched, _ = apply_patch(BASE, REPLACE)
        self.assertEqual([q["id"] for q in patched["questions"]][1], "new")
        patched, _ = apply_patch(BASE, INSERT)
        ids = [q["id"] for q in patched["questions"]]
        self.assertEqual(ids[ids.index("learn") + 1], "fresh")

    def test_option_is_inserted_before_other_and_the_label_changes(self):
        patched, _ = apply_patch(BASE, CHANGES)
        challenges = [o["value"] for o in patched["questions"][3]["options"]]
        self.assertEqual(challenges, ["slow", "slop", "other"])
        self.assertEqual(patched["questions"][0]["options"][1]["label"], "AI engineering")

    def test_a_drifted_definition_is_refused_with_a_code(self):
        drifted = copy.deepcopy(BASE)
        drifted["questions"][1]["prompt"] = "Someone edited this"
        for patch in (REPLACE, MODIFY):
            target = drifted if patch is REPLACE else copy.deepcopy(BASE)
            if patch is MODIFY:
                target["questions"][2]["prompt"] = "Edited"
            with self.assertRaises(PatchError) as raised:
                apply_patch(target, patch)
            self.assertEqual(raised.exception.code, "patch_conflict")
        with self.assertRaises(PatchError):
            apply_patch(BASE, {**INSERT, "after_question_id": "missing"})
        with self.assertRaises(PatchError) as raised:
            apply_patch(BASE, {"survey": "syn-patch", "unknown": 1})
        self.assertEqual(raised.exception.code, "patch_unsupported")


class CommandTests(TestCase):
    def setUp(self):
        self.survey = services.create_survey(slug="syn-patch", title="Synthetic 2030")
        self.survey.edition = "2030"
        self.survey.save()
        services.save_draft(self.survey, BASE)
        self.v1 = services.publish(self.survey)
        self.token = uuid.uuid4()
        _, self.edit_token = services.submit_response(
            self.v1, self.token, {"areas": ["ai"], "old": ["x"], "learn": "yes"}
        )
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: [p.unlink() for p in self.dir.iterdir()] and self.dir.rmdir())

    def files(self, *patches):
        paths = []
        for position, patch in enumerate(patches):
            path = self.dir / f"p{position}.json"
            path.write_text(json.dumps(patch))
            paths.append(str(path))
        return paths

    def run_command(self, *patches, apply=False, slug="syn-patch"):
        out = io.StringIO()
        args = [*self.files(*patches), "--slug", slug]
        if apply:
            args.append("--apply")
        call_command("patch_survey_definition", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_dry_run_reports_and_writes_nothing(self):
        report = self.run_command(REPLACE, MODIFY, INSERT, CHANGES)
        self.assertEqual(report["outcome"], "would_publish")
        self.assertEqual((report["operations"], report["applied"]), (5, 5))
        self.assertEqual(self.survey.versions.count(), 1)
        self.assertNotIn("question text", json.dumps(report))

    def test_apply_publishes_the_next_version_and_keeps_every_response_and_link(self):
        report = self.run_command(REPLACE, MODIFY, INSERT, CHANGES, apply=True)
        self.assertEqual((report["outcome"], report["live_version"]), ("published", 2))
        self.survey.refresh_from_db()
        v1, v2 = self.survey.versions.order_by("number")
        self.assertEqual(v1.definition, BASE)  # history untouched
        self.assertEqual(
            [q["id"] for q in v2.definition["questions"]],
            ["areas", "new", "learn", "fresh", "challenges"],
        )
        self.assertEqual(self.survey.status, Survey.Status.OPEN)
        # The earlier response stays on its version, answers intact, edit link working.
        response = SurveyResponse.objects.get()
        self.assertEqual((response.version_id, response.answers["old"]), (v1.pk, ["x"]))
        page = self.client.get(reverse("surveys:edit", args=["syn-patch", self.edit_token]))
        self.assertContains(page, "Old prompt?")
        # New visitors get the new questions.
        self.assertContains(
            self.client.get(reverse("surveys:take", args=["syn-patch"])), "New prompt?"
        )

    def test_a_closed_survey_stays_closed(self):
        services.close(self.survey)
        self.run_command(INSERT, apply=True)
        self.survey.refresh_from_db()
        self.assertEqual(self.survey.status, Survey.Status.CLOSED)
        self.assertEqual(self.survey.versions.count(), 2)

    def test_a_response_arriving_during_the_publish_is_not_a_failure(self):
        from surveys.management.commands import patch_survey_definition as command

        original = command.Command._verify

        def verify_after_a_submission(this, survey, before, published):
            services.submit_response(self.v1, uuid.uuid4(), {"areas": ["de"]})
            return original(this, survey, before, published)

        command.Command._verify = verify_after_a_submission
        self.addCleanup(setattr, command.Command, "_verify", original)
        report = self.run_command(INSERT, apply=True)
        self.assertEqual(report["outcome"], "published")
        self.assertEqual(SurveyResponse.objects.count(), 2)

    def test_replay_is_unchanged_and_adds_no_version(self):
        self.run_command(REPLACE, INSERT, apply=True)
        report = self.run_command(REPLACE, INSERT, apply=True)
        self.assertEqual((report["outcome"], report["applied"]), ("unchanged", 0))
        self.assertEqual(self.survey.versions.count(), 2)

    def test_refusals_leave_everything_as_it_was(self):
        def refused(code, *patches, **kwargs):
            with self.assertRaises(CommandError) as raised:
                self.run_command(*patches, apply=True, **kwargs)
            self.assertIn(code, str(raised.exception))
            self.assertEqual(self.survey.versions.count(), 1)

        refused("patch_conflict", {**REPLACE, "expected_prompt": "Something else?"})
        refused("edition_mismatch", {**INSERT, "edition": "1999"})
        refused("edition_mismatch", {**INSERT, "survey": "other"})
        refused("survey_not_published", INSERT, slug="missing")
        bad = {
            **INSERT,
            "new_questions": [
                _q("bad", "Bad?", ("a",), show_if={"question": "nope", "equals": ["a"]})
            ],
        }
        refused("definition_invalid", bad)
        # A staff draft edit that is not published is never published by this command.
        draft = copy.deepcopy(BASE)
        draft["intro"] = "Unpublished staff edit"
        services.save_draft(self.survey, draft)
        refused("draft_differs_from_live", INSERT)

    @override_settings(ENVIRONMENT="production")
    def test_production_needs_the_explicit_write_flag(self):
        with self.assertRaises(CommandError):
            self.run_command(INSERT, apply=True)
        self.assertEqual(self.survey.versions.count(), 1)
