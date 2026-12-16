"""GitHub OAuth callback that fetches ``/user`` and ``/user/emails`` concurrently.

allauth's ``GitHubOAuth2Adapter.complete_login`` always fetches both
``GET /user`` and ``GET /user/emails`` sequentially when ``QUERY_EMAIL`` is
enabled, even for returning members whose ``SocialAccount`` is already
linked (where ``ConsolidatingSocialAccountAdapter.pre_social_login`` returns
immediately and never inspects ``email_addresses``, and
``GitHubProvider.extract_extra_data`` discards ``emails``).

This adapter fires both fetches at once on the warm 2-connection
``api.github.com`` pool (``PROVIDER_KEEPWARM_CONNECTIONS`` in
``accounts/auth.py``), so a new sign-up pays ``max(/user, /user/emails)``
instead of their sum after the token exchange.  The profile result is
awaited first: when ``(provider, uid)`` is already linked -- or the profile
carries an explicit verified-email boolean -- the ``/user/emails`` call is
left to finish in the background and its payload is discarded, so a
returning sign-in waits on one API call and never regresses verified-email
ownership (a bare public ``/user`` ``email`` string is never accepted as
ownership evidence; only an explicit ``email_verified``/``verified_email``
boolean or GitHub's own verified ``emails`` list is).  New sign-ups and
first-time links wait for both and attach ``emails`` exactly as allauth
does, including the documented ``/user/emails`` 404 that keeps the profile
only. When a single verified address is already available, the UID and
potential claimants are loaded together. A matching UID still takes
precedence and the returned login discards the addresses in that case.

Worker threads carry no measurement context, so the request thread records
both waits itself: ``core.request_phases.outside_calls`` for the access-log
``ext_n``/``ext_ms``, and ``accounts.signin_phases`` ``provider`` for the
phase log.  The preloaded ``SocialAccount`` (or miss) is attached to the
returned ``SocialLogin`` so ``SocialLogin._lookup_by_socialaccount`` avoids
a second ``SocialAccount`` query.
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from http import HTTPStatus
from types import SimpleNamespace
from typing import Any, NamedTuple

from allauth.socialaccount import app_settings
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.providers.github.views import GitHubOAuth2Adapter
from allauth.socialaccount.providers.oauth2.views import OAuth2CallbackView
from django.http import HttpRequest

from accounts.auth import lookup_socialaccount_with_conflict, preload_socialaccount_or_candidates
from accounts.identity_values import normalize_account_email
from accounts.signin_phases import _current as _signin_current
from core import request_phases


class _Fetched(NamedTuple):
    """One provider fetch: ``payload`` (or ``None``), its wall time, or its error."""

    payload: Any
    elapsed_ms: float
    error: BaseException | None


def _fetch_profile(profile_url: str, headers: dict[str, str]) -> _Fetched:
    """``GET /user`` on this worker's pooled session; never raises."""

    started = time.perf_counter()
    try:
        with get_adapter().get_requests_session() as sess:
            resp = sess.get(profile_url, headers=headers)
            resp.raise_for_status()
            return _Fetched(resp.json(), (time.perf_counter() - started) * 1000.0, None)
    except Exception as error:  # Caller decides: profile errors always fail.
        return _Fetched(None, (time.perf_counter() - started) * 1000.0, error)


def _fetch_emails(emails_url: str, headers: dict[str, str]) -> _Fetched:
    """``GET /user/emails`` on this worker's pooled session; never raises.

    A 404 keeps the profile only (documented GitHub behaviour); any other
    failure is returned for the caller, which raises it only when the
    addresses were actually needed.
    """

    started = time.perf_counter()
    try:
        with get_adapter().get_requests_session() as sess:
            resp = sess.get(emails_url, headers=headers)
            if resp.status_code == HTTPStatus.NOT_FOUND:
                return _Fetched(None, (time.perf_counter() - started) * 1000.0, None)
            resp.raise_for_status()
            return _Fetched(resp.json(), (time.perf_counter() - started) * 1000.0, None)
    except Exception as error:  # Caller raises only when it waited for a new link.
        return _Fetched(None, (time.perf_counter() - started) * 1000.0, error)


def _record_provider_ms(elapsed_ms: float) -> None:
    """Record one waited provider call on the request thread (workers have no context)."""

    phases = _signin_current.get()
    if phases is not None:
        phases.add("provider", elapsed_ms)


def _profile_verified_emails(extra_data: dict[str, Any]) -> list[dict[str, Any]] | None:
    """Return synthesized ``emails`` only when ``/user`` carries an explicit verified boolean.

    GitHub's public ``/user`` ``email`` field has no verification flag of its
    own and can be set to an unverified address, so a bare ``email`` string is
    never accepted as ownership evidence.  Only an explicit boolean assertion
    (``email_verified is True`` or ``verified_email is True``) allows skipping
    ``GET /user/emails`` for an unlinked ``(provider, uid)``.
    """

    raw_email = extra_data.get("email")
    if not isinstance(raw_email, str) or not raw_email.strip():
        return None
    if extra_data.get("email_verified") is True or extra_data.get("verified_email") is True:
        return [{"email": raw_email.strip(), "verified": True, "primary": True}]
    return None


