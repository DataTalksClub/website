"""Public survey taking and editing: no account, no email required, no third-party scripts.

A respondent who wants to change an answer later keeps a private link whose token is
generated server-side and shown once; only its SHA-256 digest is stored.
"""

import uuid

from django.http import Http404, HttpResponse
from django.http.request import QueryDict
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.countries import country_combobox_widget

from . import services
from .definition import (
    clean_contact,
    clean_submission,
    is_country_question,
    is_free_entry_question,
    is_visible,
    tally,
)
from .models import Survey

PUBLIC_MIN_COUNT = 5


def _private(response: HttpResponse) -> HttpResponse:
    """Pages that carry or are reached by a private link must not leak it onward.

    ``strict-origin`` sends at most the bare origin, never the path that holds the
    edit token. Not ``no-referrer``: under it a browser posts the page's own form
    with ``Origin: null``, which Django's CSRF origin check refuses (403), so the
    form could not be submitted from a real browser.
    """
    response["Referrer-Policy"] = "strict-origin"
    response["X-Robots-Tag"] = "noindex"
    return response


def _country_input(question, key, value, error):
    """The registration country dropdown's input, with the same ARIA wiring.

    The widget is ``core.countries.country_combobox_widget()`` and the
    relationships mirror ``{% accessible_widget %}``, so the input registration
    renders and this one differ only in name, id and value.
    """
    attrs: dict[str, str | bool] = {"id": key}
    if error:
        attrs.update(
            {
                "aria-describedby": f"{key}-error",
                "aria-invalid": "true",
                "aria-errormessage": f"{key}-error",
            }
        )
    if question.get("required"):
        attrs["required"] = True
    if is_free_entry_question(question):
        # The same dropdown, offering the options as suggestions: nothing is
        # pre-highlighted and the typed text stands (country_combobox.js).
        attrs.update(
            {
                "autocomplete": "off",
                "placeholder": question.get("placeholder") or "Start typing or write your own",
                "data-combobox-id": key,
                "data-combobox-free-entry": True,
            }
        )
    return country_combobox_widget().render(key, value, attrs=attrs)


def _form_questions(definition, posted, errors):
    """View-model: each question with its current value, selected set and error."""
    rows = []
    answers: dict[str, list[str]] = {}
    for question in definition["questions"]:
        key = f"q_{question['id']}"
        if question["type"] == "multiple":
            selected = set(posted.getlist(key)) if posted is not None else set()
        else:
            selected = {posted.get(key, "")} if posted is not None else set()
        value = "" if posted is None else posted.get(key, "")
        error = errors.get(question["id"], "")
        country = is_country_question(question)
        suggest = is_free_entry_question(question)
        rows.append(
            {
                **question,
                "field": key,
                "value": value,
                "selected": selected,
                "error": error,
                "country": country,
                "suggest": suggest,
                "specify_value": "" if posted is None else posted.get(f"{key}_specify", ""),
                "suggestions": [o["value"] for o in question["options"]] if suggest else [],
                "country_input": (
                    _country_input(question, key, value, error) if country or suggest else ""
                ),
                "scale_values": list(range(question.get("min", 1), question.get("max", 5) + 1))
                if question["type"] == "scale"
                else [],
                "visible": is_visible(question, answers) if posted is not None else True,
            }
        )
        if posted is not None and selected - {""}:
            answers[question["id"]] = sorted(selected - {""})
    return rows


def _error_items(questions, contact_error):
    items = [
        {"field": f"{q['field']}-group", "message": f"{q['prompt']}: {q['error']}"}
        for q in questions
        if q["error"]
    ]
    if contact_error:
        items.append({"field": "contact_email", "message": contact_error})
    return items


def _prefill(definition, response) -> QueryDict:
    posted = QueryDict(mutable=True)
    for question in definition["questions"]:
        value = response.answers.get(question["id"])
        if value is None:
            continue
        if isinstance(value, list):
            posted.setlist(f"q_{question['id']}", [str(v) for v in value])
        else:
            posted[f"q_{question['id']}"] = str(value)
        note = response.answers.get(f"{question['id']}.specify")
        if note:
            posted[f"q_{question['id']}_specify"] = str(note)
    if response.contact_email:
        posted["contact_email"] = response.contact_email
    return posted


