"""Studio pages: create, edit and preview the draft, publish, close, read aggregate counts."""

import json

from django.contrib.auth.decorators import user_passes_test
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from accounts.navigation import can_access_course_studio

from . import services
from .definition import clean_contact, clean_submission, resolve_definition
from .models import Survey
from .views import render_form

staff_required = user_passes_test(can_access_course_studio, login_url="/accounts/login/")


def _detail(slug):
    return HttpResponseRedirect(reverse("studio:survey-detail", args=[slug]))


@staff_required
@require_http_methods(["GET", "HEAD", "POST"])
def survey_list(request):
    error = ""
    if request.method == "POST":
        slug, title = request.POST.get("slug", "").strip(), request.POST.get("title", "").strip()
        from django.core.validators import validate_slug

        try:
            validate_slug(slug)
            if not title or len(slug) > 80 or Survey.objects.filter(slug=slug).exists():
                raise ValueError
        except Exception:
            error = "Use a title and a unique slug of letters, digits, hyphens or underscores."
        else:
            services.create_survey(slug=slug, title=title)
            return _detail(slug)
    return render(
        request,
        "studio/surveys.html",
        {"surveys": Survey.objects.all(), "error": error},
        status=400 if error else 200,
    )


@staff_required
@require_http_methods(["GET", "HEAD", "POST"])
def survey_detail(request, slug):
    survey = get_object_or_404(Survey, slug=slug)
    problems: list[str] = []
    text = None
    if request.method == "POST":
        text = request.POST.get("definition", "")
        try:
            definition = json.loads(text)
        except ValueError:
            problems = ["The definition is not valid JSON."]
        else:
            problems = services.save_draft(survey, definition)
            if not problems:
                return _detail(slug)
    else:
        problems = services.validate(survey.draft_definition) if survey.draft_definition else []
    if text is None:
        text = json.dumps(survey.draft_definition, indent=2, ensure_ascii=False)
    return render(
        request,
        "studio/survey_detail.html",
        {
            "survey": survey,
            "definition_text": text,
            "problems": problems,
            "stats": services.aggregate(survey),
            "error": request.GET.get("error", ""),
        },
        status=400 if request.method == "POST" and problems else 200,
    )


@staff_required
@require_POST
def survey_action(request, slug, action):
    survey = get_object_or_404(Survey, slug=slug)
    try:
        if action == "publish":
            services.publish(survey)
        elif action == "close":
            services.close(survey)
        elif action == "reopen":
            services.reopen(survey)
        else:
            return HttpResponseRedirect(reverse("studio:survey-list"))
    except services.SurveyError as error:
        return HttpResponseRedirect(f"{reverse('studio:survey-detail', args=[slug])}?error={error}")
    return _detail(slug)


@staff_required
@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def survey_preview(request, slug):
    """The draft, drawn by the public take template, for staff only.

    A POST runs the same server validation as the public page and redraws the
    form with its errors, or with a "passed" note. It never stores anything:
    no response, no draft change, no version.
    """
    survey = get_object_or_404(Survey, slug=slug)
    draft = survey.draft_definition
    preview = {"preview": True}
    if not isinstance(draft, dict) or not draft.get("questions"):
        return render_form(
            request,
            survey,
            {"questions": []},
            posted=None,
            errors={},
            contact_error="",
            preview_state="empty",
            **preview,
        )
    problems = services.validate(draft)
    if problems:
        return render_form(
            request,
            survey,
            {"questions": [], "intro": draft.get("intro", "")},
            posted=None,
            errors={},
            contact_error="",
            preview_state="invalid",
            draft_problems=[{"field": "", "message": p} for p in problems],
            **preview,
        )
    definition = resolve_definition(draft)
    if request.method != "POST":
        return render_form(
            request, survey, definition, posted=None, errors={}, contact_error="", **preview
        )
    _answers, errors = clean_submission(definition, request.POST)
    _email, contact_error = clean_contact(definition, request.POST)
    return render_form(
        request,
        survey,
        definition,
        posted=request.POST,
        errors=errors,
        contact_error=contact_error,
        preview_checked=not errors and not contact_error,
        **preview,
    )
