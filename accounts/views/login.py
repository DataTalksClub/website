from __future__ import annotations

import hashlib
import time
from urllib.parse import urlencode

from allauth.account.views import LoginView as AllauthLoginView
from allauth.socialaccount.models import SocialApp
from allauth.socialaccount.providers import registry
from django.conf import settings
from django.core.cache import cache
from django.shortcuts import render
from django.urls import reverse
from django.urls.exceptions import NoReverseMatch
from django.utils.cache import add_never_cache_headers

from accounts.account_entry import log_missing_providers, signup_is_open
from accounts.identity_values import normalize_account_email
from accounts.navigation import safe_next_path
from management_auth import rate_counters
from management_auth.models import APIRateAdmission
from management_auth.rate_limits import (
    RateLimitExceeded,
    RateLimitUnavailable,
    adaptive_counter_name,
    admit,
    limit_for_cost_class,
    rate_window_seconds,
)


def _login_subject(value: str) -> str:
    return hashlib.sha256(b"dtc:password-login:v1\0" + value.encode("utf-8")).hexdigest()


def _admit_login_attempt(email: str) -> None:
    """Shared per-address limit across every worker (10 attempts/minute).

    allauth's own login throttles live in the process-local default cache, so
    on their own they multiply by the worker count and reset on a recycle.
    This keeps a shared ceiling per address (``management_auth`` adaptive
    class: 10 attempts a minute) in the shared ``management_rate`` Redis cache
    (one ``EVAL``, zero SQL, and no early primary-pinning before auth).  While
    that cache is unavailable the durable database limiter (:func:`admit`)
    takes over so the ceiling never silently disappears.  It is keyed by
    address only: behind the proxy ``REMOTE_ADDR`` is not the visitor, and a
    per-IP key there would be one global bucket.
    """

    normalized = normalize_account_email(email) or "invalid"
    prefix = f"login-identity-{_login_subject(normalized)}"
    seconds = rate_window_seconds()
    try:
        _, admitted = rate_counters.reserve(
            adaptive_counter_name(prefix),
            1,
            limit=limit_for_cost_class(APIRateAdmission.CostClass.ADAPTIVE),
            window_seconds=seconds,
        )
    except rate_counters.CounterUnavailable:
        admit(
            cost_class=APIRateAdmission.CostClass.ADAPTIVE,
            cost=1,
            invalid_prefix=prefix,
        )
        return
    if not admitted:
        raise RateLimitExceeded(rate_counters.window(seconds)[1])


def _optional_signup_url() -> str | None:
    """Resolve the signup destination without failing when it is absent.

    ``account_signup`` is registered by allauth's URLConf, which the full
    site includes but a reduced URLConf (preview/Studio/management-API
    surfaces, or ``core.tests.seo_fixture_urls``) intentionally omits. The
    login page must keep rendering in that reduced surface instead of
    raising ``NoReverseMatch``.
    """

    try:
        return reverse("account_signup")
    except NoReverseMatch:
        return None


def _optional_reset_url() -> str | None:
    try:
        return reverse("account_reset_password")
    except NoReverseMatch:
        return None


THROTTLED_MESSAGE = "Too many sign-in attempts. Wait a minute and try again."

#: Session key remembering where the login view last forwarded a signed-in
#: user, and when.  A second forward to the same place inside the window means
#: that page sent the user straight back to sign in: a redirect loop.
AUTHENTICATED_FORWARD_SESSION_KEY = "accounts_login_authenticated_forward"
AUTHENTICATED_FORWARD_LOOP_SECONDS = 5
NO_ACCESS_MESSAGE = (
    "You are already signed in, but this account cannot open that page. "
    "Sign in with a different account, or ask a site admin for access."
)


def _forwarded_again(request, target: str) -> bool:
    """Record a forward of a signed-in user; True when it repeats a fresh one."""

    session = request.session
    previous = session.get(AUTHENTICATED_FORWARD_SESSION_KEY)
    now = time.time()
    repeated = (
        isinstance(previous, dict)
        and previous.get("target") == target
        and isinstance(previous.get("at"), (int, float))
        and 0 <= now - previous["at"] <= AUTHENTICATED_FORWARD_LOOP_SECONDS
    )
    if repeated:
        session.pop(AUTHENTICATED_FORWARD_SESSION_KEY, None)
    else:
        session[AUTHENTICATED_FORWARD_SESSION_KEY] = {"target": target, "at": now}
    return repeated


