"""Public survey taking: no account, no cookies set, no third-party scripts."""

import uuid

from django.http import Http404, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import services
from .definition import clean_contact, clean_follow_ups, clean_submission, is_visible, tally
from .models import Survey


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
        rows.append(
            {
                **question,
                "field": key,
                "value": value,
                "selected": selected,
                "error": errors.get(question["id"], ""),
                "scale_values": list(range(question.get("min", 1), question.get("max", 5) + 1))
                if question["type"] == "scale"
                else [],
                "visible": is_visible(question, answers) if posted is not None else True,
            }
        )
        if posted is not None and selected - {""}:
            answers[question["id"]] = sorted(selected - {""})
    return rows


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
    errors: dict[str, str] = {}
    contact_errors: dict[str, str] = {}
    posted = None
    token = uuid.uuid4()
    if request.method == "POST":
        posted = request.POST
        try:
            token = uuid.UUID(posted.get("submission_token", ""))
        except ValueError:
            token = uuid.uuid4()
        answers, errors = clean_submission(definition, posted)
        contacts, contact_errors = clean_follow_ups(definition, posted)
        if not errors and not contact_errors:
            services.submit(version, token, answers, contacts)
            return HttpResponseRedirect(reverse("surveys:thanks", args=[slug]))
    return render(
        request,
        "surveys/take.html",
        {
            "survey": survey,
            "definition": definition,
            "questions": _form_questions(definition, posted, errors),
            "errors": errors,
            "contact_errors": contact_errors,
            "follow_ups": [
                {
                    **f,
                    "field": f"contact_{f['purpose']}",
                    "value": posted.get(f"contact_{f['purpose']}", "") if posted else "",
                }
                for f in definition.get("follow_ups", [])
                if not f.get("after_submit")
            ],
            "token": token,
        },
        status=400 if errors or contact_errors else 200,
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def thanks(request, slug):
    survey = get_object_or_404(Survey, slug=slug)
    version = survey.live_version
    if survey.status == Survey.Status.DRAFT or version is None:
        raise Http404
    offer = next(
        (f for f in version.definition.get("follow_ups", []) if f.get("after_submit")), None
    )
    context = {
        "survey": survey,
        "message": version.definition.get("thanks", ""),
        "offer": offer,
        "saved": False,
        "error": "",
    }
    if request.method == "POST" and offer and survey.status == Survey.Status.OPEN:
        email, error = clean_contact(request.POST, offer["purpose"])
        if error:
            context["error"] = error
        else:
            services.add_contact(version, offer["purpose"], email)
            context["saved"] = True
    return render(request, "surveys/thanks.html", context, status=400 if context["error"] else 200)


PUBLIC_MIN_COUNT = 5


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
