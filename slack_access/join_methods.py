"""The Slack join pages under ``/community/slack/join/`` (#670).

``/community/slack/join/`` is a simple method chooser. Each method has its
own page, so no form carries more than its method needs:

* ``join/vouch/``    -- ask a member to vouch: the community rules and the
  consent to show the community profile on the vouch page (once, when the
  request opens), then the ready-to-copy vouch link. A member whose community
  profile has no bio first sees "One more step" with one action, "Complete
  community profile", which opens the profile every member edits and returns
  here; a member whose profile is complete skips it.
* ``join/linkedin/`` -- prove ownership of a verified LinkedIn profile: the
  community rules once, then the post template and the review form.
* ``join/code/``     -- a course or live-stream code (``join_code_views``).

A visitor is sent to sign in and comes back to the method they picked; the
link's invitation or partner code travels with them. One request per account
serves every method (``Application`` is one per user), so changing method is a
navigation, never a second request.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from core.db_router import caught_up_replica_reads
from onboarding import pg_writes
from onboarding.partner_codes import clean_partner_code, remembered_code_value, usable_code
from onboarding.partners import PARTNER_CODE_KEY
from onboarding.slack_join import carried_query, join_vouch_url

from . import services, shared_links
from .attribution import attribution_fields
from .existing_member import WORKSPACE_URL
from .forms import JoinRulesForm
from .rate_limits import business_rate
from .views import _linkedin_action, _own_application, _request_status_context, private

VOUCH, LINKEDIN = "vouch", "linkedin"

#: The chooser's methods, in order: the action (the card is its own link)
#: and one sentence on what it asks.
METHODS = (
    (VOUCH, "Ask a member to vouch", "Share your vouch link with a DataTalks.Club Slack member."),
    (
        LINKEDIN,
        "Verify with LinkedIn",
        "Publish a short public post from your verified LinkedIn profile.",
    ),
    ("code", "Enter a code", "Use a code from a course or live stream."),
)

_METHOD_ROUTES = {"vouch": "slack-access:join-vouch", "linkedin": "slack-access:join-linkedin"}


def join_paths() -> frozenset[str]:
    """The join pages' paths (what a new account returns to after signup)."""

    return frozenset(
        reverse(name)
        for name in ("slack-access:join", *_METHOD_ROUTES.values(), "slack-access:join-code")
    )


def _method_url(key: str, query: dict[str, str] | None = None) -> str:
    url = reverse("slack-access:join-code" if key == "code" else _METHOD_ROUTES[key])
    return f"{url}?{urlencode(query)}" if query else url


def methods(request: HttpRequest, query: dict[str, str] | None = None) -> list[dict[str, str]]:
    """The chooser's cards, each carrying the link's own context."""

    return [
        {"key": key, "title": title, "text": text, "url": _method_url(key, query)}
        for key, title, text in METHODS
    ]


@private
@require_http_methods(["GET", "HEAD"])
def join(request: HttpRequest) -> HttpResponse:
    """``/community/slack/join/``: pick how to join, nothing else.

    Public and the same for everyone, so it can be shared and cached; the
    method pages are where a visitor signs in and returns to the method.
    """

    query = carried_query(request.GET)
    user = request.user if request.user.is_authenticated else None
    if user is not None and (user.email or "").strip():
        from onboarding.services import member_state

        from .existing_member import current_member

        state = member_state(user)
        if (
            state.has_slack_application
            or state.has_completed_slack_intent
            or state.in_slack
            or current_member(user) is not None
        ):
            # The request page shows the status above this same chooser; a
            # current member sees its workspace access there.
            target = reverse("slack-access:application")
            return redirect(f"{target}?{urlencode(query)}" if query else target)
    return render(request, "slack_access/join.html", {"methods": methods(request, query)})


def _member_state(user: Any, *, submit: bool):
    from onboarding.services import member_state

    # A submit also needs completion eligibility. Reuse that same read when
    # the onboarding engine starts the intent.
    return member_state(user, slack_join="submit" if submit else "panel")


