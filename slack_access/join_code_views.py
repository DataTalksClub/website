"""The join-code page: ``/community/slack/join/code/`` (``slack-access:join-code``).

The third way into Slack, for someone who received a code during a stream or
a course session. The page opens its code form to everyone: one primary
action per state.

* anonymous: the code form (the community rules asked alongside it, since the
  acknowledgement belongs to the account the code ends up on). A valid submit
  stores the code as its digest in this browser's session and returns to this
  page in its "account step": create a free account or sign in. Only a digest
  travels -- the code is entered once and never appears in a URL, a log or a
  redirect.
* signed in: the code field. A CSRF-protected, rate-limited POST approves the
  request and issues the invitation, then goes to the request page, which owns
  "your invitation is ready". GET only shows the form; a ``?code=`` on the
  inbound link prefills it and nothing else.

A refusal (unknown, expired, revoked or full code; an unverified address, a
revoked or declined request) re-renders the page with a friendly error
summary. The code itself is never echoed back or logged.

Resume: a session intent (and its account-keyed pending row, once the account
exists) completes on return --

* an existing verified account with the rules settled joins on return, with
  no re-entry and no second submit;
* the rules still owed show their three boxes alone, the code stays applied;
* an unverified address is sent to the verification page first; the
  ``email_confirmed`` receiver (``join_code_pending``) completes the join
  server-side, from any browser, so the invitation goes out even when the
  confirmation link is opened in another one;
* a bare GET without an intent is the plain form; nothing approves on it.
"""

from urllib.parse import urlencode

from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from accounts.identity_values import sha256_text

from . import join_code_pending, join_codes, services
from .existing_member import WORKSPACE_URL, current_member
from .forms import JoinRulesForm
from .join_code_approval import join_with_code_digest, join_with_code_row
from .join_code_forms import JoinCodeForm
from .join_codes import JoinCodeUnavailable
from .models import RulesAcknowledgement, SlackPendingCodeJoin
from .rate_limits import business_rate
from .views import private

#: Anonymous code submissions per IP per hour. Codes are public secrets shown
#: on a stream, but a page that now accepts anonymous submissions keeps a
#: ceiling on guessing, with the same friendly 429 as ``business_rate``.
ANONYMOUS_CODE_LIMIT = 30
ANONYMOUS_CODE_WINDOW_SECONDS = 3600

#: The marker the rules-only resume form carries, so a POST with a session
#: intent is never mistaken for a fresh code submission.
RESUME_FIELD = "resume"

VERIFY_NOTE = (
    "Confirm your email address; your code is kept and the invitation goes "
    "out as soon as it is confirmed."
)


def _rules_due(user):
    """Whether this submitter still owes the three community-rules boxes."""
    return not RulesAcknowledgement.objects.filter(user=user).exists()


def _anonymous_code_rate(request):
    """The anonymous POST's per-IP ceiling, or its 429 response."""
    ip = request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or request.META.get(
        "REMOTE_ADDR", ""
    )
    key = f"slack:join-code:anon:{sha256_text(ip or '?')}"
    if not cache.add(key, 1, ANONYMOUS_CODE_WINDOW_SECONDS):
        try:
            count = cache.incr(key)
        except ValueError:
            return None
        if count > ANONYMOUS_CODE_LIMIT:
            response = HttpResponse(
                "Too many Slack access requests. Please try again shortly.", status=429
            )
            response["Retry-After"] = str(ANONYMOUS_CODE_WINDOW_SECONDS)
            return response
    return None


@private
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def join_code(request):
    """The join-code page; a POST enters or resumes a code, a GET never approves."""
    if request.method != "POST":
        return _page(request)
    if not request.user.is_authenticated:
        return _anonymous_submitted(request)
    return _member_submitted(request)


def _anonymous_submitted(request):
    """A visitor's code entry: validate, keep the digest in the session, one more step."""
    limit = _anonymous_code_rate(request)
    if limit is not None:
        return limit
    form = JoinCodeForm(request.POST, ask_rules=True)
    if not form.is_valid():
        return _page(request, form=form)
    try:
        code_row = join_codes.usable_join_code(form.cleaned_data["code"])
    except JoinCodeUnavailable as error:
        return _page(request, form=form, error=join_codes.message(error.reason), status=403)
    # The form asked the rules (an anonymous visitor has no acknowledgement
    # yet), so a valid submit ticks them all; the acknowledgement itself is
    # recorded with the completing join.
    join_code_pending.remember(request, code_row=code_row, rules_accepted=True)
    # Post/redirect/get, and never a code in the redirect target.
    return redirect(request.path)


