"""The onboarding pages: questionnaire, check your email, confirm, result.

Every page is private (no-store, noindex, same-origin referrer): the confirm
path carries an opaque token and the others show a person's own request.
The confirm link's GET only shows the page; the one button's POST completes,
so a mail scanner that follows the link confirms nobody.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import wraps
from typing import Any
from urllib.parse import urlencode

from django.contrib.auth import login
from django.core.exceptions import ValidationError
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.services import newsletter_consent

from . import entry, services
from .forms import EntranceForm
from .models import PendingIntent
from .partner_codes import remembered_code_value, usable_code
from .partners import PARTNER_CODE_KEY, clean_partner_code
from .registry import ActionHandler, PageCopy, get_handler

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


def _remember(request: HttpRequest, intent: PendingIntent) -> None:
    known = [value for value in request.session.get(SESSION_INTENTS, []) if isinstance(value, str)]
    public_id = str(intent.public_id)
    if public_id in known:
        known.remove(public_id)
    known.append(public_id)
    request.session[SESSION_INTENTS] = known[-MAX_REMEMBERED:]


def _owned(request: HttpRequest, public_id: Any) -> PendingIntent:
    """An intent this browser started or confirmed; anything else is a 404."""

    if str(public_id) not in request.session.get(SESSION_INTENTS, []):
        raise Http404("Unknown request.")
    intent = PendingIntent.objects.filter(public_id=public_id).select_related("user").first()
    if intent is None:
        raise Http404("Unknown request.")
    return intent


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
    editing = request.method != "POST" and request.GET.get("edit") == "1"
    editing = editing or request.POST.get("edit") == "1"
    # One read for the saved answers, the verified account address and the
    # confirmed address (intake 3ce11420); a submit asks all three.
    state = services.member_state(user)
    reuse = user is not None and not editing and state.can_reuse
    answers = state.answers
    already_subscribed = (
        handler.newsletter_is_action
        and user is not None
        and newsletter_consent.newsletter_state(user) == newsletter_consent.STATE_ACTIVE
    )
    ask_newsletter = carried_newsletter is None and (
        handler.newsletter_is_action
        or (user is None or newsletter_consent.registration_asks_newsletter(user))
    )
    initial: dict[str, Any] = {}
    if user is None:
        initial["email"] = str((carry or {}).get("email") or "")
    elif answers is not None:
        initial.update(
            who=answers.who, what=answers.what, work=answers.work, not_working=answers.not_working
        )
    # A domain form's own answer (a course's Company) fills what the saved
    # answers leave empty; the visitor can still edit it.
    if not initial.get("not_working"):
        for name, value in handler.entrance_initial((carry or {}).get("answers") or {}).items():
            if not initial.get(name):
                initial[name] = value
    form = EntranceForm(
        request.POST if request.method == "POST" else None,
        initial=initial,
        ask_email=user is None,
        ask_newsletter=ask_newsletter and not already_subscribed,
        newsletter_required=handler.newsletter_is_action,
        reuse=reuse,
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
        try:
            entrance = None if reuse else services.entrance_payload(cleaned)
            action_answers = dict((carry or {}).get("answers") or {})
            result = services.start_intent(
                action=handler.kind,
                email=cleaned.get("email", ""),
                user=user,
                entrance=entrance,
                answers=action_answers,
                context={**carried_context, **start_context},
                newsletter=newsletter,
            )
        except services.IntentError as error:
            form.add_error(None, _INTENT_ERRORS.get(error.code, _INTENT_ERRORS["ambiguous"]))
        except ValidationError as error:
            form.add_error(None, error)
        else:
            intent = result.intent
            entry.forget(request, handler.kind)
            _remember(request, intent)
            if intent.completed_at is not None:
                request.META[OUTCOME_ENVIRON_KEY] = "at_once"
                return _finish(request, intent)
            if result.confirmation_queued:
                request.META[OUTCOME_ENVIRON_KEY] = "link_queued"
            return redirect("onboarding:sent", public_id=intent.public_id)
    return render(
        request,
        "onboarding/start.html",
        {
            "handler": handler,
            "copy": _page_copy(handler, carried_context),
            "form": form,
            "reuse": reuse,
            "answers": answers if reuse else None,
            "already_subscribed": already_subscribed,
            "start_context": start_context,
            "partner_code": usable_code(start_context.get(PARTNER_CODE_KEY)),
            "login_url": _login_url(request.get_full_path()),
            "needs_verification": user is not None and not services.member_email_verified(user),
        },
    )


def _page_copy(handler: ActionHandler, context: dict[str, Any]) -> PageCopy:
    """The handler's heading for this context; an unusable context reads generically."""

    try:
        return handler.page_copy(context)
    except (LookupError, ValueError, TypeError, ValidationError):
        return PageCopy(
            title="Sign up", lede="Tell us a little about yourself first.", submit="Continue"
        )


