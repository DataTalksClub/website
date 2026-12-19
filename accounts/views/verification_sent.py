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
from allauth.account.views import ConfirmEmailView as _AllauthConfirmEmailView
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
    activate_pending_verified_consent,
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
        if activate_pending_verified_consent(user):
            request.session.pop(VERIFICATION_SENT_SESSION_KEY, None)
            return redirect(next_url or "/")
    elif user.is_authenticated and state.get("kind") == "newsletter":
        request.session.pop(VERIFICATION_SENT_SESSION_KEY, None)
        next_url = get_next_redirect_url(request) or ""
        return redirect(next_url or "/")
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
        "survey_certificate_name_confirmed": survey_certificate and account_recovery,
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


def _load_unverified_email_address(pk: int, *, using: str | None = None) -> EmailAddress | None:
    """Load an unverified ``EmailAddress`` with its user, identity, and conflict flag."""

    from allauth.account import app_settings as account_settings
    from django.db.models import Exists, OuterRef

    qs = EmailAddress.objects.select_related("user", "user__identity")
    if account_settings.UNIQUE_EMAIL:
        conflict = EmailAddress.objects.filter(
            verified=True,
            email=OuterRef("email"),
        ).exclude(pk=OuterRef("pk"))
        qs = qs.annotate(_dtc_has_verified_conflict=Exists(conflict))
    if using is not None:
        qs = qs.using(using)
    return qs.filter(pk=pk, verified=False).first()


def _login_on_verification_with_user(
    request: HttpRequest, email_address: EmailAddress
) -> HttpResponse | None:
    """``login_on_verification`` reusing the already-loaded ``email_address.user``.

    ``LoginStageController.enter`` calls ``Login.deserialize`` which re-fetches
    ``User`` from the primary by pk even though ``confirm_email`` already
    joined ``email_address.user``.  When the stashed login belongs to this
    user, reconstruct ``Login`` directly without that extra primary SELECT.
    """

    from allauth.account import app_settings as account_settings
    from allauth.account.internal.flows.email_verification import login_on_verification
    from allauth.account.internal.stagekit import LOGIN_SESSION_KEY
    from allauth.account.models import Login
    from allauth.account.stages import EmailVerificationStage, LoginStageController
    from allauth.account.utils import user_pk_to_url_str

    raw = request.session.get(LOGIN_SESSION_KEY)
    if not isinstance(raw, dict):
        return None
    expected_user_pk = user_pk_to_url_str(email_address.user)
    if raw.get("user_pk") != expected_user_pk:
        return login_on_verification(request, email_address)
    state = raw.get("state")
    if not isinstance(state, dict) or state.get("stages", {}).get("current") != (
        EmailVerificationStage.key
    ):
        return login_on_verification(request, email_address)

    try:
        signal_kwargs = raw["signal_kwargs"]
        if signal_kwargs is not None:
            sociallogin = signal_kwargs.get("sociallogin")
            if sociallogin is not None:
                from allauth.socialaccount.models import SocialLogin

                signal_kwargs = signal_kwargs.copy()
                signal_kwargs["sociallogin"] = SocialLogin.deserialize(sociallogin)
        login = Login(
            user=email_address.user,
            email_verification=raw["email_verification"],
            redirect_url=raw["redirect_url"],
            email=raw["email"],
            phone=raw["phone"],
            signup=raw["signup"],
            signal_kwargs=signal_kwargs,
            state=state,
            initiated_at=raw["initiated_at"],
        )
    except KeyError:
        return login_on_verification(request, email_address)

    ctrl = LoginStageController(request, login)
    stage = next(
        (
            candidate
            for candidate in ctrl.get_stages()
            if candidate.key == EmailVerificationStage.key
        ),
        None,
    )
    if (
        (
            not account_settings.LOGIN_ON_EMAIL_CONFIRMATION
            and not account_settings.EMAIL_VERIFICATION_BY_CODE_ENABLED
        )
        or request.user.is_authenticated
        or stage is None
    ):
        if stage is not None:
            stage.abort()
        return None
    return stage.exit()