class SiteLoginView(AllauthLoginView):
    """The sign-in page: social providers and allauth's email + password form.

    allauth owns the password flow (its rate limits, the mandatory email
    verification stage, ``next`` handling, signals); this view only adds the
    provider buttons and the site's links, and a durable per-address limit.
    """

    template_name = "accounts/login.html"

    def dispatch(self, request, *args, **kwargs):
        try:
            reverse("account_login")
        except NoReverseMatch:
            # A reduced URLConf (preview, Studio and management-API surfaces,
            # ``core.tests.seo_fixture_urls``) reuses ``accounts.urls``
            # without allauth's routes, so the password flow cannot run
            # there.  The page still renders, with the providers only.
            return render(
                request,
                self.template_name,
                {**self._site_context(), "password_login_available": False},
            )
        if request.user.is_authenticated:
            # allauth forwards a signed-in user to ``next``.  If that page
            # sends them back here (it denies this account by redirecting to
            # sign in), forwarding again would loop until the browser gives
            # up.  The second forward to the same place renders the page
            # with a no-access notice instead.
            target = self.get_authenticated_redirect_url()
            if _forwarded_again(request, target):
                return self._no_access_response()
        return super().dispatch(request, *args, **kwargs)

    def _no_access_response(self):
        form = self.get_form_class()(request=self.request)
        context = self.get_context_data(form=form, no_access_notice=NO_ACCESS_MESSAGE)
        response = self.render_to_response(context, status=403)
        add_never_cache_headers(response)
        return response

    def post(self, request, *args, **kwargs):
        try:
            _admit_login_attempt(str(request.POST.get("login", "")))
        except (RateLimitExceeded, RateLimitUnavailable):
            form = self.get_form_class()(request=request)
            context = self.get_context_data(form=form, login_error=THROTTLED_MESSAGE)
            return self.render_to_response(context, status=429)
        return super().post(request, *args, **kwargs)

    def form_invalid(self, form):
        errors = form.non_field_errors()
        login_error = (
            str(errors[0])
            if errors
            else "Sign-in was not successful. Check your details and try again."
        )
        return self.render_to_response(self.get_context_data(form=form, login_error=login_error))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.update(self._site_context())
        context["password_login_available"] = True
        return context

    def _site_context(self):
        safe_next = safe_next_path(self.request)
        providers = get_available_providers(safe_next)
        if not providers:
            log_missing_providers(self.request, surface="login")
        return {
            "providers": providers,
            "safe_next": safe_next,
            "account_signup_url": (
                _optional_signup_url() if signup_is_open(self.request) else None
            ),
            "password_reset_url": _optional_reset_url(),
        }


social_login_view = SiteLoginView.as_view()


def get_available_providers(safe_next="/"):
    cached_providers = cache.get("available_providers")
    if cached_providers is not None:
        return _providers_with_next(cached_providers, safe_next)

    from core.db_router import replica_reads

    providers = []
    site_id = settings.SITE_ID
    provider_choices = registry.as_choices()
    with replica_reads():
        enabled_providers = set(
            SocialApp.objects.filter(sites__id=site_id).values_list("provider", flat=True)
        )
    for provider, name in provider_choices:
        if provider not in enabled_providers:
            continue

        provider_record = {
            "id": provider,
            "name": name,
            "login_url": reverse(f"{provider}_login"),
        }
        providers.append(provider_record)

    # An empty list is never cached: it is the misconfiguration state
    # (`accounts.checks`), and the operator's fix must show on the next request
    # rather than an hour later in every worker.
    if providers:
        cache.set("available_providers", providers, 60 * 60)
    return _providers_with_next(providers, safe_next)


def _providers_with_next(providers, safe_next):
    query = urlencode({"next": safe_next})
    return [
        {
            **provider,
            "login_url": f"{provider['login_url']}?{query}",
        }
        for provider in providers
    ]
