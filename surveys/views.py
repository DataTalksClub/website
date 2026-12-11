"""Public survey taking and editing: no account required, no third-party scripts.

A respondent who wants to change an answer later keeps a private link whose token is
generated server-side and shown once; only its SHA-256 digest is stored.

Signing up to fill in (issue #596): a signed-out visitor may sign in with a
provider first, or leave an email address at the end; a signed-in respondent is
not asked what their profile already holds. ``surveys.respondents`` owns what
happens after the answers are stored; the tree page and its renders are
``surveys.tree``.
"""

import uuid

from django.contrib.auth import login
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.http.request import QueryDict
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.countries import country_combobox_widget

from . import respondents, services, tree
from .definition import (
    clean_contact,
    clean_submission,
    exclusive_values,
    is_country_question,
    is_free_entry_question,
    is_visible,
    profile_questions,
    tally,
)
from .models import COMMUNITY_SERIES, Survey, SurveyResponse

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


def _form_questions(definition, posted, errors, known=None):
    """View-model: each question with its current value, selected set and error.

    ``known`` maps the questions a signed-in respondent is not asked (their
    profile holds the answer) to that answer; those rows are marked and skipped.
    """
    known = known or {}
    profile_ids = profile_questions(definition)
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
                # "Choose up to N." unless the prompt or hint already says so.
                "limit_hint": bool(question.get("max_choices"))
                and "up to" not in f"{question['prompt']} {question.get('help', '')}".lower(),
                "field": key,
                "value": value,
                "selected": selected,
                "error": error,
                "country": country,
                "suggest": suggest,
                "known": question["id"] in known,
                "to_profile": question["id"] in profile_ids,
                "exclusive": exclusive_values(question),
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


def render_form(request, survey, definition, *, posted, errors, contact_error, known=None, **extra):
    """The take template, for a respondent (take, edit) or for staff (preview)."""
    questions = _form_questions(definition, posted, errors, known)
    context = {
        "survey": survey,
        "definition": definition,
        "questions": questions,
        "errors": errors,
        "error_items": _error_items(questions, contact_error),
        "contact": definition.get("contact"),
        # A signed-in respondent is never shown an address field: their account
        # address is used server-side. A posted form keeps exactly what was sent.
        "contact_value": posted.get("contact_email", "") if posted is not None else "",
        "contact_error": contact_error,
        # The version's frozen country list: what the dropdown offers is exactly
        # what the server accepts (equal to ordered_countries() when published).
        "country_options": next(
            ([o["value"] for o in q["options"]] for q in questions if q["country"]), None
        ),
        "uses_combobox": any((q["country"] or q["suggest"]) and not q["known"] for q in questions),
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
    user = request.user if request.user.is_authenticated else None
    known = respondents.known_profile_answers(definition, user)
    if request.method != "POST":
        return render_form(
            request,
            survey,
            definition,
            posted=None,
            errors={},
            contact_error="",
            known=known,
            token=uuid.uuid4(),
            **_respondent_context(user, None, ""),
        )
    posted = request.POST.copy()
    # What the profile already holds is the answer; the page did not ask it.
    # A profile country outside the version's list is skipped unanswered.
    for qid, value in known.items():
        if value:
            posted[f"q_{qid}"] = value
        else:
            posted.pop(f"q_{qid}", None)
    try:
        token = uuid.UUID(posted.get("submission_token", ""))
    except ValueError:
        token = uuid.uuid4()
    unanswered = {qid for qid, value in known.items() if not value}
    answers, errors = clean_submission(
        {
            **definition,
            "questions": [q for q in definition["questions"] if q["id"] not in unanswered],
        },
        posted,
    )
    certificate = posted.get("certificate") == "yes"
    name_error = ""
    if user is None:
        email, contact_error = _clean_email(posted)
        # The name the signed-out respondent typed goes on their private
        # certificate only; the public tree page stays nameless.  A page
        # loaded before this field was renamed still posts respondent_name.
        name = " ".join(
            (posted.get("certificate_name") or posted.get("respondent_name") or "").split()
        )
        if len(name) > respondents.MAX_CERTIFICATE_NAME:
            name_error = f"Use at most {respondents.MAX_CERTIFICATE_NAME} characters."
        if certificate and not email and not contact_error:
            contact_error = "Enter your email so we can send your certificate, or untick the box."
    else:
        # Never an address or a name from the form: the account's own.  An
        # account with no address it can be mailed at is not offered the box.
        address = respondents.account_address(user)
        certificate = certificate and bool(address)
        email = address if definition.get("contact") else ""
        contact_error = ""
        name = respondents.profile_full_name(user)
    if errors or contact_error or name_error:
        return render_form(
            request,
            survey,
            definition,
            posted=posted,
            errors=errors,
            contact_error=contact_error,
            known=known,
            token=token,
            **_respondent_context(user, posted, name_error),
        )
    newsletter = posted.get("newsletter") == "yes" and respondents.asks_newsletter(user)
    response, edit_token = services.submit_response(
        version,
        token,
        answers,
        email,
        newsletter_requested=newsletter,
        certificate_requested=certificate,
        certificate_name=name,
    )
    emailed = bool(edit_token) and respondents.after_submit(response, user, newsletter=newsletter)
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
                "emailed": emailed,
                "certificate_sent": emailed and response.certificate_requested,
                "confirm_pending": emailed and user is None,
                **_tree_page_context(response),
            },
        )
    )