def render_form(request, survey, definition, *, posted, errors, contact_error, **extra):
    """The take template, for a respondent (take, edit) or for staff (preview)."""
    questions = _form_questions(definition, posted, errors)
    context = {
        "survey": survey,
        "definition": definition,
        "questions": questions,
        "errors": errors,
        "error_items": _error_items(questions, contact_error),
        "contact": definition.get("contact"),
        # A signed-in person finds their account address already in the optional
        # field; they can clear it. A posted form keeps exactly what was sent.
        "contact_value": posted.get("contact_email", "")
        if posted is not None
        else (request.user.email if request.user.is_authenticated else ""),
        "contact_error": contact_error,
        # The version's frozen country list: what the dropdown offers is exactly
        # what the server accepts (equal to ordered_countries() when published).
        "country_options": next(
            ([o["value"] for o in q["options"]] for q in questions if q["country"]), None
        ),
        "uses_combobox": any(q["country"] or q["suggest"] for q in questions),
        **extra,
    }
    status = 400 if errors or contact_error else 200
    return _private(render(request, "surveys/take.html", context, status=status))


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def take(request, slug):
    survey = get_object_or_404(Survey, slug=slug)
    version = survey.live_version
    if survey.status == Survey.Status.DRAFT or version is None:
        raise Http404
    if survey.status == Survey.Status.CLOSED:
        return render(request, "surveys/closed.html", {"survey": survey})
    definition = version.definition
    if request.method != "POST":
        return render_form(
            request,
            survey,
            definition,
            posted=None,
            errors={},
            contact_error="",
            token=uuid.uuid4(),
        )
    posted = request.POST
    try:
        token = uuid.UUID(posted.get("submission_token", ""))
    except ValueError:
        token = uuid.uuid4()
    answers, errors = clean_submission(definition, posted)
    email, contact_error = clean_contact(definition, posted)
    if errors or contact_error:
        return render_form(
            request,
            survey,
            definition,
            posted=posted,
            errors=errors,
            contact_error=contact_error,
            token=token,
        )
    edit_token = services.submit(version, token, answers, email)
    # Rendered directly (not redirected) so the one-time link never goes through a URL.
    edit_url = (
        request.build_absolute_uri(reverse("surveys:edit", args=[slug, edit_token]))
        if edit_token
        else ""
    )
    return _private(
        render(
            request,
            "surveys/thanks.html",
            {
                "survey": survey,
                "message": definition.get("thanks", ""),
                "edit_url": edit_url,
                "repeat": edit_token is None,
            },
        )
    )


@never_cache
def thanks(request, slug):
    survey = get_object_or_404(Survey, slug=slug)
    version = survey.live_version
    if survey.status == Survey.Status.DRAFT or version is None:
        raise Http404
    return render(
        request,
        "surveys/thanks.html",
        {"survey": survey, "message": version.definition.get("thanks", ""), "edit_url": ""},
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def edit(request, slug, token):
    """Respondent edits their own response. Every failure is the same 404."""
    response = services.find_editable(slug, token)
    if response is None:
        raise Http404
    survey = response.version.survey
    if survey.status != Survey.Status.OPEN:
        status = 403 if request.method == "POST" else 200
        return _private(render(request, "surveys/closed.html", {"survey": survey}, status=status))
    definition = response.version.definition
    if request.method != "POST":
        return render_form(
            request,
            survey,
            definition,
            posted=_prefill(definition, response),
            errors={},
            contact_error="",
            editing=True,
        )
    answers, errors = clean_submission(definition, request.POST)
    email, contact_error = clean_contact(definition, request.POST)
    if errors or contact_error:
        return render_form(
            request,
            survey,
            definition,
            posted=request.POST,
            errors=errors,
            contact_error=contact_error,
            editing=True,
        )
    services.update_response(response, answers, email)
    return _private(
        render(
            request,
            "surveys/thanks.html",
            {
                "survey": survey,
                "message": "Your changes were saved.",
                "edit_url": "",
                "edited": True,
            },
        )
    )


@never_cache
def results(request, slug):
    """Archived aggregate results: counts only, rare options folded, no free text."""
    survey = get_object_or_404(Survey, slug=slug, results_public=True)
    version = survey.live_version
    if version is None or survey.status != Survey.Status.CLOSED:
        raise Http404
    rows = list(version.responses.values_list("answers", flat=True))
    return render(
        request,
        "surveys/results.html",
        {
            "survey": survey,
            "total": len(rows),
            "questions": tally(version.definition, rows, min_count=PUBLIC_MIN_COUNT),
            "min_count": PUBLIC_MIN_COUNT,
        },
    )
