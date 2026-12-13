"""Apply reviewed question patches to a survey definition, guarded and replay-safe.

A patch is a small JSON document kept outside the repository (``~/prod``): the
questionnaire is database-owned content and never a checked-in file.  This module
is only the logic.  Each operation checks the definition it finds before it
changes anything:

* the *before* state it expects is present, so a patch never lands on a
  definition that has drifted (``patch_conflict``);
* the *after* state is already present, so replaying a patch is a no-op
  (``already_applied``).

Supported shapes (one per patch file, or several under ``changes``):

``replace_question_id`` + ``expected_prompt`` + ``new_question(s)``
    Replace one question, in place, with one or more.
``question_id`` + ``before`` + ``after``
    Change a question's prompt and option list (``before`` must match).
``after_question_id`` + ``new_question(s)``
    Insert questions after an existing question.
``changes`` with ``operation: insert_option_before``
    Insert one option before another option of a question.
``changes`` with ``option_value`` + ``field`` + ``before`` + ``after``
    Change one field (for example the label) of one option.
``operation: replace_questions`` + ``before`` + ``after``
    Replace the question list when an approved revision reorders or removes questions.
``definition_field`` (``intro`` or ``thanks``) + ``before`` + ``after``
    Change the survey's intro or thank-you text.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from typing import Any

APPLIED = "applied"
ALREADY_APPLIED = "already_applied"


class PatchError(ValueError):
    """A refusal with a stable condition code (never question text)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def apply_patch(definition: Mapping[str, Any], patch: Mapping[str, Any]) -> tuple[dict, list[str]]:
    """Return ``(patched definition, one status per operation)``; the input is untouched."""

    result = copy.deepcopy(dict(definition))
    questions = result.get("questions")
    if not isinstance(questions, list):
        raise PatchError("definition_invalid")
    statuses = [_apply(result, operation) for operation in _operations(patch)]
    return result, statuses


def _operations(patch: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if "changes" in patch:
        operations = list(patch["changes"])
    else:
        operations = [patch]
    if not operations or not all(isinstance(operation, Mapping) for operation in operations):
        raise PatchError("patch_unsupported")
    return operations


def _new_questions(operation: Mapping[str, Any]) -> list[dict]:
    if "new_questions" in operation:
        return list(operation["new_questions"])
    if "new_question" in operation:
        return [operation["new_question"]]
    raise PatchError("patch_unsupported")


def _apply(definition: dict, operation: Mapping[str, Any]) -> str:
    if "definition_field" in operation:
        return _change_definition_field(definition, operation)
    questions = definition["questions"]
    if operation.get("operation") == "replace_questions":
        before, after = operation.get("before"), operation.get("after")
        if not isinstance(before, list) or not isinstance(after, list):
            raise PatchError("patch_unsupported")
        if questions == after:
            return ALREADY_APPLIED
        if questions != before:
            raise PatchError("patch_conflict")
        definition["questions"] = copy.deepcopy(after)
        return APPLIED
    if "replace_question_id" in operation:
        return _replace(questions, operation)
    if operation.get("operation") == "insert_option_before":
        return _insert_option_before(questions, operation)
    if "option_value" in operation and "field" in operation:
        return _change_option_field(questions, operation)
    if "question_id" in operation and "after" in operation and "before" in operation:
        return _change_question(questions, operation)
    if "after_question_id" in operation:
        return _insert_after(questions, operation)
    raise PatchError("patch_unsupported")


def _index(questions: list[dict], question_id: str) -> int | None:
    for position, question in enumerate(questions):
        if question.get("id") == question_id:
            return position
    return None


def _require(questions: list[dict], question_id: str) -> dict:
    position = _index(questions, question_id)
    if position is None:
        raise PatchError("patch_conflict")
    return questions[position]


def _present(questions: list[dict], new: list[dict]) -> str | None:
    """``already_applied`` when every new question is there unchanged, ``None`` when none is."""

    found = [_index(questions, question["id"]) for question in new]
    if all(position is None for position in found):
        return None
    if all(position is not None for position in found) and all(
        questions[position] == question for position, question in zip(found, new, strict=True)
    ):
        return ALREADY_APPLIED
    raise PatchError("patch_conflict")


def _replace(questions: list[dict], operation: Mapping[str, Any]) -> str:
    new = _new_questions(operation)
    position = _index(questions, operation["replace_question_id"])
    if position is None:
        if _present(questions, new) == ALREADY_APPLIED:
            return ALREADY_APPLIED
        raise PatchError("patch_conflict")
    if questions[position].get("prompt") != operation.get("expected_prompt"):
        raise PatchError("patch_conflict")
    if any(_index(questions, question["id"]) not in (None, position) for question in new):
        raise PatchError("patch_conflict")
    questions[position : position + 1] = copy.deepcopy(new)
    return APPLIED


def _insert_after(questions: list[dict], operation: Mapping[str, Any]) -> str:
    new = _new_questions(operation)
    if _present(questions, new) == ALREADY_APPLIED:
        return ALREADY_APPLIED
    anchor = _index(questions, operation["after_question_id"])
    if anchor is None:
        raise PatchError("patch_conflict")
    questions[anchor + 1 : anchor + 1] = copy.deepcopy(new)
    return APPLIED


def _option_pairs(options: list[dict]) -> list[tuple[str, str]]:
    return [(option.get("value"), option.get("label")) for option in options]


def _change_question(questions: list[dict], operation: Mapping[str, Any]) -> str:
    question = _require(questions, operation["question_id"])
    before, after = operation["before"], operation["after"]
    current = (question.get("prompt"), _option_pairs(question.get("options") or []))
    if current == (after.get("prompt"), _option_pairs(after.get("options") or [])):
        return ALREADY_APPLIED
    if current != (before.get("prompt"), _option_pairs(before.get("options") or [])):
        raise PatchError("patch_conflict")
    question["prompt"] = after["prompt"]
    question["options"] = copy.deepcopy(after["options"])
    return APPLIED


def _insert_option_before(questions: list[dict], operation: Mapping[str, Any]) -> str:
    options = _require(questions, operation["question_id"]).get("options") or []
    option = operation["option"]
    for existing in options:
        if existing.get("value") == option["value"]:
            if existing.get("label") != option["label"]:
                raise PatchError("patch_conflict")
            return ALREADY_APPLIED
    for position, existing in enumerate(options):
        if existing.get("value") == operation["before_value"]:
            options.insert(position, copy.deepcopy(option))
            return APPLIED
    raise PatchError("patch_conflict")


def _change_option_field(questions: list[dict], operation: Mapping[str, Any]) -> str:
    options = _require(questions, operation["question_id"]).get("options") or []
    for option in options:
        if option.get("value") == operation["option_value"]:
            if option.get(operation["field"]) == operation["after"]:
                return ALREADY_APPLIED
            if option.get(operation["field"]) != operation["before"]:
                raise PatchError("patch_conflict")
            option[operation["field"]] = operation["after"]
            return APPLIED
    raise PatchError("patch_conflict")


_TEXT_FIELDS = ("intro", "thanks")


def _change_definition_field(definition: dict, operation: Mapping[str, Any]) -> str:
    field = operation["definition_field"]
    if field not in _TEXT_FIELDS:
        raise PatchError("patch_unsupported")
    if definition.get(field) == operation["after"]:
        return ALREADY_APPLIED
    if definition.get(field) != operation["before"]:
        raise PatchError("patch_conflict")
    definition[field] = operation["after"]
    return APPLIED
