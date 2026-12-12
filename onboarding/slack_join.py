"""Join Slack on the public ``/slack`` page (intake 2955fb98, ac_revision 4).

``/slack`` is the only page that renders the Slack profile-completion form.
The plain landing stays one shared, cacheable page for anonymous readers; the
Join Slack action goes to ``/slack?join=1#join``, a private (``no-store``)
state of the same landing with one panel for this viewer:

* ``signin``      -- signed out: "Create a free account" (primary) and "Sign in"
  (secondary), both returning here with the link's invite/partner context. No
  form before sign-in;
* ``member``      -- the trusted roster links this account to a current Slack
  member: workspace access, no questionnaire, nothing written or sent;
* ``application`` -- the account already has a Slack request (or a completed
  Slack signup): its status and a link to the request page;
* ``form``        -- the profile-completion form, prefilled from the profile.
  It posts back to ``/slack?join=1`` (CSRF-protected, rate limited) and goes
  through the onboarding engine's own ``start_intent`` -- the same account
  verification link, explicit newsletter consent, invitation and partner-code
  handling the retired ``/onboarding/slack/`` page used. No second workflow.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.urls import reverse

from accounts.services import newsletter_consent

from . import services
from .forms import SlackEntranceForm
from .models import PendingIntent
from .partner_codes import remembered_code_value, usable_code
from .partners import PARTNER_CODE_KEY, clean_partner_code

MAX_INVITE_LENGTH = 512


def join_url(query: dict[str, str] | None = None) -> str:
    """``/slack?join=1`` plus the carried link context, anchored at the panel."""

    params = {"join": "1", **(query or {})}
    return f"/slack?{urlencode(params)}#join"


def carried_query(source: Any) -> dict[str, str]:
    """The link context a Join entry carries: a member invitation, a partner code.

    Both partner spellings (``?partner=`` and the ``?code=`` alias) are kept
    as they came; an invitation is kept as an opaque string (its signature is
    checked when the request is made).
    """

    query: dict[str, str] = {}
    for key in ("invite", "partner", "code"):
        value = source.get(key)
        if not isinstance(value, str) or not value:
            continue
        if key == "invite":
            if len(value) <= MAX_INVITE_LENGTH:
                query[key] = value
        elif clean_partner_code(value):
            query[key] = value
    return query


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Referrer-Policy"] = "same-origin"
    return response


def redirect_to_join(source: Any) -> HttpResponse:
    return _private(HttpResponseRedirect(join_url(carried_query(source))))


def _signed_in(request: HttpRequest) -> Any:
    return request.user if request.user.is_authenticated else None


def _asks_newsletter(user: Any) -> bool:
    if newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_ACTIVE:
        return False
    return newsletter_consent.registration_asks_newsletter(user)


def _form(request: HttpRequest, user: Any, data: Any = None) -> SlackEntranceForm:
    from slack_access.request_details import profile_initial

    return SlackEntranceForm(
        data,
        initial=profile_initial(user),
        ask_email=False,
        ask_newsletter=_asks_newsletter(user),
    )


def _start_context(request: HttpRequest, source: Any) -> dict[str, str]:
    """The opaque context for the intent: invitation, partner code (or the remembered one)."""

    query = carried_query(source)
    context: dict[str, str] = {}
    if query.get("invite"):
        context["invite"] = query["invite"]
    code = clean_partner_code(query.get("partner")) or clean_partner_code(query.get("code"))
    if not code:
        code = remembered_code_value(request)
    if code:
        context[PARTNER_CODE_KEY] = code
    return context


def join_panel(request: HttpRequest, *, form: SlackEntranceForm | None = None) -> dict[str, Any]:
    """The panel's context for this viewer; every value is private to them."""

    from slack_access.existing_member import WORKSPACE_URL, current_member
    from slack_access.forms import PROFILE_STEP_LEDE, PROFILE_STEP_TITLE
    from slack_access.models import Application

    user = _signed_in(request)
    query = carried_query(request.GET)
    if user is None:
        back = join_url(query)
        return {
            "state": "signin",
            "login_url": f"{reverse('account_login')}?{urlencode({'next': back})}",
            "signup_url": f"{reverse('account_signup')}?{urlencode({'next': back})}",
        }
    application = Application.objects.filter(user=user).first()
    if current_member(user) is not None and (
        application is None or application.state == Application.State.PENDING
    ):
        return {"state": "member", "workspace_url": WORKSPACE_URL}
    if (
        application is not None
        or PendingIntent.objects.filter(
            user=user, action="slack", completed_at__isnull=False
        ).exists()
    ):
        return {
            "state": "application",
            "application": application,
            "request_url": reverse("slack-access:application"),
        }
    context = _start_context(request, request.POST if request.method == "POST" else request.GET)
    return {
        "state": "form",
        "form": form if form is not None else _form(request, user),
        "action": join_url(),
        "hidden": {
            name: value
            for name, value in (
                ("invite", context.get("invite", "")),
                ("partner", context.get(PARTNER_CODE_KEY, "")),
            )
            if value
        },
        "partner_code": usable_code(context.get(PARTNER_CODE_KEY)),
        "needs_verification": not services.member_email_verified(user),
        "account_email": user.email,
        "title": PROFILE_STEP_TITLE,
        "lede": PROFILE_STEP_LEDE,
    }


def submit(request: HttpRequest) -> HttpResponse | SlackEntranceForm:
    """Handle the panel's POST: a response, or the bound form to show again.

    Signed-in only. A current member, or an account that already has a
    request, goes back to the panel, which shows that state; nothing is
    written. Otherwise the profile answers ride the onboarding engine's intent:
    a verified account completes at once (request + profile), anyone else
    gets the account-verification link first.
    """

    from slack_access.existing_member import current_member
    from slack_access.models import Application
    from slack_access.request_details import PROFILE_FIELDS
    from slack_access.shared_links import answers as shared_link_answers

    from .views import OUTCOME_ENVIRON_KEY, _finish, _remember

    user = _signed_in(request)
    if user is None:
        back = join_url(carried_query(request.POST))
        login = f"{reverse('account_login')}?{urlencode({'next': back})}"
        return _private(HttpResponseRedirect(login))
    if current_member(user) is not None or Application.objects.filter(user=user).exists():
        return redirect_to_join(request.POST)
    form = _form(request, user, request.POST)
    if not form.is_valid():
        return form
    cleaned = form.cleaned_data
    try:
        result = services.start_intent(
            action="slack",
            email="",
            user=user,
            entrance=None,
            # A field the post leaves out keeps its stored value. The links
            # members see on the vouch page ride along (intake 7e1fa8d3).
            answers={name: cleaned.get(name, "") for name in PROFILE_FIELDS if name in request.POST}
            | ({"vouch_links": links} if (links := shared_link_answers(form)) else {}),
            context=_start_context(request, request.POST),
            newsletter=cleaned.get("newsletter") is True,
        )
    except services.IntentError as error:
        from .views import _INTENT_ERRORS

        form.add_error(None, _INTENT_ERRORS.get(error.code, _INTENT_ERRORS["ambiguous"]))
        return form
    except ValidationError as error:
        form.add_error(None, error)
        return form
    intent = result.intent
    _remember(request, intent)
    if intent.completed_at is not None:
        request.META[OUTCOME_ENVIRON_KEY] = "at_once"
        return _private(_finish(request, intent))
    if result.confirmation_queued:
        request.META[OUTCOME_ENVIRON_KEY] = "link_queued"
    return _private(HttpResponseRedirect(reverse("onboarding:sent", args=[intent.public_id])))
