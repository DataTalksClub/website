"""Public survey taking and editing: no account required, no third-party scripts.

A survey can offer a certificate after submission using standard account entry.
In that flow, a guest's submitted response stays saved even if they leave the
site. The browser session authorizes attaching the response to an account.

Earlier surveys can still issue one-time private edit links.
"""

import json
import uuid
from datetime import timedelta
from urllib.parse import urlencode

from django import forms
from django.contrib.auth import login
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest, HttpResponsePermanentRedirect
from django.http.request import QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_safe

from accounts.navigation import login_url_for_path
from accounts.services.email_verification import email_address_for_verification
from accounts.views.login import get_available_providers
from accounts.views.verification_sent import remember_verification_sent
from core.cache_policy import PUBLIC_SHORT_CACHE_CONTROL
from core.countries import country_combobox_widget

from . import respondents, services, tree
from .definition import (
    branch_conditions,
    clean_submission,
    exclusive_values,
    is_country_question,
    is_free_entry_question,
    is_visible,
    option_info_path,
    tally,
)
from .models import COMMUNITY_SERIES, Survey, SurveyResponse, SurveyVersion

PUBLIC_MIN_COUNT = 5
VERSION_MARKER_SALT = "surveys.take-version"
CONTINUATION_MAX_AGE = timedelta(days=1)
CONTINUATION_SESSION_KEY = "survey-continuations"
SUBMIT_FIRST_SESSION_KEY = "survey-last-submission"
SUBMIT_FIRST_NEWSLETTER_SESSION_KEY = "survey-last-submission-newsletter"
MAX_PENDING_CONTINUATIONS = 20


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
    rows = []
    sources = {
        condition["question"]
        for question in definition["questions"]
        for condition in branch_conditions(question)
    }
    branch_inputs = posted
    if branch_inputs is None:
        branch_inputs = QueryDict(mutable=True)
        for qid, value in known.items():
            branch_inputs[f"q_{qid}"] = value
    answers, _ = clean_submission(definition, branch_inputs)
    for question in definition["questions"]:
        key = f"q_{question['id']}"
        conditions = [
            {"question": source, "known_match": known[source] in condition["equals"]}
            if (source := condition["question"]) in known
            else condition
            for condition in branch_conditions(question)
        ]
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
                "options": [
                    {**option, "info_path": option_info_path(option["info_path"])}
                    if isinstance(option, dict) and "info_path" in option
                    else option
                    for option in question.get("options") or []
                ],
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
                "branch_source": question["id"] in sources,
                "branch_conditions": json.dumps(conditions) if conditions else "",
                "exclusive": exclusive_values(question),
                "specify_value": "" if posted is None else posted.get(f"{key}_specify", ""),
                "suggestions": [o["value"] for o in question["options"]] if suggest else [],
                "country_input": (
                    _country_input(question, key, value, error) if country or suggest else ""
                ),
                "scale_values": list(range(question.get("min", 1), question.get("max", 5) + 1))
                if question["type"] == "scale"
                else [],
                "visible": is_visible(question, answers),
            }
        )
    return rows


def _error_items(questions):
    return [
        {"field": f"{q['field']}-group", "message": f"{q['prompt']}: {q['error']}"}
        for q in questions
        if q["error"]
    ]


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
    return posted


def render_form(request, survey, definition, *, posted, errors, known=None, **extra):
    """The take template, for a respondent (take, edit) or for staff (preview)."""
    questions = extra.pop("prebuilt_questions", None)
    if questions is None:
        questions = _form_questions(definition, posted, errors, known)
    context = {
        "survey": survey,
        "definition": definition,
        # The made-up certificate the page previews: never a respondent's name.
        "certificate_sample": tree.sample_certificate_context(),
        "questions": questions,
        "errors": errors,
        "error_items": _error_items(questions),
        # The version's frozen country list: what the dropdown offers is exactly
        # what the server accepts (equal to ordered_countries() when published).
        "country_options": next(
            ([o["value"] for o in q["options"]] for q in questions if q["country"]), None
        ),
        "uses_combobox": any((q["country"] or q["suggest"]) and not q["known"] for q in questions),
        **extra,
    }
    status = 400 if errors else 200
    return _private(render(request, "surveys/take.html", context, status=status))


