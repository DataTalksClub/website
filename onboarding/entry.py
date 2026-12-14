"""How a domain's own signup form hands a visitor to the onboarding engine.

The course page, a worksheet page and the newsletter form keep their forms
and their own checks (open for registration, the referral rule, the required
newsletter box, the course's questions).  When the person still has to
complete the profile step -- a visitor, a signed-in member with no saved bio,
or whose address is not verified yet -- the form's valid answers are carried
in this browser's session to ``/onboarding/<action>/`` (``begin``), the
questionnaire adds the profile's bio and links and the address, and the
intent stores everything until the emailed link completes it.  A member whose
profile step is done and whose address is verified keeps the domain's
existing one-click path.

Event seats are taken with one click instead (t4430u) and never hand off
here; the ``event`` action below only completes intents begun before that.

Only server-side values travel here: the action's context comes from the
domain view (a course, a worksheet, a remembered invite), never from the
questionnaire's own form.
"""

from __future__ import annotations

from typing import Any

from django.http import HttpRequest, HttpResponseRedirect
from django.urls import reverse

from . import services

#: ``{action: {"context": {...}, "answers": {...}, "email": str, "newsletter": bool|None}}``
SESSION_CARRY = "onboarding_carry"


def needs_questionnaire(user: Any) -> bool:
    """Whether this viewer goes through the profile step (the questionnaire) before the action."""

    if user is None or not getattr(user, "is_authenticated", False):
        return True
    return not services.member_can_reuse(user)


def begin(
    request: HttpRequest,
    action: str,
    *,
    context: dict[str, Any],
    answers: dict[str, Any] | None = None,
    email: str = "",
    newsletter: bool | None = None,
) -> HttpResponseRedirect:
    """Carry a domain form's answers to the questionnaire and go there.

    ``newsletter`` is the form's own newsletter answer: ``None`` when the
    form did not ask (the questionnaire asks), otherwise the explicit
    answer, which the questionnaire does not ask again.
    """

    if action == "slack":
        # Slack joins only on /slack (intake 2955fb98); nothing to carry.
        from .slack_join import join_url

        response = HttpResponseRedirect(join_url())
        response["Cache-Control"] = "private, no-store, max-age=0"
        return response
    carry = dict(request.session.get(SESSION_CARRY) or {})
    carry[action] = {
        "context": dict(context),
        "answers": dict(answers or {}),
        "email": str(email or "")[:254],
        "newsletter": newsletter,
    }
    request.session[SESSION_CARRY] = carry
    response = HttpResponseRedirect(reverse("onboarding:start", args=[action]))
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


def carried(request: HttpRequest, action: str) -> dict[str, Any] | None:
    value = (request.session.get(SESSION_CARRY) or {}).get(action)
    return value if isinstance(value, dict) else None


def forget(request: HttpRequest, action: str) -> None:
    carry = dict(request.session.get(SESSION_CARRY) or {})
    if carry.pop(action, None) is not None:
        request.session[SESSION_CARRY] = carry