class SiteConfirmEmailView(_AllauthConfirmEmailView):
    """``ConfirmEmailView`` with standby-first lookup and fewer primary round trips.

    Shadows allauth's ``account_confirm_email`` route:
    - Loads ``EmailAddress`` + ``user`` + ``user__identity`` + conflict flag in
      one query on the standby (falling back to primary on replication lag).
    - Skips the redundant ``from_email_address``, ``can_set_verified``,
      ``get_primary`` (when already primary), and ``Login.deserialize`` user
      SELECTs on the primary.
    """

    def get_object(self, queryset=None):
        from allauth.account import app_settings as account_settings
        from allauth.account.models import EmailConfirmationHMAC
        from django.core import signing
        from django.http import Http404

        from core.db_router import replica_reads

        if (
            account_settings.EMAIL_VERIFICATION_BY_CODE_ENABLED
            or not account_settings.EMAIL_CONFIRMATION_HMAC
        ):
            return super().get_object(queryset)
        key = self.kwargs["key"]
        max_age = 60 * 60 * 24 * account_settings.EMAIL_CONFIRMATION_EXPIRE_DAYS
        try:
            pk = signing.loads(key, max_age=max_age, salt=account_settings.SALT)
        except (signing.SignatureExpired, signing.BadSignature) as exc:
            raise Http404() from exc
        with replica_reads():
            address = _load_unverified_email_address(pk)
        if address is None:
            address = _load_unverified_email_address(pk, using="default")
        if address is None:
            raise Http404()
        return EmailConfirmationHMAC(address)

    def get_context_data(self, **kwargs) -> dict[str, Any]:
        ctx = super().get_context_data(**kwargs)
        if self.object is not None and hasattr(
            self.object.email_address, "_dtc_has_verified_conflict"
        ):
            ctx["can_confirm"] = not bool(self.object.email_address._dtc_has_verified_conflict)
        return ctx

    def post(self, *args, **kwargs) -> HttpResponse:
        from allauth.account import app_settings as account_settings
        from allauth.account import signals as account_signals
        from allauth.account.adapter import get_adapter
        from allauth.account.models import EmailConfirmationHMAC
        from django.contrib import messages
        from django.db import IntegrityError

        self.object = verification = self.get_object()
        if not isinstance(verification, EmailConfirmationHMAC) or account_settings.CHANGE_EMAIL:
            return super().post(*args, **kwargs)

        email_address = verification.email_address
        conflict = getattr(email_address, "_dtc_has_verified_conflict", None)
        if conflict is None:
            conflict = not email_address.can_set_verified()
        if conflict:
            get_adapter(self.request).add_message(
                self.request,
                messages.ERROR,
                "account/messages/email_confirmation_failed.txt",
                {"email": email_address.email},
            )
            return self.respond(False)

        email_address.verified = True
        try:
            if email_address.primary:
                email_address.save(update_fields=["verified"])
            else:
                email_address.set_as_primary(conditional=True)
                email_address.save()
        except IntegrityError:
            email_address.verified = False
            get_adapter(self.request).add_message(
                self.request,
                messages.ERROR,
                "account/messages/email_confirmation_failed.txt",
                {"email": email_address.email},
            )
            return self.respond(False)

        account_signals.email_confirmed.send(
            sender=EmailAddress,
            request=self.request,
            email_address=email_address,
        )
        get_adapter(self.request).add_message(
            self.request,
            messages.SUCCESS,
            "account/messages/email_confirmed.txt",
            {"email": email_address.email},
        )
        response = _login_on_verification_with_user(self.request, email_address)
        if response:
            return response
        self.logout_other_user(self.object)
        next_url = self.get_next_url()
        if next_url and not self.request.user.is_authenticated:
            from django.urls import Resolver404, resolve

            from accounts.navigation import login_url_for_path
            from surveys.respondents import pending_account_certificate

            try:
                match = resolve(next_url)
            except Resolver404:
                match = None
            if (
                match is not None
                and match.view_name == "surveys:request-certificate"
                and pending_account_certificate(email_address.user, match.kwargs["slug"])
            ):
                return redirect(login_url_for_path(next_url))
        return self.respond(True)


confirm_email = SiteConfirmEmailView.as_view()