_INTENT_ERRORS = {
    "changed": "Your account email changed. Start again to confirm the new address.",
    "ambiguous": (
        "We could not match this address to one account. "
        "Email alexey@datatalks.club and we will sort it out."
    ),
    "expired": "This request has expired. Start again and we will send a new link.",
}


#: The Slack profile step's answers as the confirm page lists them.
_SLACK_PROFILE_LABELS = (
    ("about_me", "Short bio"),
    ("linkedin_url", "LinkedIn"),
    ("x_url", "X"),
    ("personal_website_url", "Website"),
)


def _slack_profile_answers(intent: PendingIntent | None) -> list[tuple[str, str]]:
    """The Slack request's profile answers awaiting confirmation, labelled."""

    if intent is None or intent.action != "slack":
        return []
    answers = intent.answers or {}
    if not answers.get("about_me"):
        return []
    return [(label, str(answers[key])) for key, label in _SLACK_PROFILE_LABELS if answers.get(key)]


def _login_url(next_path: str) -> str:
    return f"{reverse('login')}?{urlencode({'next': next_path})}"


@private
@require_http_methods(["GET", "HEAD", "POST"])
def sent(request: HttpRequest, public_id: Any) -> HttpResponse:
    intent = _owned(request, public_id)
    if intent.completed_at is not None:
        return redirect("onboarding:done", public_id=intent.public_id)
    try:
        status = services.resend(intent) if request.method == "POST" else ""
        if status:
            intent.refresh_from_db()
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
    intent = services.intent_for_token(token)
    if intent is None:
        return _confirm_page(request, None, "invalid", status=404)
    if intent.completed_at is not None:
        _remember(request, intent)
        request.META[OUTCOME_ENVIRON_KEY] = "replayed"
        return redirect("onboarding:done", public_id=intent.public_id)
    if request.method == "POST" and request.POST.get("action") == "decline":
        try:
            declined = services.decline(intent)
        except services.IntentError:
            declined = False
        if not declined:
            return _confirm_page(request, None, "invalid", status=404)
        return _confirm_page(request, None, "declined")
    if request.method == "POST" and request.POST.get("action") == "resend":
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
        completion = services.complete_intent(intent, proven=True)
    except services.IntentError as error:
        if error.code == "invalid":
            return _confirm_page(request, None, "invalid", status=404)
        status = 410 if error.code == "expired" else 409
        return _confirm_page(request, intent, error.code, status=status)
    if completion.created_account and not request.user.is_authenticated:
        login(request, completion.user, backend=LOGIN_BACKEND)
    _remember(request, completion.intent)
    request.META[OUTCOME_ENVIRON_KEY] = "replayed" if completion.already_done else "confirmed"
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
            # The "we keep your saved answers" line only means something when
            # the address already has an account (this page is reachable only
            # through the emailed link, so it reveals nothing to a stranger).
            "existing_account": outcome == "ready"
            and intent is not None
            and services.address_has_account(intent),
            "outcome": outcome,
            "slack_profile_answers": _slack_profile_answers(intent),
            "resend_status": resend_status,
            "error_message": _INTENT_ERRORS.get(outcome, ""),
        },
        status=status,
    )


@private
@require_http_methods(["GET", "HEAD"])
def done(request: HttpRequest, public_id: Any) -> HttpResponse:
    intent = _owned(request, public_id)
    if intent.completed_at is None:
        return redirect("onboarding:sent", public_id=intent.public_id)
    user = _signed_in(request)
    signed_in_owner = user is not None and user.pk == intent.user_id
    from .slack_join import join_url

    return render(
        request,
        "onboarding/done.html",
        {
            "intent": intent,
            "handler": _handler_or_404(intent.action),
            "signed_in_owner": signed_in_owner,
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

    from slack_access.models import Application
    from slack_access.views import application

    if request.method in {"GET", "HEAD"}:
        user = _signed_in(request)
        starts_onboarding = user is None or not (
            # A current Slack member sees workspace access (intake 2955fb98).
            _in_slack(user)
            or Application.objects.filter(user=user).exists()
            # A completed Slack onboarding that could not open a request
            # (a revoked account) shows the request page's own explanation.
            or PendingIntent.objects.filter(
                user=user, action="slack", completed_at__isnull=False
            ).exists()
        )
        if starts_onboarding:
            # The form lives on the public landing's private join state
            # (intake 2955fb98, ac_revision 3), carrying the link's own
            # invitation or partner code as it came.
            from .slack_join import carried_query, join_url

            return _private_redirect(join_url(carried_query(request.GET)))
    return application(request)
