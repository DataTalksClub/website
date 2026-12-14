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

from . import pg_writes, services
from .forms import SlackEntranceForm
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


def _form(user: Any, state: services.MemberState, data: Any = None) -> SlackEntranceForm:
    from slack_access.shared_links import account_initial

    return SlackEntranceForm(
        data,
        initial=account_initial(user),
        ask_email=False,
        ask_newsletter=state.asks_slack_newsletter,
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

    from slack_access.existing_member import WORKSPACE_URL
    from slack_access.forms import PROFILE_STEP_TITLE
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
    state = services.member_state(user, slack_join="panel")
    if state.in_slack and state.slack_application_state in (None, Application.State.PENDING):
        return {"state": "member", "workspace_url": WORKSPACE_URL}
    if state.has_slack_application or state.has_completed_slack_intent:
        return {
            "state": "application",
            "application_status": dict(Application.State.choices).get(
                state.slack_application_state or "", state.slack_application_state
            ),
            "request_url": reverse("slack-access:application"),
        }
    context = _start_context(request, request.POST if request.method == "POST" else request.GET)
    return {
        "state": "form",
        "form": form if form is not None else _form(user, state),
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
        "needs_verification": not state.email_verified,
        "account_email": user.email,
        "title": PROFILE_STEP_TITLE,
    }


def _acknowledgement_prelude(user: Any) -> pg_writes.SlackBatchPrelude | None:
    """The rules-acknowledgement ``INSERT``, to ride the at-once completion's batch.

    The same row ``slack_access.rules.record_acknowledgement`` writes (an
    ``INSERT ... ON CONFLICT DO NOTHING``: a repeat submit keeps the first);
    sent with the graph lock and the completion CTE it costs no round trip of
    its own (intake 9d9d2331).  ``None`` off PostgreSQL.
    """

    if not pg_writes.is_postgres():
        return None
    from django.utils import timezone

    from slack_access.forms import RULES_DOCUMENT_PATHS
    from slack_access.models import RulesAcknowledgement

    row = RulesAcknowledgement(
        user=user, acknowledged_at=timezone.now(), documents=list(RULES_DOCUMENT_PATHS)
    )
    sql, params = pg_writes._compile_insert(row, on_conflict="ON CONFLICT DO NOTHING")
    return pg_writes.SlackBatchPrelude(statements=[(sql, params)])


def submit(request: HttpRequest) -> HttpResponse | SlackEntranceForm:
    """Handle the panel's POST: a response, or the bound form to show again.

    Signed-in only. A current member, or an account that already has a
    request, goes back to the panel, which shows that state; nothing is
    written. Otherwise the profile answers ride the onboarding engine's intent:
    a verified account completes at once (request + profile), anyone else
    gets the account-verification link first.
    """

    from slack_access.rules import record_acknowledgement
    from slack_access.services import ApplicationAlreadyExists

    from .views import OUTCOME_ENVIRON_KEY, _finish, _remember

    user = _signed_in(request)
    if user is None:
        back = join_url(carried_query(request.POST))
        login = f"{reverse('account_login')}?{urlencode({'next': back})}"
        return _private(HttpResponseRedirect(login))
    state = services.member_state(user, slack_join="submit")
    if state.has_slack_application or state.in_slack:
        return redirect_to_join(request.POST)
    form = _form(user, state, request.POST)
    if not form.is_valid():
        return form
    cleaned = form.cleaned_data
    acknowledgement = _acknowledgement_prelude(user)
    started = False
    try:
        with pg_writes.slack_batch_prelude(acknowledgement):
            result = services.start_intent(
                action="slack",
                email="",
                user=user,
                entrance=None,
                answers=form.profile_answers(),
                context=_start_context(request, request.POST),
                newsletter=cleaned.get("newsletter") is True,
            )
        started = True
    except ApplicationAlreadyExists:
        return redirect_to_join(request.POST)
    except services.IntentError as error:
        from .views import _INTENT_ERRORS

        form.add_error(None, _INTENT_ERRORS.get(error.code, _INTENT_ERRORS["ambiguous"]))
        return form
    except ValidationError as error:
        form.add_error(None, error)
        return form
    finally:
        # Unless it committed with the at-once completion, write it on its own.
        if not (started and acknowledgement is not None and acknowledgement.sent):
            record_acknowledgement(user)
    intent = result.intent
    if intent.completed_at is not None:
        request.META[OUTCOME_ENVIRON_KEY] = "at_once"
        return _private(_finish(request, intent))
    _remember(request, intent)
    if result.confirmation_queued:
        request.META[OUTCOME_ENVIRON_KEY] = "link_queued"
    return _private(HttpResponseRedirect(reverse("onboarding:sent", args=[intent.public_id])))
