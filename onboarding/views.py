"""The onboarding pages: questionnaire, check your email, confirm, result.

Every page is private (no-store, noindex, same-origin referrer): the confirm
path carries an opaque token and the others show a person's own request.
The confirm link's GET only shows the page; the one button's POST completes,
so a mail scanner that follows the link confirms nobody.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.contrib.auth import login
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import patch_vary_headers
from django.utils.http import http_date
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.services import newsletter_consent

from . import entry, pg_writes, services
from .forms import EntranceForm
from .models import PendingIntent
from .partner_codes import remembered_code_value, usable_code
from .partners import PARTNER_CODE_KEY, clean_partner_code
from .registry import GENERAL_LEDE, ActionHandler, PageCopy, get_handler

SESSION_INTENTS = "onboarding_intents"
MAX_REMEMBERED = 10
LOGIN_BACKEND = "accounts.backends.DurableAccountBackend"
OUTCOME_ENVIRON_KEY = "dtc.onboarding"


def private(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    @wraps(view)
    @never_cache
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        response = view(request, *args, **kwargs)
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return wrapped


def _prepare_start_session_fold(
    request: HttpRequest, action_kind: str
) -> pg_writes.PgSessionFold | None:
    if (
        not pg_writes.is_postgres()
        or settings.SESSION_COOKIE_NAME not in request.COOKIES
        or not request.session.session_key
        or getattr(request.session, "_cycled", False)
    ):
        return None
    create_instance = getattr(request.session, "create_model_instance", None)
    if not callable(create_instance):
        return None
    expected_pub = uuid.uuid4()
    cand = dict(request.session.items())
    carry_map = dict(cand.get(entry.SESSION_CARRY) or {})
    if carry_map.pop(action_kind, None) is not None:
        cand[entry.SESSION_CARRY] = carry_map
    existing = cand.get(SESSION_INTENTS)
    known = [val for val in (existing or []) if isinstance(val, str)]
    pub_str = str(expected_pub)
    if pub_str in known:
        known.remove(pub_str)
    known.append(pub_str)
    updated = known[-MAX_REMEMBERED:]
    if existing != updated:
        cand[SESSION_INTENTS] = updated
    obj: Any = create_instance(cand)
    return pg_writes.PgSessionFold(
        session_key=str(request.session.session_key),
        session_data=str(obj.session_data),
        expire_date=obj.expire_date,
        expected_public_id=expected_pub,
    )


def _apply_folded_session_cookie(request: HttpRequest, response: HttpResponse) -> None:
    session_key = request.session.session_key
    if request.session.is_empty() or not session_key:
        return
    if request.session.get_expire_at_browser_close():
        max_age = None
        expires = None
    else:
        max_age = request.session.get_expiry_age()
        expires = http_date(time.time() + max_age)
    samesite: Any = settings.SESSION_COOKIE_SAMESITE
    response.set_cookie(
        settings.SESSION_COOKIE_NAME,
        session_key,
        max_age=max_age,
        expires=expires,
        domain=settings.SESSION_COOKIE_DOMAIN,
        path=settings.SESSION_COOKIE_PATH,
        secure=bool(settings.SESSION_COOKIE_SECURE),
        httponly=bool(settings.SESSION_COOKIE_HTTPONLY),
        samesite=samesite,
    )
    patch_vary_headers(response, ("Cookie",))


def _remember(request: HttpRequest, intent: PendingIntent) -> None:
    existing = request.session.get(SESSION_INTENTS)
    known = [value for value in (existing or []) if isinstance(value, str)]
    public_id = str(intent.public_id)
    if public_id in known:
        known.remove(public_id)
    known.append(public_id)
    updated = known[-MAX_REMEMBERED:]
    if existing != updated:
        request.session[SESSION_INTENTS] = updated


def _owned(request: HttpRequest, public_id: Any) -> PendingIntent:
    """An intent this browser started or confirmed; anything else is a 404."""

    from django.db import DEFAULT_DB_ALIAS

    if str(public_id) not in request.session.get(SESSION_INTENTS, []):
        raise Http404("Unknown request.")
    intent = PendingIntent.objects.filter(public_id=public_id).select_related("user").first()
    if intent is None and services._reads_standby():
        intent = (
            PendingIntent.objects.using(DEFAULT_DB_ALIAS)
            .filter(public_id=public_id)
            .select_related("user")
            .first()
        )
    if intent is None:
        raise Http404("Unknown request.")
    return intent


#: The done page's columns: the template reads ``action`` (the handler),
#: ``result_url``/``result_message`` and ``completed_at``; the view compares
#: ``user_id``.  The large JSON blobs (``context``/``answers``/``entrance``)
#: and the ``user`` join never render here, so the fetch defers them and
#: skips the join (intake 9e9b2e97).
_DONE_ONLY_FIELDS = (
    "public_id",
    "action",
    "completed_at",
    "result_url",
    "result_message",
    "user_id",
)


def _owned_done(request: HttpRequest, public_id: Any) -> PendingIntent:
    """The done page's intent, slim: ownership first, then a narrow standby read.

    Session ownership is checked before any SQL, so a foreign ``public_id``
    404s with zero intent queries.  The fetch is ``.only()`` over the six
    columns the page renders (no ``user`` join, no JSON blobs) with the same
    standby-then-primary fallback as ``_owned`` for replica lag.
    """

    from django.db import DEFAULT_DB_ALIAS

    if str(public_id) not in request.session.get(SESSION_INTENTS, []):
        raise Http404("Unknown request.")
    intent = PendingIntent.objects.filter(public_id=public_id).only(*_DONE_ONLY_FIELDS).first()
    if intent is None and services._reads_standby():
        intent = (
            PendingIntent.objects.using(DEFAULT_DB_ALIAS)
            .filter(public_id=public_id)
            .only(*_DONE_ONLY_FIELDS)
            .first()
        )
    if intent is None:
        raise Http404("Unknown request.")
    return intent


def _warm_done_templates() -> None:
    """Precompile the done page and its shell/includes at import (intake 9e9b2e97).

    The first render after a rollout otherwise compiles ``onboarding/done.html``
    plus ``public/text_page.html`` and the shell partials/buttons lazily
    (measured 130-476 ms ``rnd`` on prod).  Compiling them here moves that
    cost to worker boot/import, so warm renders stay template-cache hits.
    Fail-open: a missing template backend never breaks the view.
    """

    try:
        from django.template.base import Node, NodeList
        from django.template.library import InclusionNode
        from django.template.loader import get_template
        from django.template.loader_tags import ExtendsNode, IncludeNode

        queue = ["onboarding/done.html"]
        seen: set[str] = set()
        while queue:
            name = queue.pop()
            if name in seen:
                continue
            seen.add(name)
            try:
                loaded = get_template(name)
            except Exception:
                continue
            inner = getattr(loaded, "template", loaded)
            nodelists: list[NodeList] = []
            root_nodelist = getattr(inner, "nodelist", None)
            if isinstance(root_nodelist, NodeList):
                nodelists.append(root_nodelist)
            for nodelist in nodelists:
                for node in nodelist.get_nodes_by_type(Node):
                    target: object = None
                    if isinstance(node, ExtendsNode):
                        target = getattr(node.parent_name, "var", None)
                    elif isinstance(node, IncludeNode):
                        target = getattr(node.template, "var", None)
                    elif isinstance(node, InclusionNode):
                        target = getattr(node, "filename", None)
                    if isinstance(target, str) and target and target not in seen:
                        queue.append(target)
    except Exception:
        pass


try:
    _warm_done_templates()
except Exception:
    pass


def _in_slack(user: Any) -> bool:
    """A current member of the community Slack, by the trusted roster (read-only)."""

    from slack_access.existing_member import current_member

    return user is not None and current_member(user) is not None


def _private_redirect(target: str) -> HttpResponse:
    response = redirect(target)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Referrer-Policy"] = "same-origin"
    return response


def _handler_or_404(action: str) -> ActionHandler:
    handler = get_handler(action)
    if handler is None:
        raise Http404("Unknown signup.")
    return handler


def _signed_in(request: HttpRequest) -> Any:
    return request.user if request.user.is_authenticated else None


def _finish(request: HttpRequest, intent: PendingIntent) -> HttpResponse:
    """A Slack visitor signed in as the request's owner returns to the request."""

    user = _signed_in(request)
    handler = get_handler(intent.action)
    if handler is not None:
        handler.on_finish(request, intent)
    if (
        user is not None
        and user.pk == intent.user_id
        and handler is not None
        and handler.return_to_result
        and intent.result_url.startswith("/")
    ):
        return redirect(intent.result_url)
    return redirect("onboarding:done", public_id=intent.public_id)


