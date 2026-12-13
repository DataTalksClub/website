"""Survey definition schema, branching and server-side answer validation.

A definition is plain JSON::

    {"intro": "...", "thanks": "...",
     "questions": [{"id": "role", "type": "single", "prompt": "...",
                    "required": true, "options": [{"value": "ds", "label": "..."}],
                    "show_if": {"question": "other_q", "equals": ["x"]}}]}

Types: single, multiple, text, long_text, scale, number. ``show_if`` is one
branch condition. ``show_if_any`` is a list of conditions in the same format,
and shows the question when at least one matches. Conditions may only refer
to earlier single/multiple questions, so branching is acyclic. Answers to
hidden questions are discarded, never stored. A number question can set an
integer ``min``, such as zero for a count.

A single question may take its options from a shared site list instead of
listing them: ``{"type": "single", "options_source": "countries"}`` is the
site's one country list (``core.countries.ordered_countries()``, the order the
registration form uses) and renders as the registration country dropdown. The
draft keeps only the reference; ``resolve_definition`` fills the options in, and
publishing freezes the resolved options into the version, so a published
version never changes under its responses.

``{"type": "single", "free_entry": true, "options": [...]}`` is a single answer
whose options are suggestions: it renders as the same dropdown, and a person
may pick one or write their own (at most ``MAX_TEXT`` characters). A typed
answer equal to an option, ignoring case, is stored as that option's value.
Written-in answers are never shown; results count them as one row.

An option of a single or multiple question may carry ``"specify": true`` (an
"Other"): choosing it reveals a short text box, stored as ``"<id>.specify"``
next to the answer (optional, at most ``MAX_TEXT`` characters, never shown).

An option displayed as a radio button or checkbox may carry a site-relative
``"info_path"`` such as ``"/courses/de-zoomcamp"``. The link is a separate
control and does not change the stored answer.

A question may open a titled part of the form with ``"section": "<title>"``; the
title shows and hides with the question, so a branch reads as its own section.

An option of a multiple question may carry ``"exclusive": true`` ("None", "Not
sure", "I haven't participated yet"): it cannot be chosen together with any
other option. The server refuses the combination and the page unticks the
others when it is ticked (issue #596, item 7).

A question may declare ``"profile_field": "<field>"``: its answer goes to the
respondent's member profile (``PROFILE_FIELDS``), and a signed-in respondent
whose profile already holds that value is not asked it again. Each field
accepts only a question whose answers fit the profile's own vocabulary.
"""

import re
from collections.abc import Mapping
from typing import Any

QUESTION_TYPES = ("single", "multiple", "text", "long_text", "scale", "number")
CHOICE_TYPES = ("single", "multiple")
MAX_QUESTIONS = 100
MAX_OPTIONS = 60
MAX_TEXT = 300
_OPTION_INFO_PATH = re.compile(r"/[A-Za-z0-9][A-Za-z0-9/_-]*")
#: profile field -> the profile's own vocabulary for it, or None for free text
#: (``courses.models.learner_profile.LearnerProfile``).  The country question
#: must use the site country list; years of experience the registration's codes.
PROFILE_FIELDS: dict[str, frozenset[str] | None] = {
    "country": None,
    "company_name": None,
    "years_experience": frozenset({"lt1", "1_3", "3_6", "6plus"}),
}
MAX_LONG_TEXT = 4000
MAX_NUMBER = 10**9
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


def is_free_entry_question(question: Mapping[str, Any]) -> bool:
    return question.get("type") == "single" and question.get("free_entry") is True