def _respondent_context(user, posted, name_error: str) -> dict:
    """The account part of the take page: who is answering and what the end asks."""
    return {
        "respondent_user": user,
        "asks_newsletter": respondents.asks_newsletter(user),
        # Signed in: the certificate's name and address, shown, not asked.
        "profile_name": respondents.profile_full_name(user),
        "account_email": respondents.account_address(user),
        "name_value": (
            posted.get("certificate_name") or posted.get("respondent_name") or ""
            if posted is not None and user is None
            else ""
        ),
        "name_error": name_error,
        "certificate_checked": posted is not None and posted.get("certificate") == "yes",
        "newsletter_checked": posted is not None and posted.get("newsletter") == "yes",
        "show_account_choice": user is None,
    }


def _clean_email(posted) -> tuple[str, str]:
    """A signed-out respondent's optional address: ``(email, error)``; blank is fine."""
    value = (posted.get("contact_email") or "").strip()
    if not value:
        return "", ""
    try:
        validate_email(value)
    except ValidationError:
        return "", "Enter a valid email address or leave it blank."
    return value.lower(), ""


def _tree_page_context(response: SurveyResponse | None) -> dict:
    if response is None or response.share_id is None:
        return {}
    return {"tree": tree.tree_context(response), "tree_urls": tree.tree_urls(response)}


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
    # A response linked to an account keeps the account's address: the edit
    # page neither shows nor accepts one.
    contact_locked = response.user_id is not None
    if request.method != "POST":
        return render_form(
            request,
            survey,
            definition,
            posted=_prefill(definition, response),
            errors={},
            contact_error="",
            editing=True,
            contact_locked=contact_locked,
        )
    answers, errors = clean_submission(definition, request.POST)
    if contact_locked:
        email, contact_error = response.contact_email, ""
    else:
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
            contact_locked=contact_locked,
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
def directory(request):
    """The public list of community-survey editions, newest first.

    Read from the survey database on every request, so a newly published edition
    appears here without a code change.  Drafts and surveys outside the community
    series are never listed.  Only titles and states are shown: no counts.
    """
    editions = [
        {
            "survey": survey,
            "is_open": survey.status == Survey.Status.OPEN,
            "results_published": survey.status == Survey.Status.CLOSED and survey.results_public,
        }
        for survey in services.public_editions()
    ]
    return render(
        request,
        "surveys/directory.html",
        {
            "editions": editions,
            "seo_title": "Community surveys · DataTalks.Club",
            "seo_description": (
                "The DataTalks.Club community survey: take this year's edition "
                "or read the aggregate results of past editions."
            ),
            "canonical_url": f"https://datatalks.club{reverse('surveys:directory')}",
        },
    )


@require_safe
def results_slash_redirect(request, slug):
    """``/surveys/<slug>/results`` is the address people type; the page has a slash."""
    response = HttpResponsePermanentRedirect(reverse("surveys:results", args=[slug]))
    response["Cache-Control"] = PUBLIC_SHORT_CACHE_CONTROL
    return response