def _start_context(request: HttpRequest, source: Any) -> dict[str, str]:
    """The opaque context a start link may carry: a member invitation, a partner code."""

    context: dict[str, str] = {}
    invite = source.get("invite")
    if isinstance(invite, str) and invite:
        context["invite"] = invite
    # A partner link (/p/<code>/) lands with ?partner=; ?code= is the alias.
    code = clean_partner_code(source.get("partner")) or clean_partner_code(source.get("code"))
    if not code:
        code = remembered_code_value(request)
    if code:
        context[PARTNER_CODE_KEY] = code
    return context


@private
@require_http_methods(["GET", "HEAD", "POST"])
def start(request: HttpRequest, action: str) -> HttpResponse:
    handler = _handler_or_404(action)
    user = _signed_in(request)
    carry = entry.carried(request, handler.kind)
    if handler.requires_context and carry is None:
        # An event, course or worksheet signup starts on its own page, whose
        # form supplies what it is for.
        raise Http404("Start from the page you want to sign up on.")
    carried_context = dict((carry or {}).get("context") or {})
    carried_newsletter = (carry or {}).get("newsletter")
    campaign = carried_context.get("campaign") if action == "course" else None
    campaign = campaign if isinstance(campaign, str) and request.method == "POST" else ""
    already_subscribed = (
        handler.newsletter_is_action
        and user is not None
        and newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_ACTIVE
    )
    ask_newsletter = carried_newsletter is None and (
        handler.newsletter_is_action
        or (
            user is None
            or services.member_state(
                user, newsletter_offer=True, course_campaign=campaign
            ).asks_newsletter
        )
    )
    initial: dict[str, Any] = {}
    needs_verification = False
    if user is None:
        initial["email"] = str((carry or {}).get("email") or "")
    else:
        # The profile's stored values; an intro saved before the profile
        # step fills an empty bio. The member confirms or edits them.
        # One member read covers both the prefills and the verification
        # flag (services.member_questionnaire_initial), not two.
        member_initial, needs_verification = services.member_questionnaire_initial(
            user, course_campaign=campaign
        )
        initial.update(member_initial)
    form = EntranceForm(
        request.POST if request.method == "POST" else None,
        initial=initial,
        ask_email=user is None,
        ask_newsletter=bool(ask_newsletter and not already_subscribed),
        newsletter_required=handler.newsletter_is_action,
    )
    start_context = _start_context(
        request, request.POST if request.method == "POST" else request.GET
    )
    if request.method == "POST" and not already_subscribed and form.is_valid():
        cleaned = form.cleaned_data
        newsletter = (
            carried_newsletter is True
            if carried_newsletter is not None
            else cleaned.get("newsletter") is True
        )
        session_fold = _prepare_start_session_fold(request, handler.kind)
        try:
            entrance = services.profile_payload(cleaned)
            action_answers = dict((carry or {}).get("answers") or {})
            result = services.start_intent(
                action=handler.kind,
                email=cleaned.get("email", ""),
                user=user,
                entrance=entrance,
                answers=action_answers,
                context={**carried_context, **start_context},
                newsletter=newsletter,
                session_fold=session_fold,
            )
        except services.IntentError as error:
            form.add_error(None, _INTENT_ERRORS.get(error.code, _INTENT_ERRORS["ambiguous"]))
        except ValidationError as error:
            form.add_error(None, error)
        else:
            intent = result.intent
            entry.forget(request, handler.kind)
            _remember(request, intent)
            can_keep_folded = bool(
                result.session_folded
                and session_fold is not None
                and intent.public_id == session_fold.expected_public_id
                and not settings.SESSION_SAVE_EVERY_REQUEST
            )
            if intent.completed_at is not None:
                request.META[OUTCOME_ENVIRON_KEY] = "at_once"
                response = _finish(request, intent)
                if can_keep_folded and handler.kind != "course":
                    request.session.modified = False
                    _apply_folded_session_cookie(request, response)
                return response
            if result.confirmation_queued:
                request.META[OUTCOME_ENVIRON_KEY] = "link_queued"
            response = redirect("onboarding:sent", public_id=intent.public_id)
            if can_keep_folded:
                request.session.modified = False
                _apply_folded_session_cookie(request, response)
            return response
    return render(
        request,
        "onboarding/start.html",
        {
            "handler": handler,
            "copy": _page_copy(handler, carried_context),
            "form": form,
            "already_subscribed": already_subscribed,
            "start_context": start_context,
            "partner_code": usable_code(start_context.get(PARTNER_CODE_KEY)),
            "login_url": _login_url(request.get_full_path()),
            "needs_verification": needs_verification,
        },
    )


