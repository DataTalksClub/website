"""Survey definition schema, branching and server-side answer validation.

A definition is plain JSON::

    {"intro": "...", "thanks": "...",
     "questions": [{"id": "role", "type": "single", "prompt": "...",
                    "required": true, "options": [{"value": "ds", "label": "..."}],
                    "show_if": {"question": "other_q", "equals": ["x"]}}]}

Types: single, multiple, text, long_text, scale, number. ``show_if`` may only
refer to an earlier single/multiple question, so branching is acyclic.
Answers to hidden questions are discarded, never stored.
"""

import re
from collections.abc import Mapping
from typing import Any

QUESTION_TYPES = ("single", "multiple", "text", "long_text", "scale", "number")
CHOICE_TYPES = ("single", "multiple")
MAX_QUESTIONS = 100
MAX_OPTIONS = 60
MAX_TEXT = 300
MAX_LONG_TEXT = 4000
_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def validate_definition(definition: Any) -> list[str]:
    """Return human-readable problems; an empty list means publishable."""
    if not isinstance(definition, dict):
        return ["The definition must be a JSON object."]
    problems: list[str] = []
    questions = definition.get("questions")
    if not isinstance(questions, list) or not questions:
        return ["Add at least one question."]
    if len(questions) > MAX_QUESTIONS:
        return [f"Use at most {MAX_QUESTIONS} questions."]
    seen: dict[str, dict] = {}
    for position, question in enumerate(questions, start=1):
        label = f"Question {position}"
        if not isinstance(question, dict):
            problems.append(f"{label} must be an object.")
            continue
        qid = question.get("id")
        if not isinstance(qid, str) or not _ID.match(qid):
            problems.append(f"{label}: id must be lowercase letters, digits and underscores.")
            continue
        label = f"Question '{qid}'"
        if qid in seen:
            problems.append(f"{label}: duplicate id.")
        qtype = question.get("type")
        if qtype not in QUESTION_TYPES:
            problems.append(f"{label}: type must be one of {', '.join(QUESTION_TYPES)}.")
        if not str(question.get("prompt", "")).strip():
            problems.append(f"{label}: prompt is required.")
        if qtype in CHOICE_TYPES:
            options = question.get("options")
            values = (
                [o.get("value") for o in options if isinstance(o, dict)]
                if isinstance(options, list)
                else []
            )
            if (
                not isinstance(options, list)
                or not 1 <= len(options) <= MAX_OPTIONS
                or len(values) != len(options)
                or not all(isinstance(v, str) and v for v in values)
                or len(set(values)) != len(values)
                or not all(str(o.get("label", "")).strip() for o in options)
            ):
                problems.append(f"{label}: needs unique options with a value and a label.")
        max_choices = question.get("max_choices")
        if max_choices is not None and (
            qtype != "multiple" or not isinstance(max_choices, int) or max_choices < 1
        ):
            problems.append(
                f"{label}: max_choices must be a positive integer on a multiple question."
            )
        if qtype == "scale":
            lo, hi = question.get("min", 1), question.get("max", 5)
            if not (isinstance(lo, int) and isinstance(hi, int) and 0 <= lo < hi <= 10):
                problems.append(f"{label}: scale needs integer min < max within 0-10.")
        show_if = question.get("show_if")
        if show_if is not None:
            source = seen.get(str(show_if.get("question"))) if isinstance(show_if, dict) else None
            equals = show_if.get("equals") if isinstance(show_if, dict) else None
            if source is None or source.get("type") not in CHOICE_TYPES:
                problems.append(f"{label}: show_if must refer to an earlier choice question.")
            else:
                allowed = {o.get("value") for o in source.get("options", [])}
                if not isinstance(equals, list) or not equals or not set(equals) <= allowed:
                    problems.append(f"{label}: show_if equals must list that question's values.")
        seen.setdefault(qid, question)
    problems += _follow_up_problems(definition.get("follow_ups", []))
    return problems


FOLLOW_UP_PURPOSES = ("results_update", "raffle")


def _follow_up_problems(follow_ups: Any) -> list[str]:
    if not isinstance(follow_ups, list):
        return ["follow_ups must be a list."]
    purposes = [f.get("purpose") if isinstance(f, dict) else None for f in follow_ups]
    if not set(purposes) <= set(FOLLOW_UP_PURPOSES) or len(set(purposes)) != len(purposes):
        return [f"follow_ups: use each purpose once from {', '.join(FOLLOW_UP_PURPOSES)}."]
    return []


def _selected(answers: Mapping[str, Any], qid: str) -> set[str]:
    value = answers.get(qid)
    if isinstance(value, list):
        return set(value)
    return {value} if isinstance(value, str) else set()


def is_visible(question: Mapping[str, Any], answers: Mapping[str, Any]) -> bool:
    show_if = question.get("show_if")
    if not show_if:
        return True
    return bool(_selected(answers, show_if["question"]) & set(show_if["equals"]))


