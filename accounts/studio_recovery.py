"""Sign-in-again handoff for an account whose Studio StaffSession has ended.

A Studio page or a Q&A host page never authorizes on a stale StaffSession:
``authorize_studio_request`` fails closed on an idle-expired, absolute-expired
or revoked one.  But the ordinary site login persists while the Studio session
does not, so an authenticated staff account whose grants and identity state
are intact was left staring at a bare denial (raw JSON on the Q&A host pages,
a plain-text 403 on Studio) with no way forward.

For safe navigational requests these surfaces may offer the canonical
recovery: a normal sign-out that clears the dead reference, followed by the
normal sign-in flow, whose ``user_logged_in`` hook creates a fresh live
StaffSession and returns the person to the path they came from.  The offer
grants nothing by itself — the response is still a denial, no session is
renewed automatically, and non-staff accounts, missing grants, quarantined
identities, and every unsafe method keep the caller's existing denial.
"""

from __future__ import annotations

from django.http import HttpRequest
from django.urls import NoReverseMatch, reverse

from .identity_resolution import identity_state_eligible
from .navigation import login_url_for_path
from .studio_authorization import has_explicit_permission
from .studio_sessions import session_reference

_LOGOUT_FALLBACK_PATH = "/auth/logout/"


def staff_session_renewal(request: HttpRequest, *, permission: str) -> dict[str, str] | None:
    """Return the sign-in-again handoff for one denied safe request, or None.

    The signature is deliberately narrow: an authenticated staff account with
    a bound StaffSession reference (now dead), an explicit grant for
    ``permission``, and an eligible identity state, on a GET or HEAD that the
    caller has just failed to authorize.  Everything else returns None and the
    caller keeps its existing denial, so anonymous visitors, non-staff
    accounts, accounts without the grant, and every API or unsafe-method
    request are unchanged.  Callers must invoke this only after authorization
    has already failed for the request.

    The returned URLs are the two halves of the recovery flow through the
    normal auth surfaces: POST the regular ``logout`` view (clearing the dead
    StaffSession reference with the session), then the regular sign-in page
    with ``next`` set to this request's own local path, where a successful
    login recreates a live StaffSession.  Nothing here creates or refreshes a
    StaffSession; only a real sign-in does.
    """

    if request.method not in ("GET", "HEAD"):
        return None
    user = getattr(request, "user", None)
    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "is_staff", False)
    ):
        return None
    if session_reference(request) is None:
        return None
    if not identity_state_eligible(user):
        return None
    if not has_explicit_permission(user, permission):
        from .course_operator_scope import (
            SCOPED_COURSE_PERMISSIONS,
            has_any_course_operator_scope,
        )

        if not (permission in SCOPED_COURSE_PERMISSIONS and has_any_course_operator_scope(user)):
            return None
    try:
        logout_url = reverse("logout")
    except NoReverseMatch:
        logout_url = _LOGOUT_FALLBACK_PATH
    return {
        "logout_url": logout_url,
        "sign_in_again_url": login_url_for_path(request.get_full_path()),
    }