def _version_marker(version, token):
    return signing.dumps(
        [str(version.survey_id), version.number, str(token)], salt=VERSION_MARKER_SALT
    )


def _submitted_version(survey, live_version, posted):
    marker = posted.get("survey_version")
    if marker is None:
        # The 2026–2027 survey was already open before version markers existed.
        # Let any form opened before the v8 publication finish against v7.
        if survey.slug == "community-survey-2026" and live_version.number == 8:
            # The cutover compares the wall clock against the frozen row, so
            # re-read it: the take payload may be served from the cache.
            live_version = SurveyVersion.objects.filter(pk=live_version.pk).first() or live_version
            if timezone.now() - live_version.published_at < timedelta(days=1):
                return survey.versions.filter(number=7).first() or live_version
        return live_version

    try:
        survey_id, number, token = signing.loads(marker, salt=VERSION_MARKER_SALT)
    except signing.BadSignature:
        return None
    if survey_id != str(survey.pk) or token != posted.get("submission_token"):
        return None
    if number == live_version.number:
        return live_version
    return survey.versions.filter(number=number).first()


def _anon_form_questions(definition, version_id):
    """The fresh-form view-model for signed-out visitors, cached by frozen version.

    With no posted answers, no errors and no known profile answers the rows are
    identical for every anonymous visitor (the per-request CSRF token, the
    submission token and the version marker render outside these rows), so the
    built list is shared.  A published version's definition never changes, and
    the key carries the version id, so no invalidation is needed.
    """
    key = services.take_questions_cache_key(version_id)
    cached = cache.get(key)
    if cached is not None:
        return cached
    questions = _form_questions(definition, None, {}, {})
    cache.set(key, questions, services.TAKE_QUESTIONS_CACHE_TIMEOUT)
    return questions


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def take(request, slug):
    cached = services.get_cached_live_take(slug)
    if cached is None:
        raise Http404
    survey, version = cached
    if survey.status == Survey.Status.CLOSED:
        return render(request, "surveys/closed.html", {"survey": survey})
    user = request.user if request.user.is_authenticated else None
    if survey.requires_account and not survey.account_after_submit and user is None:
        return _private(
            render(
                request,
                "surveys/take.html",
                {
                    "survey": survey,
                    "definition": version.definition,
                    "certificate_sample": tree.sample_certificate_context(),
                    "account_required": True,
                    "sign_in_url": login_url_for_path(request.path),
                },
                status=403 if request.method == "POST" else 200,
            )
        )
    if request.method == "POST":
        version = _submitted_version(survey, version, request.POST)
        if version is None:
            return _private(HttpResponseBadRequest("Reopen the survey and try again."))

    definition = version.definition
    known = respondents.known_profile_answers(definition, user)
    if request.method != "POST":
        token = uuid.uuid4()
        return render_form(
            request,
            survey,
            definition,
            posted=None,
            errors={},
            known=known,
            token=token,
            version_marker=_version_marker(version, token),
            prebuilt_questions=(
                _anon_form_questions(definition, version.pk) if user is None else None
            ),
            **_respondent_context(request, user, offer_account=not survey.account_after_submit),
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
    if errors:
        return render_form(
            request,
            survey,
            definition,
            posted=posted,
            errors=errors,
            known=known,
            token=token,
            version_marker=posted.get("survey_version") or _version_marker(version, token),
            **_respondent_context(
                request, user, posted, offer_account=not survey.account_after_submit
            ),
        )
    if survey.account_after_submit:
        return _save_submit_first(request, survey, version, token, answers, user)

    address = respondents.account_address(user)
    certificate = bool(address) and posted.get("certificate") == "yes"
    newsletter = posted.get("newsletter") == "yes" and respondents.asks_newsletter(user)
    with transaction.atomic():
        response, edit_token = services.submit_response(
            version,
            token,
            answers,
            address if definition.get("contact") else "",
            newsletter_requested=newsletter,
            certificate_requested=certificate,
            certificate_name=respondents.profile_full_name(user) if certificate else "",
            user=user,
        )
        newsletter_confirmation_sent = bool(
            edit_token and user and respondents.after_submit(response, user)
        )
    continuation = {}
    if edit_token and user is None:
        pending = request.session.get(CONTINUATION_SESSION_KEY, [])
        request.session[CONTINUATION_SESSION_KEY] = [
            *pending[-(MAX_PENDING_CONTINUATIONS - 1) :],
            str(response.share_id),
        ]
        continuation = _continuation_links(slug, response.share_id)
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
                "newsletter_confirmation_sent": newsletter_confirmation_sent,
                "certificate_sent": bool(edit_token and response.certificate_requested),
                **continuation,
                **_tree_page_context(response if edit_token else None),
            },
        )
    )