def clean_submission(definition: Mapping[str, Any], post: Any) -> tuple[dict, dict[str, str]]:
    """Validate a POST/QueryDict against the definition.

    Returns ``(answers, errors)``. Unknown fields are ignored; hidden questions
    are dropped even when a client sent them.
    """
    answers: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for question in definition["questions"]:
        qid, qtype = question["id"], question["type"]
        if not is_visible(question, answers):
            continue
        key = f"q_{qid}"
        raw = post.getlist(key) if qtype == "multiple" else (post.get(key) or "")
        value, error = _clean_value(question, qtype, raw)
        if error:
            errors[qid] = error
        elif value not in (None, "", []):
            answers[qid] = value
        elif question.get("required"):
            errors[qid] = "This question is required."
    return answers, errors


def _clean_value(question: Mapping[str, Any], qtype: str, raw: Any) -> tuple[Any, str]:
    if qtype in ("text", "long_text"):
        text = raw.strip()
        limit = MAX_TEXT if qtype == "text" else MAX_LONG_TEXT
        return (text, "") if len(text) <= limit else (None, f"Use at most {limit} characters.")
    if qtype == "single":
        values = {o["value"] for o in question["options"]}
        return (raw, "") if raw in values or not raw else (None, "Choose one of the options.")
    if qtype == "multiple":
        values = {o["value"] for o in question["options"]}
        picked = list(dict.fromkeys(raw))
        if not set(picked) <= values:
            return None, "Choose from the options."
        max_picked: int = question.get("max_choices") or 0
        if max_picked and len(picked) > max_picked:
            return None, f"Choose at most {max_picked}."
        return picked, ""
    if qtype == "scale":
        lo, hi = question.get("min", 1), question.get("max", 5)
        if not raw:
            return None, ""
        return (
            (int(raw), "")
            if raw.isdigit() and lo <= int(raw) <= hi
            else (None, f"Choose a number from {lo} to {hi}.")
        )
    if not raw.strip():
        return None, ""
    try:
        number = int(raw.strip())
    except ValueError:
        return None, "Enter a whole number."
    return (number, "") if abs(number) <= 10**9 else (None, "That number is too large.")


def tally(
    definition: Mapping[str, Any], answer_rows: list[Mapping[str, Any]], *, min_count: int = 0
) -> list[dict]:
    """Aggregate counts for choice and scale questions; free text is never exposed.

    With ``min_count`` (public pages) options chosen fewer times are folded into
    one "Other (fewer than N each)" row so a rare answer cannot single anyone out.
    """
    result = []
    for question in definition["questions"]:
        if question["type"] not in (*CHOICE_TYPES, "scale"):
            continue
        qid = question["id"]
        if question["type"] == "scale":
            keys = [
                (str(n), str(n)) for n in range(question.get("min", 1), question.get("max", 5) + 1)
            ]
        else:
            keys = [(o["value"], o["label"]) for o in question["options"]]
        counts = dict.fromkeys((k for k, _ in keys), 0)
        answered = 0
        for row in answer_rows:
            if qid not in row:
                continue
            answered += 1
            chosen = row[qid] if isinstance(row[qid], list) else [row[qid]]
            for item in chosen:
                if str(item) in counts:
                    counts[str(item)] += 1
        rows: list[dict[str, Any]] = [{"label": label, "count": counts[key]} for key, label in keys]
        if min_count:
            small = [r for r in rows if 0 < r["count"] < min_count]
            rows = [r for r in rows if r["count"] >= min_count]
            if small:
                rows.append(
                    {
                        "label": f"Other (fewer than {min_count} each)",
                        "count": sum(r["count"] for r in small),
                    }
                )
            rows.sort(key=lambda r: -r["count"])
        result.append({"id": qid, "prompt": question["prompt"], "answered": answered, "rows": rows})
    return result


def clean_follow_ups(
    definition: Mapping[str, Any], post: Any
) -> tuple[list[tuple[str, str]], dict]:
    """Optional contacts: ``[(purpose, email)]``. Blank is fine; a bad email is an error."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    contacts, errors = [], {}
    for follow_up in definition.get("follow_ups", []):
        if follow_up.get("after_submit"):
            continue
        purpose = follow_up["purpose"]
        value = (post.get(f"contact_{purpose}") or "").strip()
        if not value:
            continue
        try:
            validate_email(value)
        except ValidationError:
            errors[purpose] = "Enter a valid email address or leave it blank."
        else:
            contacts.append((purpose, value.lower()))
    return contacts, errors


def clean_contact(post: Any, purpose: str) -> tuple[str, str]:
    """One email for the after-submit opt-in; returns ``(email, error)``."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    value = (post.get(f"contact_{purpose}") or "").strip()
    try:
        validate_email(value)
    except ValidationError:
        return "", "Enter a valid email address."
    return value.lower(), ""