def _single_verified_address(payload: Any) -> str | None:
    """A hint for the combined UID/claim query, never ownership evidence by itself."""
    if not isinstance(payload, list) or len(payload) != 1:
        return None
    item = payload[0]
    if not isinstance(item, dict) or item.get("verified") is not True:
        return None
    email = normalize_account_email(item.get("email"))
    if not email or "\x00" in email or len(email) > 254:
        return None
    return email


class ConcurrentGitHubOAuth2Adapter(GitHubOAuth2Adapter):
    """``GitHubOAuth2Adapter`` that fetches profile and addresses concurrently."""

    headers = {"Accept": "application/json"}

    def complete_login(self, request: HttpRequest, app, token, **kwargs):
        headers = {"Authorization": f"token {token.token}"}
        preload = SimpleNamespace()
        if app_settings.QUERY_EMAIL:
            extra_data, account, miss = self._fetch_concurrent(headers, preload)
        else:
            profile = _fetch_profile(self.profile_url, headers)
            if profile.error is not None:
                raise profile.error
            _record_provider_ms(profile.elapsed_ms)
            extra_data = profile.payload
            uid_raw = extra_data.get("id")
            uid = str(uid_raw) if uid_raw is not None else ""
            account = lookup_socialaccount_with_conflict(self.provider_id, uid) if uid else None
            miss = None if account is not None else ((self.provider_id, uid) if uid else None)
        login = self.get_provider().sociallogin_from_response(request, extra_data)
        if hasattr(login, "__dict__"):
            if account is not None:
                login._dtc_preloaded_socialaccount = account  # type: ignore[attr-defined]
            elif miss is not None:
                login._dtc_preloaded_socialaccount_miss = miss  # type: ignore[attr-defined]
                if hasattr(preload, "_dtc_preloaded_candidates"):
                    login._dtc_preloaded_candidates = preload._dtc_preloaded_candidates
        return login

    def _fetch_concurrent(
        self, headers: dict[str, str], preload: SimpleNamespace
    ) -> tuple[dict[str, Any], Any | None, tuple[str, str] | None]:
        """Fire ``/user`` + ``/user/emails`` together; wait only for what the sign-in needs."""

        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="github-oauth")
        joined = False
        try:
            with request_phases.outside_calls(1):
                profile_future = pool.submit(_fetch_profile, self.profile_url, headers)
                emails_future = pool.submit(_fetch_emails, self.emails_url, headers)
                profile = profile_future.result()
            if profile.error is not None:
                pool.shutdown(wait=False)
                joined = True
                raise profile.error
            _record_provider_ms(profile.elapsed_ms)
            extra_data = profile.payload
            uid_raw = extra_data.get("id")
            uid = str(uid_raw) if uid_raw is not None else ""
            # Never delay a returning member for addresses. If one verified
            # address is already available, reuse Google's single UID/claim
            # probe. pre_social_login still checks the exact provider, UID and
            # allauth-cleaned verified addresses before consuming candidates.
            verified_from_profile = _profile_verified_emails(extra_data)
            ready = verified_from_profile
            if ready is None and emails_future.done():
                ready = emails_future.result().payload
            if uid and (email := _single_verified_address(ready)):
                preload_socialaccount_or_candidates(
                    preload, provider=self.provider_id, uid=uid, emails=(email,)
                )
                account = getattr(preload, "_dtc_preloaded_socialaccount", None)
            else:
                account = lookup_socialaccount_with_conflict(self.provider_id, uid) if uid else None
            miss = None if account is not None else ((self.provider_id, uid) if uid else None)
            if account is not None:
                # Returning member: the pipeline never inspects addresses, so
                # do not wait for them; the in-flight call finishes in the
                # background and releases its pool connection.
                pool.shutdown(wait=False)
                joined = True
                return extra_data, account, None
            if verified_from_profile:
                extra_data["emails"] = verified_from_profile
                pool.shutdown(wait=False)
                joined = True
                return extra_data, None, miss
            with request_phases.outside_calls(1):
                emails = emails_future.result()
            _record_provider_ms(emails.elapsed_ms)
            if emails.error is not None:
                raise emails.error
            if emails.payload is not None:
                extra_data["emails"] = emails.payload
            return extra_data, None, miss
        finally:
            if not joined:
                pool.shutdown(wait=True)


oauth2_callback = OAuth2CallbackView.adapter_view(ConcurrentGitHubOAuth2Adapter)