def _save_submit_first(request, survey, version, token, answers, user):
    newsletter = request.POST.get("newsletter") == "yes" and respondents.asks_newsletter(user)
    with transaction.atomic():
        response, created = services.submit_without_edit_link(
            version, token, answers, newsletter_requested=newsletter, user=user
        )
        newsletter_confirmation_sent = bool(
            created and user is not None and respondents.after_submit(response, user)
        )
    if user is None:
        if created:
            request.session[SUBMIT_FIRST_SESSION_KEY] = _submission_reference(response)
            request.session[SUBMIT_FIRST_NEWSLETTER_SESSION_KEY] = newsletter_confirmation_sent
        elif request.session.get(SUBMIT_FIRST_SESSION_KEY) != _submission_reference(response):
            # A repeated token is not proof of ownership of the original response.
            return _render_submit_first(request, survey, "saved")
        return _private(redirect("surveys:thanks", slug=survey.slug))
    # Signed-in: the owner travels in the response INSERT itself, so the row --
    # not the session -- proves ownership and no session write is needed.  Only
    # a pending newsletter confirmation still rides the session to the thanks page.
    if created or response.user_id == user.pk:
        if newsletter_confirmation_sent:
            request.session[SUBMIT_FIRST_SESSION_KEY] = _submission_reference(response)
            request.session[SUBMIT_FIRST_NEWSLETTER_SESSION_KEY] = True
        return _private(redirect("surveys:thanks", slug=survey.slug))
    return _render_submit_first(request, survey, "saved")


def _submission_reference(response):
    return {"slug": response.version.survey.slug, "response_id": str(response.pk)}


def _session_response(request, survey, *, key=SUBMIT_FIRST_SESSION_KEY):
    reference = request.session.get(key)
    if not isinstance(reference, dict) or reference.get("slug") != survey.slug:
        return None
    try:
        response_id = uuid.UUID(str(reference.get("response_id")))
    except ValueError:
        return None
    response = (
        SurveyResponse.objects.select_related("version__survey")
        .filter(pk=response_id, version__survey=survey)
        .first()
    )
    if response is None:
        return None
    if response.user_id is not None:
        return (
            response
            if request.user.is_authenticated and response.user_id == request.user.pk
            else None
        )
    if response.submitted_at < timezone.now() - respondents.CERTIFICATE_CLAIM_MAX_AGE:
        return None
    return response


def _render_submit_first(request, survey, state, response=None, **extra):
    claim_path = reverse("surveys:request-certificate", args=[survey.slug])
    if response is not None and state in ("guest", "member"):
        name = respondents.profile_full_name(request.user) if state == "member" else ""
        extra["certificate_preview"] = tree.certificate_context(
            response, name=name or "Community member"
        )
    return _private(
        render(
            request,
            "surveys/submit_first_thanks.html",
            {
                "survey": survey,
                "claim_path": claim_path,
                "state": state,
                "response_id": response.pk if response is not None else "",
                **extra,
            },
        )
    )


class _CertificateNameForm(forms.Form):
    name = forms.CharField(
        label="Name",
        max_length=respondents.MAX_CERTIFICATE_NAME,
        widget=forms.TextInput(attrs={"autocomplete": "name", "class": "field-input"}),
    )

    def clean_name(self):
        return " ".join(self.cleaned_data["name"].split())


