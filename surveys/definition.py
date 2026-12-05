"""Survey definition schema, branching and server-side answer validation.

A definition is plain JSON::

    {"intro": "...", "thanks": "...",
     "questions": [{"id": "role", "type": "single", "prompt": "...",
                    "required": true, "options": [{"value": "ds", "label": "..."}],
                    "show_if": {"question": "other_q", "equals": ["x"]}}]}

Types: single, multiple, text, long_text, scale, number. ``show_if`` may only
refer to an earlier single/multiple question, so branching is acyclic.
Answers to hidden questions are discarded, never stored.

A single question may take its options from a shared site list instead of
listing them: ``{"type": "single", "options_source": "countries"}`` is the
site's one country list (``core.countries.ordered_countries()``, the order the
registration form uses) and renders as the registration country dropdown. The
draft keeps only the reference; ``resolve_definition`` fills the options in, and
publishing freezes the resolved options into the version, so a published
version never changes under its responses.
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
COUNTRIES_SOURCE = "countries"
OPTION_SOURCES = (COUNTRIES_SOURCE,)


def _source_options(source: str) -> list[dict[str, str]]:
    from core.countries import ordered_countries

    return [{"value": country, "label": country} for country in ordered_countries()]


def resolve_definition(definition: Any) -> Any:
    """Copy of ``definition`` with every ``options_source`` filled in from its list.

    Anything malformed is returned untouched for ``validate_definition`` to report.
    """
    if not isinstance(definition, dict) or not isinstance(definition.get("questions"), list):
        return definition
    questions = []
    for question in definition["questions"]:
        if (
            isinstance(question, dict)
            and question.get("type") == "single"
            and question.get("options_source") in OPTION_SOURCES
        ):
            question = {**question, "options": _source_options(question["options_source"])}
        questions.append(question)
    return {**definition, "questions": questions}


def is_country_question(question: Mapping[str, Any]) -> bool:
    return question.get("options_source") == COUNTRIES_SOURCE


def validate_definition(definition: Any) -> list[str]:
    """Return human-readable problems; an empty list means publishable."""
    if not isinstance(definition, dict):
        return ["The definition must be a JSON object."]
    definition = resolve_definition(definition)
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
        source = question.get("options_source")
        if source is not None and (qtype != "single" or source not in OPTION_SOURCES):
            problems.append(
                f"{label}: options_source must be one of {', '.join(OPTION_SOURCES)}"
                " on a single question."
            )
        if qtype in CHOICE_TYPES:
            options = question.get("options")
            values = (
                [o.get("value") for o in options if isinstance(o, dict)]
                if isinstance(options, list)
                else []
            )
            if (
                not isinstance(options, list)
                or not 1 <= len(options) <= (len(options) if source else MAX_OPTIONS)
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
    problems += _contact_problems(definition.get("contact"))
    return problems


CONTACT_PURPOSES = ("results_update", "raffle")


def _contact_problems(contact: Any) -> list[str]:
    """``contact`` is optional: one address field with one declared purpose."""
    if contact is None:
        return []
    if not isinstance(contact, dict) or contact.get("purpose") not in CONTACT_PURPOSES:
        return [f"contact.purpose must be one of {', '.join(CONTACT_PURPOSES)}."]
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
    if qtype == "single" and is_country_question(question):
        # The registration form's rule and message: a typed value must be a listed
        # country. The list is the one frozen into this version (resolve_definition).
        country = raw.strip()
        if not country or country in {o["value"] for o in question["options"]}:
            return country, ""
        return None, "Select a valid country."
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


def clean_contact(definition: Mapping[str, Any], post: Any) -> tuple[str, str]:
    """Optional address on the response: ``(email, error)``; blank is fine."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    if not definition.get("contact"):
        return "", ""
    value = (post.get("contact_email") or "").strip()
    if not value:
        return "", ""
    try:
        validate_email(value)
    except ValidationError:
        return "", "Enter a valid email address or leave it blank."
    return value.lower(), ""