def _member_submitted(request):
    """A signed-in submit: a fresh code, or the rules-only resume of an earlier one."""
    intent = join_code_pending.carried(request)
    if intent is not None and request.POST.get(RESUME_FIELD) == "1":
        return _resume_submitted(request, intent)
    rules_due = _rules_due(request.user)
    form = JoinCodeForm(request.POST, ask_rules=rules_due)
    if not form.is_valid():
        return _page(request, form=form, rules_due=rules_due)
    try:
        code_row = join_codes.usable_join_code(form.cleaned_data["code"])
    except JoinCodeUnavailable as error:
        return _page(
            request,
            form=form,
            error=join_codes.message(error.reason),
            rules_due=rules_due,
            status=403,
        )
    try:
        join_with_code_row(request.user, code_row, accept_rules=rules_due)
    except JoinCodeUnavailable as error:
        return _page(
            request,
            form=form,
            error=join_codes.message(error.reason),
            rules_due=rules_due,
            status=403,
        )
    except services.UnverifiedAccountEmail:
        # The code is good; the address is what waits. Keep the intent here
        # and for the account across browsers; completion rides verification.
        join_code_pending.remember(request, code_row=code_row, rules_accepted=True)
        join_code_pending.persist_for_user(
            request.user, digest=code_row.digest, rules_accepted=True
        )
        return _page(request, form=form, **_verify_needed(request), rules_due=rules_due, status=403)
    except services.AlreadyInSlack:
        return _already_member(request)
    except PermissionDenied as error:
        return _page(request, form=form, error=str(error), rules_due=rules_due, status=403)
    join_code_pending.forget(request)
    SlackPendingCodeJoin.objects.filter(user=request.user).delete()
    return redirect("slack-access:application")


def _clear(request):
    """Drop the intent: the session carry and the account's pending row alike."""
    join_code_pending.forget(request)
    SlackPendingCodeJoin.objects.filter(user=request.user).delete()


def _verify_redirect(request):
    """The verification page, returning to this page bare (no code in any URL)."""
    return reverse(
        "account_email_verification_sent", query={"verify": "account", "next": request.path}
    )


def _verify_needed(request):
    """The wording and link for an address that must be confirmed first."""
    return {"error": VERIFY_NOTE, "verify_url": _verify_redirect(request)}


def _profile_step_redirect(request):
    """The shared profile step, returning to this page bare (no code in any URL).

    A pending join marked ``profile_required`` waits for the saved shared
    profile before its invitation; the account step and the confirm alike
    send the person to the profile editor the rest of the site uses, and the
    save itself completes the join when the address is already verified.
    """

    return redirect(f"{reverse('account_welcome')}?{urlencode({'next': request.path})}")


def _finish(request, *, digest, rules_accepted):
    """Complete the join; the page response per outcome, the intent state cleaned.

    Everything the code or the account owed was settled before this call, so
    every refusal here clears the intent -- the code cannot complete later
    without being entered (and validated) again.
    """
    user = request.user
    row = join_code_pending.pending_row(user)
    if row is not None and join_code_pending.profile_waited(row):
        # A new account still owes its shared profile: the confirm approves
        # nothing, and the profile step is what waits (the save completes the
        # join when the address is verified; otherwise verification does).
        return _profile_step_redirect(request)
    try:
        join_with_code_digest(user, digest=digest, accept_rules=rules_accepted)
    except JoinCodeUnavailable as error:
        _clear(request)
        return _page(request, error=join_codes.message(error.reason), status=403)
    except services.UnverifiedAccountEmail:
        # The code is good; only the address waits. Keep the intent here and
        # for the account across browsers; completion rides the verification.
        join_code_pending.persist_for_user(user, digest=digest, rules_accepted=rules_accepted)
        return redirect(_verify_redirect(request))
    except services.AlreadyInSlack:
        _clear(request)
        return _already_member(request)
    except PermissionDenied as error:
        _clear(request)
        return _page(request, error=str(error), status=403)
    _clear(request)
    return redirect("slack-access:application")