def _certificate_name_page(request, survey, response, profile_name, form=None):
    if form is None:
        form = _CertificateNameForm(initial={"name": profile_name})
    if form.errors:
        field = form["name"]
        field.field.widget.attrs["aria-describedby"] = f"{field.id_for_label}_error"
    return _render_submit_first(
        request,
        survey,
        "confirm_name",
        response,
        certificate_name_form=form,
        certificate_preview=tree.certificate_context(response, name=profile_name),
        certificate_request_url=request.path,
    )


def _begin_certificate_request(request, survey, response, destination):
    if response is None or request.POST.get("response") != str(response.pk):
        return _private(redirect("surveys:thanks", slug=survey.slug))
    if request.user.is_authenticated and destination == "certificate":
        request.session[respondents.CERTIFICATE_CLAIM_SESSION_KEY] = _submission_reference(response)
        return None
    if not request.user.is_authenticated and destination in ("signup", "login"):
        request.session[respondents.CERTIFICATE_CLAIM_SESSION_KEY] = _submission_reference(response)
        links = _auth_links(request.path)
        return _private(
            redirect(links["sign_up_url" if destination == "signup" else "sign_in_url"])
        )
    raise Http404


def _continuation_response(request, survey, response):
    if not request.user.is_authenticated or request.method == "HEAD":
        return None
    key = respondents.CERTIFICATE_CLAIM_SESSION_KEY
    claim = request.session.get(key)
    if response is not None and claim == _submission_reference(response):
        return response
    if claim is not None:
        claimed = _session_response(request, survey, key=key)
        if claimed is not None and claimed.user_id == request.user.pk:
            return claimed

    pending = respondents.pending_account_certificate(request.user, survey.slug)
    if pending is None:
        return None
    if request.method == "GET":
        request.session[key] = _submission_reference(pending)
        return pending
    return pending if claim == _submission_reference(pending) else None


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def request_certificate(request, slug):
    """Continue an explicitly requested certificate using the browser session."""
    request.private_response_required = True
    survey = get_object_or_404(Survey, slug=slug, account_after_submit=True)
    if survey.status == Survey.Status.DRAFT:
        raise Http404
    response = _session_response(request, survey)
    destination = request.POST.get("destination")
    if request.method == "POST" and destination in ("certificate", "signup", "login"):
        start_response = _begin_certificate_request(request, survey, response, destination)
        if start_response is not None:
            return start_response
    else:
        response = _continuation_response(request, survey, response)
        if response is None:
            return _private(redirect("surveys:thanks", slug=slug))
        if request.method == "POST" and destination not in ("confirm_name", "update_name"):
            raise Http404

    user = request.user
    if response.user_id is None:
        requested = respondents.attach_guest_response(response.pk, user, True)
    else:
        requested = respondents.request_account_certificate(response.pk, user)
    if not requested:
        raise Http404
    response.refresh_from_db()

    address = respondents.account_address(user)
    first_confirmation = response.certificate_name_confirmed_at is None
    if first_confirmation and not respondents.certificate_issued(response):
        if not address:
            return _render_submit_first(request, survey, "unavailable", response)
        profile_name = respondents.profile_full_name(user)
        if destination == "update_name":
            form = _CertificateNameForm(request.POST)
            if not form.is_valid():
                return _certificate_name_page(request, survey, response, profile_name, form)
            confirmed = respondents.confirm_account_certificate_name(
                response.pk, user, name=form.cleaned_data["name"]
            )
        elif destination == "confirm_name":
            confirmed = respondents.confirm_account_certificate_name(
                response.pk, user, previewed_name=request.POST.get("previewed_name", "")
            )
        else:
            return _certificate_name_page(request, survey, response, profile_name)
        if not confirmed:
            return _certificate_name_page(
                request, survey, response, respondents.profile_full_name(user)
            )
        response.refresh_from_db()

    if respondents.certificate_issued(response):
        return _render_submit_first(
            request,
            survey,
            "requested",
            response,
            **_tree_page_context(response),
            **_owner_certificate_context(response),
        )
    if not address:
        return _render_submit_first(request, survey, "unavailable", response)
    if respondents.verified_account_address(user):
        return _render_submit_first(request, survey, "requested", response)

    verify_url = reverse("account_email_verification_sent")
    query = urlencode({"verify": "account", "next": request.path})
    sent = False
    if first_confirmation:
        email_address = email_address_for_verification(user, address)
        if not email_address.verified:
            email_address.send_confirmation(request, signup=True)
            remember_verification_sent(request, email=address, next_url=request.path)
            sent = True
    return _render_submit_first(
        request,
        survey,
        "verify",
        response,
        verify_url=f"{verify_url}?{query}",
        verification_sent=sent,
    )