def option_info_path(value: Any) -> str:
    """Return a local path usable in an option link, including on old versions."""
    return value if isinstance(value, str) and _OPTION_INFO_PATH.fullmatch(value) else ""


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
        free_entry = question.get("free_entry")
        if free_entry is not None and (
            free_entry is not True or qtype != "single" or source is not None
        ):
            problems.append(
                f"{label}: free_entry must be true on a single question with its own options."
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
        specify = [o.get("specify") for o in question.get("options") or [] if isinstance(o, dict)]
        specified = [s for s in specify if s is not None]
        if specified and (
            qtype not in CHOICE_TYPES
            or source is not None
            or free_entry is not None
            or any(s is not True for s in specified)
            or len(specified) > 1
        ):
            problems.append(
                f"{label}: specify must be true on at most one option of a choice question."
            )
        info_paths = [
            option["info_path"]
            for option in question.get("options") or []
            if isinstance(option, dict) and "info_path" in option
        ]
        if info_paths and (
            qtype not in CHOICE_TYPES
            or source is not None
            or free_entry is not None
            or any(not option_info_path(path) for path in info_paths)
        ):
            problems.append(
                f"{label}: info_path must be a site path on a radio or checkbox option."
            )
        exclusive = [o for o in question.get("options") or [] if isinstance(o, dict)]
        if any(o.get("exclusive") is not None for o in exclusive) and (
            qtype != "multiple" or any(o.get("exclusive") not in (None, True) for o in exclusive)
        ):
            problems.append(f"{label}: exclusive must be true on options of a multiple question.")
        problems += _profile_field_problems(label, question)
        section = question.get("section")
        if section is not None and not (isinstance(section, str) and section.strip()):
            problems.append(f"{label}: section must be a non-empty title.")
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
        if qtype == "number" and "min" in question:
            minimum = question["min"]
            if type(minimum) is not int or abs(minimum) > MAX_NUMBER:
                problems.append(f"{label}: number min must be an integer within ±{MAX_NUMBER}.")
        problems += _branch_problems(label, question, seen)
        seen.setdefault(qid, question)
    problems += _contact_problems(definition.get("contact"))
    return problems


def _branch_problems(label, question, earlier):
    single = question.get("show_if")
    alternatives = question.get("show_if_any")
    if single is not None and alternatives is not None:
        return [f"{label}: use either show_if or show_if_any."]
    if alternatives is not None and not (isinstance(alternatives, list) and alternatives):
        return [f"{label}: show_if_any must be a non-empty list of conditions."]

    key = "show_if_any" if alternatives is not None else "show_if"
    problems = []
    for condition in branch_conditions(question):
        qid = condition.get("question") if isinstance(condition, dict) else None
        source = earlier.get(qid) if isinstance(qid, str) else None
        if source is None or source.get("type") not in CHOICE_TYPES:
            problems.append(f"{label}: {key} must refer to an earlier choice question.")
            continue
        allowed = [
            option.get("value")
            for option in source.get("options") or []
            if isinstance(option, dict)
        ]
        equals = condition.get("equals")
        if not isinstance(equals, list) or not equals or not all(v in allowed for v in equals):
            problems.append(f"{label}: {key} equals must list that question's values.")
    return problems


def _profile_field_problems(label: str, question: Mapping[str, Any]) -> list[str]:
    field = question.get("profile_field")
    if field is None:
        return []
    if field not in PROFILE_FIELDS:
        return [f"{label}: profile_field must be one of {', '.join(PROFILE_FIELDS)}."]
    if field == "country":
        ok = is_country_question(question)
    elif PROFILE_FIELDS[field] is None:
        ok = question.get("type") == "text" or is_free_entry_question(question)
    else:
        values = {o.get("value") for o in question.get("options") or [] if isinstance(o, dict)}
        allowed: set[Any] = set(PROFILE_FIELDS[field] or ())
        ok = question.get("type") == "single" and bool(values) and values <= allowed
    if not ok:
        return [f"{label}: its answers do not fit the profile's {field}."]
    return []


def profile_questions(definition: Mapping[str, Any]) -> dict[str, str]:
    """question id -> profile field, for the questions that feed the profile."""
    return {
        q["id"]: q["profile_field"]
        for q in definition.get("questions", [])
        if q.get("profile_field") in PROFILE_FIELDS
    }


def exclusive_values(question: Mapping[str, Any]) -> list[str]:
    return [o["value"] for o in question.get("options") or [] if o.get("exclusive")]


CONTACT_PURPOSES = ("results_update", "raffle", "results_testimonial")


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


def branch_conditions(question: Mapping[str, Any]) -> list[dict]:
    """The conditions that can make a branched question visible."""
    if question.get("show_if_any") is not None:
        return question["show_if_any"]
    if question.get("show_if") is not None:
        return [question["show_if"]]
    return []


def is_visible(question: Mapping[str, Any], answers: Mapping[str, Any]) -> bool:
    conditions = branch_conditions(question)
    return not conditions or any(
        _selected(answers, condition["question"]) & set(condition["equals"])
        for condition in conditions
    )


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
            note, note_error = _clean_specify(question, value, post.get(f"{key}_specify") or "")
            if note_error:
                errors[qid] = note_error
            elif note:
                answers[f"{qid}.specify"] = note
        elif question.get("required"):
            errors[qid] = "This question is required."
    return answers, errors


def _clean_specify(question: Mapping[str, Any], value: Any, raw: str) -> tuple[str, str]:
    """The "Other: please specify" text, kept only when that option is chosen."""
    chosen = value if isinstance(value, list) else [value]
    if not any(
        o.get("specify") is True and o["value"] in chosen for o in question.get("options") or []
    ):
        return "", ""
    text = raw.strip()
    if len(text) > MAX_TEXT:
        return "", f"Use at most {MAX_TEXT} characters."
    return text, ""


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
    if qtype == "single" and is_free_entry_question(question):
        text = raw.strip()
        if len(text) > MAX_TEXT:
            return None, f"Use at most {MAX_TEXT} characters."
        for option in question["options"]:
            if text.casefold() in (option["value"].casefold(), option["label"].casefold()):
                return option["value"], ""
        return text, ""
    if qtype == "single":
        values = {o["value"] for o in question["options"]}
        return (raw, "") if raw in values or not raw else (None, "Choose one of the options.")
    if qtype == "multiple":
        values = {o["value"] for o in question["options"]}
        picked = list(dict.fromkeys(raw))
        if not set(picked) <= values:
            return None, "Choose from the options."
        exclusive = [
            o["label"] for o in question["options"] if o.get("exclusive") and o["value"] in picked
        ]
        if exclusive and len(picked) > 1:
            return None, f"“{exclusive[0]}” cannot be combined with other answers."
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
    if abs(number) > MAX_NUMBER:
        return None, "That number is too large."
    minimum = question.get("min")
    if minimum is not None and number < minimum:
        return None, f"Enter a whole number of at least {minimum}."
    return number, ""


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
        if is_free_entry_question(question):
            written = answered - sum(counts.values())
            rows.append({"label": "Something else (written in)", "count": written})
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
