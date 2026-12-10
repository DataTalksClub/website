"""The optional DataTalks.Club Weekly signup beside a course download.

``POST /resources/<slug>/subscribe`` takes the optional signup while the ungated
fallback is enabled (CSRF-exempt like ``/newsletter``): a valid one continues to
the onboarding questionnaire (issue #670).
``/resources/subscribe/confirm`` is the emailed link, a page
whose one button confirms.  The logic is ``accounts.services.course_interest``.
"""

from __future__ import annotations

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.utils.cache import add_never_cache_headers
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST

from accounts.services import course_interest
from content import catalogue

ERRORS = {
    "invalid_email": "Enter a valid email address.",
    "consent_required": "Tick the box to say you want DataTalks.Club Weekly.",
    "rate_limited": "Too many attempts. Wait a minute and try again.",
}


def _private(response: HttpResponse) -> HttpResponse:
    add_never_cache_headers(response)
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


@csrf_exempt
@require_POST
def course_interest_subscribe(request: HttpRequest, slug: str) -> HttpResponse:
    if not catalogue.public_worksheet_fallback_enabled():
        raise Http404
    download = course_interest.resolve_download(slug)
    if download is None:
        raise Http404("No course download is offered here.")
    if str(request.POST.get("company") or "").strip():
        # The honeypot: answer like a success, store nothing.
        return _private(
            render(request, "account/course_interest_sent.html", {"download": download})
        )
    email = request.POST.get("email")
    try:
        normalized = course_interest.normalized_email(email)
        if request.POST.get("consent") != "yes":
            raise course_interest.SignupRefused("consent_required")
        course_interest._admit(normalized)
    except course_interest.SignupRefused as refused:
        code = str(refused)
        status = 429 if code == "rate_limited" else 400
        context = {
            "download": download,
            "interest_error": ERRORS[code],
            "interest_error_field": "consent" if code == "consent_required" else "email",
            "submitted_email": email if isinstance(email, str) else "",
        }
        return _private(
            render(request, "account/course_interest_retry.html", context, status=status)
        )
    # The shared onboarding entrance (issue #670): the questionnaire, then one
    # emailed link, whose click records this signup with its consent and
    # interest tag (``onboarding.handlers.download``).  Links this form sent
    # before keep working (``course_interest_confirm``).
    from onboarding import entry as onboarding_entry

    return onboarding_entry.begin(
        request,
        "download",
        context={"download": download.slug},
        email=normalized,
        newsletter=True,
    )


def _download_url(outcome) -> str:
    """The file, now that the click proved the address (intake 223bd9d8)."""

    if outcome.state not in {"confirmed", "opted_out"} or not outcome.address:
        return ""
    from accounts.services import downloads_catalog

    return downloads_catalog.file_url_for_proven_email(outcome.download_slug, outcome.address)


@require_http_methods(["GET", "HEAD", "POST"])
def course_interest_confirm(request: HttpRequest) -> HttpResponse:
    token = request.POST.get("token") if request.method == "POST" else request.GET.get("token")
    if request.method != "POST":
        row = course_interest.pending_row(token)
        title = course_interest.course_title_of(row) if row is not None else ""
        # A download without a course has no title to show, and is still valid.
        valid = row is not None and bool(title or not row.course_slug)
        context = {"state": "ask" if valid else "invalid", "course_title": title, "token": token}
        return _private(
            render(
                request,
                "account/course_interest_confirm.html",
                context,
                status=200 if valid else 400,
            )
        )
    outcome = course_interest.confirm(token)
    status = {"confirmed": 200, "opted_out": 200, "failed": 502}.get(outcome.state, 400)
    from content.resource_page_settings import download_target

    download_url = _download_url(outcome)
    result_context = {
        "state": outcome.state,
        "course_title": outcome.course_title,
        "course_slug": outcome.course_slug,
        "token": token if outcome.state == "failed" else "",
        "download_url": download_url,
        "custom_resource_target": bool(download_url and download_target(outcome.download_slug)),
    }
    return _private(
        render(request, "account/course_interest_confirm.html", result_context, status=status)
    )