def _continuation_links(slug, share_id):
    path = reverse("surveys:continue", args=[slug, share_id])
    return _auth_links(path)


def _auth_links(path):
    return {
        "sign_in_url": login_url_for_path(path),
        "sign_up_url": f"{reverse('account_signup')}?{urlencode({'next': path})}",
    }


def _respondent_context(request, user, posted=None, *, offer_account=True) -> dict:
    """The account choices and the two independent opt-ins."""
    context = {
        "respondent_user": user,
        "asks_newsletter": respondents.asks_newsletter(user),
        "profile_name": respondents.profile_full_name(user),
        "account_email": respondents.account_address(user),
        "certificate_checked": posted is not None and posted.get("certificate") == "yes",
        "newsletter_checked": posted is not None and posted.get("newsletter") == "yes",
        "show_account_choice": user is None and offer_account,
    }
    if context["show_account_choice"]:
        path = request.path
        context.update(providers=get_available_providers(path), **_auth_links(path))
    return context


def _tree_page_context(response: SurveyResponse | None) -> dict:
    if response is None or response.share_id is None:
        return {}
    return {"tree": tree.tree_context(response), "tree_urls": tree.tree_urls(response)}


def _owner_certificate_context(response: SurveyResponse) -> dict:
    if not response.certificate_name:
        return {}
    return {
        "display_certificate": tree.certificate_context(response),
        "certificate_download_url": respondents.certificate_url(response),
        "certificate_image_download_url": respondents.certificate_url(response, preview=True),
    }


@never_cache
def thanks(request, slug):
    survey = get_object_or_404(Survey, slug=slug)
    version = survey.live_version
    if survey.status == Survey.Status.DRAFT or version is None:
        raise Http404
    if survey.account_after_submit:
        request.private_response_required = True
        response = _session_response(request, survey)
        if response is None and request.user.is_authenticated:
            # Signed-in submitters carry no session reference (the response
            # row owns them), so resolve the latest owned response directly.
            response = (
                SurveyResponse.objects.select_related("version__survey")
                .filter(
                    version__survey=survey,
                    user_id=request.user.pk,
                    submitted_at__gte=timezone.now() - respondents.CERTIFICATE_CLAIM_MAX_AGE,
                )
                .order_by("-submitted_at")
                .first()
            )
        state = "saved"
        if response is not None and response.user_id is None:
            state = "member" if request.user.is_authenticated else "guest"
        elif response is not None:
            if response.certificate_requested and request.session.get(
                respondents.CERTIFICATE_CLAIM_SESSION_KEY
            ) == _submission_reference(response):
                return _private(redirect("surveys:request-certificate", slug=slug))
            state = "member"
        return _render_submit_first(
            request,
            survey,
            state,
            response,
            newsletter_confirmation_sent=bool(
                response is not None and request.session.get(SUBMIT_FIRST_NEWSLETTER_SESSION_KEY)
            ),
        )
    return render(
        request,
        "surveys/thanks.html",
        {"survey": survey, "message": version.definition.get("thanks", ""), "edit_url": ""},
    )


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def continue_response(request, slug, share_id):
    """Attach the submitted response after standard auth and an explicit POST."""
    request.private_response_required = True
    if str(share_id) not in request.session.get(CONTINUATION_SESSION_KEY, []):
        raise Http404
    response = get_object_or_404(
        SurveyResponse.objects.select_related("version__survey"),
        share_id=share_id,
        version__survey__slug=slug,
        submitted_at__gte=timezone.now() - CONTINUATION_MAX_AGE,
    )
    survey = response.version.survey
    if survey.status == Survey.Status.DRAFT or not survey.live_version:
        raise Http404
    user = request.user if request.user.is_authenticated else None
    if response.user_id is not None and (user is None or response.user_id != user.pk):
        raise Http404

    if request.method == "POST":
        if user is None or request.POST.get("account") != str(user.pk):
            raise Http404
        if not respondents.attach_guest_response(
            response.pk, user, request.POST.get("certificate") == "yes"
        ):
            raise Http404
        return _private(redirect("surveys:continue", slug=slug, share_id=share_id))

    context = {"survey": survey, **_tree_page_context(response)}
    if response.user_id is not None:
        context.update(attached=True, certificate_sent=response.certificate_requested)
    elif user is None:
        context.update(_continuation_links(slug, share_id))
    else:
        context.update(offer_attach=True, **_respondent_context(request, user))
    return _private(render(request, "surveys/thanks.html", context))


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def edit(request, slug, token):
    """Respondent edits their own response. Every failure is the same 404."""
    request.private_response_required = True
    response = services.find_editable(slug, token)
    if response is None:
        raise Http404
    return _edit_response(request, response)


