"""GitHub OAuth callback that skips ``/user/emails`` on returning sign-ins.

allauth's ``GitHubOAuth2Adapter.complete_login`` always fetches both
``GET /user`` and ``GET /user/emails`` when ``QUERY_EMAIL`` is enabled, even
for returning members whose ``SocialAccount`` is already linked (where
``ConsolidatingSocialAccountAdapter.pre_social_login`` returns immediately and
never inspects ``email_addresses``, and ``GitHubProvider.extract_extra_data``
discards ``emails``).

This adapter fetches ``GET /user`` on the request thread (reusing the thread's
warm ``_PooledProviderSession``), checks whether ``(provider, uid)`` already
exists, and skips ``GET /user/emails`` for returning members.  The preloaded
``SocialAccount`` (or miss) is attached to the returned ``SocialLogin`` so
``SocialLogin._lookup_by_socialaccount`` avoids a second ``SocialAccount``
query.  New sign-ups and first-time links still fetch ``GET /user/emails`` on
the same keep-alive connection so verified-email matching works unchanged.
"""

from __future__ import annotations

from typing import Any

from allauth.socialaccount import app_settings
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.providers.github.views import GitHubOAuth2Adapter
from allauth.socialaccount.providers.oauth2.views import OAuth2CallbackView
from django.http import HttpRequest

from accounts.auth import lookup_socialaccount_with_conflict


class ConcurrentGitHubOAuth2Adapter(GitHubOAuth2Adapter):
    """``GitHubOAuth2Adapter`` that skips ``/user/emails`` for returning logins."""

    def _get_profile(self, headers: dict[str, str]) -> dict[str, Any]:
        with get_adapter().get_requests_session() as sess:
            resp = sess.get(self.profile_url, headers=headers)
            resp.raise_for_status()
            return resp.json()

    def complete_login(self, request: HttpRequest, app, token, **kwargs):
        headers = {"Authorization": f"token {token.token}"}
        extra_data = self._get_profile(headers)
        uid_raw = extra_data.get("id")
        uid = str(uid_raw) if uid_raw is not None else ""
        account = lookup_socialaccount_with_conflict(self.provider_id, uid) if uid else None
        if account is None and app_settings.QUERY_EMAIL:
            if addresses := self.get_emails(headers):
                extra_data["emails"] = addresses
        login = self.get_provider().sociallogin_from_response(request, extra_data)
        if hasattr(login, "__dict__"):
            if account is not None:
                login._dtc_preloaded_socialaccount = account  # type: ignore[attr-defined]
            elif uid:
                login._dtc_preloaded_socialaccount_miss = (self.provider_id, uid)  # type: ignore[attr-defined]
        return login


oauth2_callback = OAuth2CallbackView.adapter_view(ConcurrentGitHubOAuth2Adapter)
