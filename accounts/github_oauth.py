"""GitHub OAuth callback that fetches the profile and the addresses at once.

allauth's ``GitHubOAuth2Adapter.complete_login`` makes two API calls after the
token exchange, one after the other: ``GET /user``, then ``GET /user/emails``.
The two are independent (both need only the access token), so a GitHub
sign-in waited for two provider round trips where one would do.  Live
``signin_phases`` logs on 8 Dec 2026 (intake 9faef1b6) showed GitHub
callbacks spending a median of ~1.2 s in three sequential provider calls.

This adapter issues both calls concurrently and then builds the social login
exactly as allauth does: same URLs, same headers, same ``raise_for_status`` on
the profile, same documented 404 handling for ``/user/emails`` and the same
``sociallogin_from_response``.  Nothing about which addresses count as
verified changes; that decision stays in the provider and in
``ConsolidatingSocialAccountAdapter``.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from allauth.socialaccount import app_settings
from allauth.socialaccount.adapter import get_adapter
from allauth.socialaccount.providers.github.views import GitHubOAuth2Adapter
from allauth.socialaccount.providers.oauth2.views import OAuth2CallbackView
from django.http import HttpRequest

from accounts import signin_phases
from core import request_phases

_executor_lock = threading.Lock()
_executor: ThreadPoolExecutor | None = None


def _provider_executor() -> ThreadPoolExecutor:
    """Process-wide pool, created lazily so it never crosses a gunicorn fork."""

    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="github-oauth")
        return _executor


class ConcurrentGitHubOAuth2Adapter(GitHubOAuth2Adapter):
    """``GitHubOAuth2Adapter`` with ``/user`` and ``/user/emails`` in parallel."""

    def _get_profile(self, headers: dict[str, str]) -> dict[str, Any]:
        with get_adapter().get_requests_session() as sess:
            resp = sess.get(self.profile_url, headers=headers)
            resp.raise_for_status()
            return resp.json()

    def complete_login(self, request: HttpRequest, app, token, **kwargs):
        headers = {"Authorization": f"token {token.token}"}
        if not app_settings.QUERY_EMAIL:
            extra_data = self._get_profile(headers)
            return self.get_provider().sociallogin_from_response(request, extra_data)
        # Worker threads carry no sign-in or request measurement context, so
        # the two calls are timed here once, as the wall time the request
        # waited: in the sign-in phases and in the access log's ``ext_ms``
        # (which missed them, intake 3ce11420).
        with (
            signin_phases.timed("provider", exclusive=False),
            request_phases.outside_calls(2),
        ):
            pool = _provider_executor()
            profile = pool.submit(self._get_profile, headers)
            emails = pool.submit(self.get_emails, headers)
            extra_data = profile.result()
            addresses = emails.result()
        if addresses:
            extra_data["emails"] = addresses
        return self.get_provider().sociallogin_from_response(request, extra_data)


oauth2_callback = OAuth2CallbackView.adapter_view(ConcurrentGitHubOAuth2Adapter)