def _page_copy(handler: ActionHandler, context: dict[str, Any]) -> PageCopy:
    """The handler's heading for this context; an unusable context reads generically."""

    try:
        return handler.page_copy(context)
    except (LookupError, ValueError, TypeError, ValidationError):
        return PageCopy(title="Sign up", lede=GENERAL_LEDE, submit="Continue")


_INTENT_ERRORS = {
    "sign_in": "Sign in to your account to continue.",
    "changed": "Your account email changed. Start again to confirm the new address.",
    "ambiguous": (
        "We could not match this address to one account. "
        "Email alexey@datatalks.club and we will sort it out."
    ),
    "expired": "This request has expired. Start again and we will send a new link.",
}


#: The profile step's details as the confirm page lists them.
_PROFILE_LABELS = (
    ("about_me", "Short bio"),
    ("linkedin_url", "LinkedIn"),
    ("x_url", "X"),
    ("personal_website_url", "Website"),
)


def _profile_answers(intent: PendingIntent | None) -> list[tuple[str, str]]:
    """The profile details awaiting confirmation, labelled.

    The Slack request keeps them in ``answers`` and every other signup's
    questionnaire in ``entrance``.  An intent started before the profile step
    (intake 2955fb98) has none: its old answers are never echoed.
    """

    if intent is None:
        return []
    answers = (intent.answers if intent.action == "slack" else intent.entrance) or {}
    if not answers.get("about_me"):
        return []
    return [(label, str(answers[key])) for key, label in _PROFILE_LABELS if answers.get(key)]