@never_cache
@require_http_methods(["GET", "HEAD", "POST"])
def edit_account_response(request, slug, share_id):
    """Only the account that owns the response can open the link sent by email."""
    if not request.user.is_authenticated:
        return _private(redirect(login_url_for_path(request.path)))
    request.private_response_required = True
    response = get_object_or_404(
        SurveyResponse.objects.select_related("version__survey"),
        version__survey__slug=slug,
        share_id=share_id,
        user_id=request.user.pk,
    )
    return _edit_response(request, response)


def _edit_response(request, response):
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
            editing=True,
        )
    answers, errors = clean_submission(definition, request.POST)
    if errors:
        return render_form(
            request,
            survey,
            definition,
            posted=request.POST,
            errors=errors,
            editing=True,
        )
    services.update_response(response, answers)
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
    request.private_response_required = True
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
    if (
        response.version.survey.account_after_submit
        and not response.edit_token_digest
        and not respondents.certificate_issued(response)
    ):
        raise Http404
    return response


@never_cache
def tree_page(request, slug, share_id):
    """The public "your tree" page: the card, share links, and the survey as the one action."""
    response = _shared_response(slug, share_id)
    survey = response.version.survey
    context = _tree_page_context(response)
    page_url = context["tree_urls"]["page"]
    is_certificate_owner = (
        response.certificate_requested
        and request.user.is_authenticated
        and response.user_id == request.user.pk
    )
    if is_certificate_owner:
        context.update(_owner_certificate_context(response))
    page = render(
        request,
        "surveys/tree.html",
        {
            **context,
            "survey": survey,
            "survey_open": survey.status == Survey.Status.OPEN,
            "canonical_url": page_url,
            "og_image_url": context["tree_urls"]["png"],
            "seo_title": "A tree for the community · DataTalks.Club",
            "seo_description": "DataTalks.Club will plant a tree for this survey response.",
        },
    )
    page["X-Robots-Tag"] = "noindex"
    return _private(page) if is_certificate_owner else page


@never_cache
def certificate(request, slug, token, *, preview=False):
    """Serve the named certificate only through its signed email links."""
    response = respondents.response_for_certificate(slug, token)
    if response is None:
        raise Http404
    try:
        body = tree.render_certificate(response, preview=preview)
    except tree.TreeUnavailable:
        unavailable = HttpResponse("The certificate is not available right now.", status=503)
        unavailable["Retry-After"] = "60"
        return _private(unavailable)
    if preview:
        canvas = tree.CERTIFICATE_PREVIEW
        file = HttpResponse(body, content_type=canvas.content_type)
        file["Content-Disposition"] = f'inline; filename="{canvas.filename}"'
        file["Cross-Origin-Resource-Policy"] = "cross-origin"
    else:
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