@never_cache
def results(request, slug):
    """Archived aggregate results: counts only, rare options folded, no free text.

    Until a community edition's results are published (closed and
    ``results_public``) its results address answers with a pending page that holds
    no counts at all; any other unpublished survey has no results page.
    """
    survey = get_object_or_404(Survey, slug=slug)
    version = survey.live_version
    if version is None or survey.status == Survey.Status.DRAFT:
        raise Http404
    if not (survey.results_public and survey.status == Survey.Status.CLOSED):
        if survey.series != COMMUNITY_SERIES:
            raise Http404
        return render(
            request,
            "surveys/results_pending.html",
            {"survey": survey, "is_open": survey.status == Survey.Status.OPEN},
        )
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


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def confirm(request, slug, token):
    """The emailed confirmation link: a page with one button; only its POST confirms.

    A link scanner's GET changes nothing.  The POST resolves or creates the
    account for the address, links the response and applies the profile
    answers and the newsletter box (``respondents.confirm``).  A new account is
    signed in, as the event "create my account" step does; an existing one is
    never signed in for the visitor.
    """
    response = respondents.response_for_token(slug, token)
    if response is None:
        return _private(render(request, "surveys/confirm.html", {"invalid": True}, status=404))
    survey = response.version.survey
    context = {"survey": survey, **_tree_page_context(response)}
    if request.method != "POST":
        context["done"] = response.confirmed_at is not None
        return _private(render(request, "surveys/confirm.html", context))
    user, created = respondents.confirm(response)
    if created and not request.user.is_authenticated:
        login(request, user, backend="accounts.backends.DurableAccountBackend")
    context.update(done=True, created=created, linked=user is not None)
    return _private(render(request, "surveys/confirm.html", context))


def _shared_response(slug, share_id) -> SurveyResponse:
    response = (
        SurveyResponse.objects.select_related("version__survey")
        .filter(share_id=share_id, version__survey__slug=slug)
        .first()
    )
    if response is None or response.version.survey.status == Survey.Status.DRAFT:
        raise Http404
    return response


def tree_page(request, slug, share_id):
    """The public "your tree" page: the card, share links, and the survey as the one action."""
    response = _shared_response(slug, share_id)
    survey = response.version.survey
    context = _tree_page_context(response)
    page_url = context["tree_urls"]["page"]
    page = render(
        request,
        "surveys/tree.html",
        {
            **context,
            "survey": survey,
            "survey_open": survey.status == Survey.Status.OPEN,
            "canonical_url": page_url,
            "seo_title": "I planted one tree together with DataTalks.Club",
            "seo_description": f"Plant one too: fill in the {survey.title}.",
        },
    )
    page["X-Robots-Tag"] = "noindex"
    return page


@never_cache
def certificate(request, slug, token):
    """The respondent's named certificate PDF: reachable only by the link in their email."""
    response = respondents.response_for_certificate(slug, token)
    if response is None:
        raise Http404
    try:
        body = tree.render_certificate(response)
    except tree.TreeUnavailable:
        unavailable = HttpResponse("The certificate is not available right now.", status=503)
        unavailable["Retry-After"] = "60"
        return _private(unavailable)
    file = HttpResponse(body, content_type="application/pdf")
    file["Content-Disposition"] = f'attachment; filename="{tree.CERTIFICATE_FILENAME}"'
    return _private(file)


def tree_file(request, slug, share_id, kind):
    """A render of the card (``png``, ``square`` or ``pdf``), made on demand and cached."""
    if kind not in tree.CANVASES:
        raise Http404
    response = _shared_response(slug, share_id)
    canvas = tree.CANVASES[kind]
    try:
        body = tree.render(response, kind)
    except tree.TreeUnavailable:
        unavailable = HttpResponse("The picture is not available right now.", status=503)
        unavailable["Retry-After"] = "60"
        unavailable["Cache-Control"] = "no-store"
        return unavailable
    file = HttpResponse(body, content_type=canvas.content_type)
    disposition = "attachment" if kind == "pdf" else "inline"
    file["Content-Disposition"] = f'{disposition}; filename="{canvas.filename}"'
    file["Cache-Control"] = "public, max-age=86400"
    file["X-Robots-Tag"] = "noindex"
    # Embedded by mail clients and link previews on other origins; the site's
    # default same-origin policy would block the email's picture.
    file["Cross-Origin-Resource-Policy"] = "cross-origin"
    return file