def _login_url(next_path: str) -> str:
    return f"{reverse('login')}?{urlencode({'next': next_path})}"


@private
@require_http_methods(["GET", "HEAD", "POST"])
def sent(request: HttpRequest, public_id: Any) -> HttpResponse:
    intent = _owned(request, public_id)
    if intent.completed_at is not None:
        return redirect("onboarding:done", public_id=intent.public_id)
    if (
        request.user.is_authenticated
        and intent.user_id == request.user.pk
        and services.normalized(request.user.email) == intent.email_normalized
        and services.member_email_verified(request.user)
    ):
        try:
            completion = services.complete_intent(intent, proven=False)
        except services.IntentError:
            if intent.action == "slack":
                return redirect(services.slack_join_url())
            return redirect("onboarding:start", action=intent.action)
        return _finish(request, completion.intent)
    try:
        status = services.resend(intent) if request.method == "POST" else ""
    except (services.IntentError, PendingIntent.DoesNotExist):
        raise Http404("Unknown request.") from None
    return render(
        request,
        "onboarding/sent.html",
        {
            "intent": intent,
            "handler": _handler_or_404(intent.action),
            "action_title": services.action_title(intent),
            "resend_status": status,
        },
    )


@private
@require_http_methods(["GET", "HEAD", "POST"])
def confirm(request: HttpRequest, token: str) -> HttpResponse:
    post_action = request.POST.get("action") if request.method == "POST" else None
    intent = services.intent_for_token(
        token, prepare_course=request.method == "POST" and post_action not in {"decline", "resend"}
    )
    if intent is None:
        return _confirm_page(request, None, "invalid", status=404)
    if intent.completed_at is not None:
        _remember(request, intent)
        request.META[OUTCOME_ENVIRON_KEY] = "replayed"
        return redirect("onboarding:done", public_id=intent.public_id)
    if post_action == "decline":
        try:
            declined = services.decline(intent)
        except services.IntentError:
            declined = False
        if not declined:
            return _confirm_page(request, None, "invalid", status=404)
        return _confirm_page(request, None, "declined")
    if post_action == "resend":
        try:
            resend_status = services.resend(intent, from_link=True)
        except services.IntentError:
            return _confirm_page(request, None, "invalid", status=404)
        return _confirm_page(request, intent, "resent", resend_status=resend_status)
    if not services.is_usable(intent):
        return _confirm_page(request, intent, "expired", status=410)
    if request.method != "POST":
        return _confirm_page(request, intent, "ready")
    try:
        completion = services.complete_intent(
            intent, proven=True, will_login=not request.user.is_authenticated
        )
    except services.IntentError as error:
        if error.code == "invalid":
            return _confirm_page(request, None, "invalid", status=404)
        status = 410 if error.code == "expired" else 409
        return _confirm_page(request, intent, error.code, status=status)
    if completion.created_account and not request.user.is_authenticated:
        login(request, completion.user, backend=LOGIN_BACKEND)
    _remember(request, completion.intent)
    request.META[OUTCOME_ENVIRON_KEY] = "replayed" if completion.already_done else "confirmed"
    if (
        completion.intent.action == "course"
        and not request.session.modified
        and request.user.is_authenticated
        and request.user.pk == completion.intent.user_id
        and completion.intent.result_url.startswith("/")
    ):
        from onboarding.handlers.course import member_confirmation_redirect

        response = member_confirmation_redirect(request, completion.intent)
        if response is not None:
            return response
    return _finish(request, completion.intent)