def _resume_submitted(request, intent):
    """The confirm submit that completes a code entered before the account step.

    The rules are settled by now -- ticked with the code, or accepted before
    (``record_acknowledgement`` keeps the first) -- so the completing join
    always passes ``accept_rules``: a settled-but-unrecorded acceptance is
    recorded in the same transaction, an accepted one is a no-op.
    """
    ask_rules = not _rules_satisfied(request.user, intent)
    form = JoinRulesForm(request.POST, ask_rules=ask_rules)
    if not form.is_valid():
        return _resume_render(request, form, ask_rules=ask_rules)
    return _finish(request, digest=intent["digest"], rules_accepted=True)


def _page(request, *, form=None, error="", verify_url="", rules_due=False, status=200):
    """The page in its states; a POST refusal (``form`` set) renders the plain page."""
    user = request.user
    if user.is_authenticated and current_member(user) is not None:
        _clear(request)
        return _already_member(request)
    # The sign-in itself completed the join: greet it with the invitation
    # instead of the form (the flag is consumed, so the greeting shows once).
    join_done = user.is_authenticated and join_code_pending.pop_done(request)
    if form is None and join_done:
        return render(request, "slack_access/join_code.html", {"join_done": True})
    if form is None:
        intent = join_code_pending.carried(request)
        if user.is_authenticated:
            if intent is not None:
                return _resume_page(request, intent)
        elif intent is not None:
            return _account_step_page(request)
        carried_code = join_codes.normalize_join_code(request.GET.get("code"))
        rules_due = rules_due or (_rules_due(user) if user.is_authenticated else True)
        form = JoinCodeForm(initial={"code": carried_code}, ask_rules=rules_due)
    context = {
        "form": form,
        "error": error,
        "verify_url": verify_url,
        "verify_note": VERIFY_NOTE,
        "submit_label": "Send my Slack invitation" if user.is_authenticated else "Continue",
    }
    return render(request, "slack_access/join_code.html", context, status=status)


def _resume_page(request, intent, *, form=None):
    """A signed-in return to a code entered before the account step: one click.

    The code is applied and never shown again; the person confirms with one
    submit (the community rules asked only when still owed). No GET completes
    a join: the confirm is a CSRF-protected, rate-limited POST, the way the
    redeem page consumes its link. An unverified address is sent to the
    verification page instead, and an account that still owes its shared
    profile is sent to the profile step (``account_welcome``); both complete
    the join afterwards, from any browser (``join_code_pending``).
    """
    user = request.user
    row = join_code_pending.pending_row(user)
    if row is not None and join_code_pending.profile_waited(row):
        return _profile_step_redirect(request)
    if form is None:
        form = JoinRulesForm(ask_rules=not _rules_satisfied(user, intent))
    return _resume_render(request, form, ask_rules=not _rules_satisfied(user, intent))


def _rules_satisfied(user, intent):
    """The rules were ticked with this code, or the account accepted them before."""
    return bool(intent["rules"]) or not _rules_due(user)


def _account_step_page(request):
    """The anonymous account step: the code is applied, an account is what waits."""
    back = urlencode({"next": request.path})
    return render(
        request,
        "slack_access/join_code.html",
        {
            "account_step": True,
            "signup_url": f"{reverse('account_signup')}?{back}",
            "login_url": f"{reverse('account_login')}?{back}",
        },
    )


def _resume_render(request, form, *, ask_rules):
    """The resume page: the code applied, one confirm (rules asked only when owed)."""
    return render(
        request,
        "slack_access/join_code.html",
        {
            "form": form,
            "resume_rules": True,
            "ask_rules": ask_rules,
            "code_applied": True,
            "error": "",
            "verify_url": "",
            "verify_note": VERIFY_NOTE,
            "submit_label": "Send my Slack invitation",
        },
    )


def _already_member(request):
    return render(request, "slack_access/already_member.html", {"workspace_url": WORKSPACE_URL})
