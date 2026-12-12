"""Post-signup email verification page and rate-limited resend endpoint.

Serves:
* email + password signups (unauthenticated; email stashed in the session by
  ``AccountAdapter.respond_email_verification_sent``);
* social signups after profile completion (authenticated with pending
  ``newsletter-confirm`` double opt-in);
* signed-in members verifying their own account email to complete an action.

Preserves ``ACCOUNT_PREVENT_ENUMERATION``: resending for an address that does
not correspond to an unverified account updates the same cooldown and renders
the same calm confirmation message without sending mail or leaking existence.
"""

from __future__ import annotations

import time
from typing import Any

from allauth.account.models import EmailAddress
from allauth.account.utils import get_next_redirect_url
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from accounts.identity_values import sha256_text
from accounts.services.email_verification import (
    email_address_for_verification,
    is_account_email_verified,
)
from accounts.services.newsletter_consent import (
    STATE_PENDING,
    newsletter_state,
    resend_signup_confirmation,
)
from courses.services.learner_profile_gate import safe_next_url

VERIFICATION_SENT_SESSION_KEY = "dtc_verification_sent"
RESEND_COOLDOWN_SECONDS = 60
RESEND_MAX_ATTEMPTS = 5
RESEND_WINDOW_SECONDS = 3600
EMAIL_VERIFICATION_DOCS_URL = "/docs/general/email-verification/"


def remember_verification_sent(
    request: HttpRequest,
    *,
    email: str,
    kind: str = "account",
    next_url: str = "",
) -> None:
    """Stash the target address and send time for the verification-sent screen."""

    cleaned_email = email.strip()
    if not cleaned_email:
        return
    request.session[VERIFICATION_SENT_SESSION_KEY] = {
        "email": cleaned_email,
        "kind": kind,
        "sent_at": int(time.time()),
        "next_url": next_url,
    }


def _cooldown_cache_key(email: str) -> str:
    return f"dtc:verify_resend_cd:{sha256_text(email.lower())}"


def _count_cache_key(email: str) -> str:
    return f"dtc:verify_resend_count:{sha256_text(email.lower())}"


def _remaining_cooldown(sent_at: int, email: str, now: int) -> int:
    remaining = 0
    if sent_at > 0:
        elapsed = max(0, now - sent_at)
        remaining = max(0, RESEND_COOLDOWN_SECONDS - elapsed)
    if email:
        cached_sent_at = cache.get(_cooldown_cache_key(email))
        if isinstance(cached_sent_at, int) and cached_sent_at > 0:
            cached_remaining = max(0, RESEND_COOLDOWN_SECONDS - max(0, now - cached_sent_at))
            remaining = max(remaining, cached_remaining)
    return remaining


def _session_state(request: HttpRequest) -> dict[str, Any]:
    raw = request.session.get(VERIFICATION_SENT_SESSION_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def resend_destination(request: HttpRequest, email: str) -> str:
    """Keep the original return path when resending for the pending account."""
    route = request.resolver_match
    if route is None or route.url_name != "account_email_verification_sent":
        return ""
    state = _session_state(request)
    pending_email = str(state.get("email") or "").casefold()
    if state.get("kind") == "account" and pending_email == email.casefold():
        return safe_next_url(request, str(state.get("next_url") or ""), "")
    return ""


@require_http_methods(["GET", "POST"])
def verification_sent(request: HttpRequest) -> HttpResponse:
    state = _session_state(request)
    user = request.user
    params = request.POST if request.method == "POST" else request.GET
    account_recovery = user.is_authenticated and params.get("verify") == "account"
    is_pending_social = bool(user.is_authenticated and newsletter_state(user) == STATE_PENDING)

    if account_recovery:
        kind = "account"
        email = str(getattr(user, "email", "") or "").strip()
        next_url = get_next_redirect_url(request) or ""
        if is_account_email_verified(user, email):
            return redirect(next_url or "/")
        # A newsletter confirmation or another account must not set the local timer.
        if state.get("kind") != "account" or str(state.get("email") or "").lower() != email.lower():
            state = {}
    elif is_pending_social:
        kind = "newsletter"
        email = str(getattr(user, "email", "") or state.get("email") or "").strip()
        raw_next = (
            request.POST.get("next") or request.GET.get("next") or str(state.get("next_url") or "")
        )
        next_url = safe_next_url(request, raw_next, "")
    else:
        kind = "account"
        email = str(state.get("email") or "").strip()
        next_url = get_next_redirect_url(request) or resend_destination(request, email)

    now = int(time.time())
    raw_sent_at = state.get("sent_at")
    sent_at = int(raw_sent_at) if isinstance(raw_sent_at, int) else 0
    wait_seconds = _remaining_cooldown(sent_at, email, now)
    resend_status = ""

    if request.method == "POST":
        if not email:
            resend_status = "missing"
        elif wait_seconds > 0:
            resend_status = "cooldown"
        else:
            count_key = _count_cache_key(email)
            attempts = cache.get(count_key)
            attempt_count = int(attempts) if isinstance(attempts, int) else 0
            if attempt_count >= RESEND_MAX_ATTEMPTS:
                resend_status = "limit"
                wait_seconds = 0
            else:
                if kind == "newsletter" and is_pending_social:
                    resend_signup_confirmation(user)
                elif account_recovery:
                    address = email_address_for_verification(user, email)
                    if not address.verified:
                        address.send_confirmation(request, signup=True)
                else:
                    unverified = (
                        EmailAddress.objects.filter(email__iexact=email, verified=False)
                        .select_related("user")
                        .first()
                    )
                    if unverified is not None:
                        unverified.send_confirmation(request, signup=True)

                cache.set(_cooldown_cache_key(email), now, RESEND_COOLDOWN_SECONDS)
                cache.set(count_key, attempt_count + 1, RESEND_WINDOW_SECONDS)
                request.session[VERIFICATION_SENT_SESSION_KEY] = {
                    "email": email,
                    "kind": kind,
                    "sent_at": now,
                    "next_url": next_url,
                }
                resend_status = "sent"
                wait_seconds = RESEND_COOLDOWN_SECONDS

    from surveys.respondents import CERTIFICATE_CLAIM_SESSION_KEY

    claim = request.session.get(CERTIFICATE_CLAIM_SESSION_KEY)
    survey_slug = claim.get("slug") if isinstance(claim, dict) else None
    survey_certificate = bool(
        kind == "account"
        and isinstance(survey_slug, str)
        and survey_slug
        and next_url == reverse("surveys:request-certificate", args=[survey_slug])
    )
    context = {
        "email": email,
        "survey_certificate": survey_certificate,
        "survey_verification_sent": bool(state.get("sent_at")),
        "kind": kind,
        "account_recovery": account_recovery,
        "next_url": next_url,
        "wait_seconds": wait_seconds,
        "resend_status": resend_status,
        "can_resend": bool(email),
        "support_email": str(settings.SITE_CONTACT_EMAIL),
        "docs_url": EMAIL_VERIFICATION_DOCS_URL,
    }
    return render(request, "account/verification_sent.html", context)