def _confirm_page(
    request: HttpRequest,
    intent: PendingIntent | None,
    outcome: str,
    *,
    status: int = 200,
    resend_status: str = "",
) -> HttpResponse:
    handler = get_handler(intent.action) if intent is not None else None
    return render(
        request,
        "onboarding/confirm.html",
        {
            "intent": intent,
            "handler": handler,
            "action_title": services.action_title(intent) if intent is not None else "",
            # The "we keep your saved details" line only means something for a
            # signed-out start whose address already has an account (this page
            # is reachable only through the emailed link, so it reveals
            # nothing to a stranger): the click then only fills empty fields.
            "existing_account": outcome == "ready"
            and intent is not None
            and intent.user_id is None
            and services.address_has_account(intent),
            "outcome": outcome,
            "profile_answers": _profile_answers(intent),
            "resend_status": resend_status,
            "error_message": _INTENT_ERRORS.get(outcome, ""),
        },
        status=status,
    )


@private
@require_http_methods(["GET", "HEAD"])
def done(request: HttpRequest, public_id: Any) -> HttpResponse:
    intent = _owned_done(request, public_id)
    if intent.completed_at is None:
        return redirect("onboarding:sent", public_id=intent.public_id)
    user = _signed_in(request)
    signed_in_owner = user is not None and user.pk == intent.user_id
    offer = None
    if (
        not signed_in_owner
        and intent.action == "course"
        and intent.result_url.endswith("#register")
    ):
        from accounts.services import registration_resource

        offer = registration_resource.offer(request)
    from .slack_join import join_url

    return render(
        request,
        "onboarding/done.html",
        {
            "intent": intent,
            "handler": _handler_or_404(intent.action),
            "signed_in_owner": signed_in_owner,
            "registration_resource_offer": offer,
            "login_url": _login_url(intent.result_url or "/"),
            # The Slack form lives on /slack (intake 2955fb98).
            "slack_url": join_url(),
        },
    )


def slack_entry(request: HttpRequest) -> HttpResponse:
    """``/community/slack/``: anyone without a request goes to the Join Slack form.

    A visitor (anonymous) and a member with no Slack request yet go to the
    private join state of the public landing (``/slack?join=1#join``),
    carrying a member invitation (``?invite=``) or partner code
    (``?partner=``, or ``?code=``).  Everything else -- a current Slack member,
    a member with a request, and every POST -- is the Slack request page itself.
    """

    from slack_access.views import application

    if request.method in {"GET", "HEAD"}:
        user = _signed_in(request)
        state = services.member_state(user) if user is not None else None
        starts_onboarding = (
            user is None
            or state is None
            or not (
                # A current Slack member sees workspace access (intake 2955fb98).
                state.has_slack_application
                # A completed Slack onboarding that could not open a request
                # (a revoked account) shows the request page's own explanation.
                or state.has_completed_slack_intent
                or _in_slack(user)
            )
        )
        if starts_onboarding:
            # The form lives on the public landing's private join state
            # (intake 2955fb98, ac_revision 3), carrying the link's own
            # invitation or partner code as it came.
            from .slack_join import carried_query, join_url

            return _private_redirect(join_url(carried_query(request.GET)))
    return application(request)