def _status_page(request: HttpRequest, current, method: str, **extra) -> HttpResponse:
    """A request that no longer waits for a vouch: its status, and the other methods."""

    return render(
        request,
        f"slack_access/join_{method}.html",
        {
            "state": "status",
            "method": method,
            **_request_status_context(
                request, current, route_action=reverse("slack-access:application")
            ),
            **extra,
        },
    )


def _start_context(request: HttpRequest, source: Any) -> dict[str, str]:
    """The opaque context for the request: invitation, partner code (or the remembered one)."""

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


def _hidden(context: dict[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in (
            ("invite", context.get("invite", "")),
            ("partner", context.get(PARTNER_CODE_KEY, "")),
        )
        if value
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


def _open_request(
    request: HttpRequest, answers: dict[str, Any], *, back: str
) -> tuple[HttpResponse | None, Any]:
    """Open the request through the onboarding engine.

    Returns ``(response, None)`` when the engine sent the verification link or
    finished at once, ``(None, None)`` when the request already existed, or
    ``(None, error)`` for a refusal the form shows (an intent error, a
    validation error). The engine's own account-verification link, invitation
    and partner-code handling are unchanged.
    """

    from onboarding import services as onboarding
    from onboarding.views import OUTCOME_ENVIRON_KEY, _finish, _remember
    from slack_access.rules import record_acknowledgement

    acknowledgement = _acknowledgement_prelude(request.user)
    started = False
    try:
        with pg_writes.slack_batch_prelude(acknowledgement):
            result = onboarding.start_intent(
                action="slack",
                email="",
                user=request.user,
                entrance=None,
                answers=answers,
                context=_start_context(request, request.POST),
                newsletter=False,
            )
        started = True
    except services.ApplicationAlreadyExists:
        return None, None
    except (onboarding.IntentError, ValidationError) as error:
        return None, error
    finally:
        # A failed batch rolled back its acknowledgement. Persist it separately
        # as on paths that completed without the PostgreSQL batch.
        sent = acknowledgement is not None and acknowledgement.sent
        if started != sent:
            record_acknowledgement(request.user)
    intent = result.intent
    if intent.completed_at is not None:
        request.META[OUTCOME_ENVIRON_KEY] = "at_once"
        _finish(request, intent)  # the handler's own on-finish side effects
        # The request is open: back to the method's page, where its link or
        # its code is ready (not the request page's chooser).
        response = redirect(back)
        response["Cache-Control"] = "private, no-store, max-age=0"
        return response, None
    _remember(request, intent)
    if result.confirmation_queued:
        request.META[OUTCOME_ENVIRON_KEY] = "link_queued"
    response = redirect("onboarding:sent", intent.public_id)
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response, None


def _back_url(request: HttpRequest, method: str) -> str:
    """The method's own page, keeping the link's context."""

    query = carried_query(request.GET)
    url = reverse(_METHOD_ROUTES[method])
    return f"{url}?{urlencode(query)}" if query else url


def _form_error(form: JoinRulesForm, error: Any) -> None:
    """Show an engine refusal on the form, the way the questionnaire does."""

    from onboarding.views import _INTENT_ERRORS

    if isinstance(error, ValidationError):
        form.add_error(None, error)
        return
    form.add_error(
        None, _INTENT_ERRORS.get(getattr(error, "code", ""), _INTENT_ERRORS["ambiguous"])
    )


def _vouch_page(
    request: HttpRequest,
    current,
    *,
    form: JoinRulesForm | None = None,
    ask_rules: bool = False,
) -> HttpResponse:
    """The vouch page in one of its states, each with one action.

    ``step``   -- the community profile has no bio and nothing is shared yet:
    "One more step" and its one action, the profile editor.
    ``form``   -- the rules (when the request is not open yet) and the consent
    to show the community profile: "Get my vouch link".
    ``ready``  -- the ready-to-copy link; "One more step" above it when the
    profile has no bio, and the consent form again when the profile changed
    since it was approved.
    """

    user = request.user
    complete = shared_links.profile_is_complete(user)
    consented = current is not None and current.vouch_profile_consented_at is not None
    awaiting = shared_links.awaiting(current)
    stale = consented and shared_links.changed(user, current)
    if form is None:
        if current is None or not awaiting:
            state = "step" if not complete else "form"
            if state == "form":
                form = JoinRulesForm(ask_consent=True, ask_attribution=True)
                ask_rules = True
        elif not consented:
            state = "step" if not complete else "form"
            if state == "form":
                form = JoinRulesForm(ask_rules=False, ask_consent=True)
        else:
            state = "ready"
            if stale and complete:
                form = JoinRulesForm(ask_rules=False, ask_consent=True)
    else:
        state = "form"
        # A refused re-share (the consent tick missing on a stale, previously
        # approved profile) stays in the ready state: the old link and the
        # stale warning keep their places and the error rides the "Share my
        # updated profile" form.  The approved profile is republished only on
        # an explicit consent, so nothing changes here until the form is
        # valid.
        if awaiting and stale and complete:
            state = "ready"
    if state == "step":
        form = None
    context_values = _start_context(request, request.GET)
    show_link = awaiting and consented and state != "step"
    context = {
        "state": state,
        "method": VOUCH,
        "form": form,
        "ask_rules": ask_rules,
        "reconfirm": state == "ready" and form is not None,
        "stale": stale and complete,
        "profile_complete": complete,
        "profile_shared": consented,
        "profile_form_url": _profile_form_url(request),
        "hidden": _hidden(context_values) if current is None else {},
        "partner_code": usable_code(context_values.get(PARTNER_CODE_KEY))
        if current is None
        else None,
        "vouch_url": (
            request.build_absolute_uri(reverse("slack-access:vouch", args=[current.vouch_key]))
            if show_link and current.vouch_key is not None
            else ""
        ),
    }
    return render(request, "slack_access/join_vouch.html", context)


def _profile_form_url(request: HttpRequest) -> str:
    """The community profile editor, returning to this page's vouch link."""

    from courses.services.learner_profile_gate import profile_form_url

    back = join_vouch_url(carried_query(request.GET), fragment="vouch-link")
    return profile_form_url(back)


def _linkedin_page(
    request: HttpRequest, current, *, form: JoinRulesForm | None = None, linkedin_form=None
) -> HttpResponse:
    if current is None:
        state = "form"
        if form is None:
            form = JoinRulesForm(ask_attribution=True)
    else:
        state = "route"
    context_values = _start_context(request, request.GET)
    context = {
        "state": state,
        "method": LINKEDIN,
        "form": form,
        "hidden": _hidden(context_values),
        "partner_code": usable_code(context_values.get(PARTNER_CODE_KEY)),
        **_request_status_context(request, current, linkedin_form=linkedin_form),
    }
    return render(request, "slack_access/join_linkedin.html", context)


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def join_vouch(request: HttpRequest) -> HttpResponse:
    """``/community/slack/join/vouch/``: the vouch method on its own page."""

    user = request.user
    with caught_up_replica_reads():
        state = _member_state(user, submit=request.method == "POST")
        if state.in_slack:
            return render(
                request,
                "slack_access/join_vouch.html",
                {"state": "member", "method": VOUCH, "workspace_url": WORKSPACE_URL},
            )
        current = _own_application(user) if state.has_slack_application else None
        if current is None and state.has_completed_slack_intent:
            # A completed signup that could not open a request (a revoked
            # account) keeps the request page's own explanation.
            return redirect("slack-access:application")
        if request.method != "POST":
            if current is not None and not shared_links.awaiting(current):
                return _status_page(request, current, VOUCH)
            return _vouch_page(request, current)
        # A vouch link is issued only for a community profile with a bio
        # (#670): a direct POST without one gets the "One more step" state and
        # writes nothing -- no request, no acknowledgement, no consent.  A
        # request whose consent predates the profile keeps its working link
        # (its state renders it above the step), but a new consent, first or
        # again, waits for the bio like everything else.
        if not shared_links.profile_is_complete(user):
            return _vouch_page(request, current)
        if current is None:
            form = JoinRulesForm(request.POST, ask_consent=True, ask_attribution=True)
            if not form.is_valid():
                return _vouch_page(request, current, form=form, ask_rules=True)
            outcome, error = _open_request(
                request,
                {**attribution_fields(form.cleaned_data), shared_links.CONSENT_FIELD: True},
                back=_back_url(request, VOUCH),
            )
            if error is not None:
                _form_error(form, error)
                return _vouch_page(request, current, form=form, ask_rules=True)
            if outcome is not None:
                return outcome
            current = _own_application(user)
        else:
            if not shared_links.awaiting(current):
                return redirect("slack-access:join-vouch")
            form = JoinRulesForm(request.POST, ask_rules=False, ask_consent=True)
            if not form.is_valid():
                return _vouch_page(request, current, form=form)
            shared_links.consent(user)
        return redirect(join_vouch_url(carried_query(request.GET), fragment="vouch-link"))


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def join_linkedin(request: HttpRequest) -> HttpResponse:
    """``/community/slack/join/linkedin/``: the LinkedIn method on its own page."""

    user = request.user
    action = request.POST.get("action") if request.method == "POST" else None
    with caught_up_replica_reads():
        state = _member_state(user, submit=request.method == "POST")
        if state.in_slack:
            return render(
                request,
                "slack_access/join_linkedin.html",
                {"state": "member", "method": LINKEDIN, "workspace_url": WORKSPACE_URL},
            )
        current = _own_application(user) if state.has_slack_application else None
        if current is None and state.has_completed_slack_intent:
            return redirect("slack-access:application")
        if action in {"linkedin_code", "linkedin"}:
            if current is None:
                return redirect("slack-access:join-linkedin")
            outcome = _linkedin_action(request, action, back="slack-access:join-linkedin")
            if isinstance(outcome, HttpResponse):
                return outcome
            return _linkedin_page(request, current, linkedin_form=outcome)
        if request.method == "POST":
            if current is not None:
                return redirect("slack-access:join-linkedin")
            form = JoinRulesForm(request.POST, ask_attribution=True)
            if not form.is_valid():
                return _linkedin_page(request, current, form=form)
            outcome, error = _open_request(
                request, attribution_fields(form.cleaned_data), back=_back_url(request, LINKEDIN)
            )
            if error is not None:
                _form_error(form, error)
                return _linkedin_page(request, current, form=form)
            if outcome is not None:
                return outcome
            # Opened at once: the method's own next step, the post's code.
            services.linkedin_code(user)
        if current is not None and (
            current.state != current.State.PENDING
            or current.sponsor_id is not None
            or current.awaiting_manual_renewal
        ):
            return _status_page(request, current, LINKEDIN)
        return _linkedin_page(request, current)


def own_vouch_actions(request: HttpRequest, current) -> dict[str, str | bool]:
    """The applicant's own view of their vouch page: what to do next, if anything.

    One action per state: complete the community profile (its editor returns
    here), or share the profile on the vouch method's page when it was never
    shared or changed since it was approved.
    """

    user = request.user
    complete = shared_links.profile_is_complete(user)
    if not complete:
        return {
            "profile_complete": False,
            "profile_stale": False,
            "own_action_url": _profile_form_url(request),
            "own_action_label": "Complete community profile",
        }
    if current.vouch_profile_consented_at is None or shared_links.changed(user, current):
        return {
            "profile_complete": True,
            "profile_stale": shared_links.changed(user, current),
            "own_action_url": join_vouch_url(carried_query(request.GET), fragment="vouch-link"),
            "own_action_label": "Review and share again"
            if current.vouch_profile_consented_at is not None
            else "Share your profile",
        }
    return {
        "profile_complete": True,
        "profile_stale": False,
        "own_action_url": "",
        "own_action_label": "",
    }


def appeal_vouch_context(request: HttpRequest, application) -> dict:
    """The appeal page's vouch link: the same "one more step", never an editor fold."""

    if application is None or application.vouch_key is None:
        return {"appeal_vouch_url": "", "profile_complete": True, "profile_form_url": ""}
    return {
        "appeal_vouch_url": request.build_absolute_uri(
            reverse("slack-access:vouch", args=[application.vouch_key])
        ),
        "profile_complete": shared_links.profile_is_complete(request.user),
        "profile_form_url": _profile_form_url(request),
    }
