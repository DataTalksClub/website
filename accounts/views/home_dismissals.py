"""Persist one signed-in-home checklist/nudge dismissal (spec §7.2, §9).

Progressive enhancement: each Skip/No-thanks control is a real form POST that
redirects back to a safe local page; JavaScript may later make it inline.
Only the allowlisted keys in ``accounts.home_dismissals`` may be written.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import HttpRequest, HttpResponse, HttpResponseBadRequest
from django.shortcuts import redirect
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from accounts.home_dismissals import HOME_DISMISSAL_KEYS
from accounts.models import User

# The redirect is always a route name from this allowlist, never a
# caller-supplied path: an arbitrary `next` here would be an open redirect on
# an authenticated POST.
REDIRECT_TARGETS = frozenset({"home"})
# The cohort page's "Your first steps" list returns its reader to the cohort page
# they dismissed an item on.  Only a same-site path under /courses/ is
# accepted, so this is no open redirect either.
RETURN_PATH_PREFIX = "/courses/"


def _course_return_path(request: HttpRequest) -> str:
    path = request.POST.get("return_to", "")
    if not path.startswith(RETURN_PATH_PREFIX) or "\\" in path:
        return ""
    if not url_has_allowed_host_and_scheme(
        path, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        return ""
    return path


def _persist_home_dismissal(user: User, existing: dict[str, object], key: str) -> None:
    """Persist ``key: True`` in ``user.home_dismissals`` with a single-statement UPDATE."""

    dismissals = {**existing, key: True}
    User.objects.filter(pk=user.pk).update(home_dismissals=dismissals)
    user.home_dismissals = dismissals


@login_required
@require_POST
def dismiss_home_item(request: HttpRequest) -> HttpResponse:
    key = request.POST.get("key", "")
    if key not in HOME_DISMISSAL_KEYS:
        return HttpResponseBadRequest("Unknown dismissal key.")

    user = request.user
    existing = user.home_dismissals or {}
    if existing.get(key) is not True:
        _persist_home_dismissal(user, existing, key)

    target = request.POST.get("redirect_to", "home")
    if target not in REDIRECT_TARGETS:
        target = "home"
    if target == "home":
        return_path = _course_return_path(request)
        if return_path:
            return redirect(return_path)
    return redirect(target)
