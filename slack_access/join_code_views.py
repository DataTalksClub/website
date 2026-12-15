"""The join-code page: ``/community/slack/join/code/`` (``slack-access:join-code``).

The third way into Slack, for someone who received a code during a stream or
a course session. One primary action: "Join DataTalks.Club Slack" with the code.

* signed out: "Create a free account" (primary) and "Sign in", both returning
  here (with a code the link carried); there is no anonymous form, the
  invitation is bound to the account;
* signed in: the code field. A CSRF-protected, rate-limited POST approves the
  request and issues the invitation, then goes to the request page, which owns
  "your invitation is ready". GET only shows the form; a ``?code=`` on the link
  prefills it and nothing else.

A refusal (unknown, not started, expired, revoked or full code; an unverified
address, a revoked or declined request) re-renders the page with a friendly
error summary. The code itself is never echoed back or logged.
"""

from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from . import join_codes, services
from .existing_member import WORKSPACE_URL, current_member
from .join_code_approval import join_with_code
from .join_code_forms import JoinCodeForm
from .join_codes import JoinCodeUnavailable
from .models import RulesAcknowledgement
from .rate_limits import business_rate
from .views import private


def _rules_due(user):
    """Whether this submitter still owes the three community-rules boxes."""
    return not RulesAcknowledgement.objects.filter(user=user).exists()


@private
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def join_code(request):
    """The join-code page; only a signed-in POST changes anything."""
    if request.method == "POST":
        if not request.user.is_authenticated:
            raise PermissionDenied("Sign in to join Slack with a code.")
        return _submitted(request)
    return _page(request)


def _submitted(request):
    rules_due = _rules_due(request.user)
    form = JoinCodeForm(request.POST, ask_rules=rules_due)
    if not form.is_valid():
        return _page(request, form=form, rules_due=rules_due)
    try:
        join_with_code(request.user, code=form.cleaned_data["code"], accept_rules=rules_due)
    except JoinCodeUnavailable as error:
        return _page(
            request,
            form=form,
            error=join_codes.message(error.reason),
            rules_due=rules_due,
            status=403,
        )
    except services.UnverifiedAccountEmail:
        return _page(request, form=form, **_verify_needed(request), rules_due=rules_due, status=403)
    except services.AlreadyInSlack:
        return _already_member(request)
    except PermissionDenied as error:
        return _page(request, form=form, error=str(error), rules_due=rules_due, status=403)
    return redirect("slack-access:application")


def _verify_needed(request):
    """The wording and link for an address that must be confirmed first."""
    verify_url = reverse(
        "account_email_verification_sent", query={"verify": "account", "next": request.path}
    )
    return {
        "error": "Confirm your email address first; then enter the code again.",
        "verify_url": verify_url,
    }


def _back_url(request):
    """This page, keeping a code the link carried, for the sign-in round trip."""
    code = join_codes.normalize_join_code(request.GET.get("code"))
    if not code:
        return request.path
    return f"{request.path}?{urlencode({'code': code})}"


def _already_member(request):
    return render(request, "slack_access/already_member.html", {"workspace_url": WORKSPACE_URL})


def _page(request, *, form=None, error="", verify_url="", rules_due=False, status=200):
    user = request.user
    if user.is_authenticated and current_member(user) is not None:
        return _already_member(request)
    if form is None:
        carried = join_codes.normalize_join_code(request.GET.get("code"))
        rules_due = rules_due or (_rules_due(user) if user.is_authenticated else False)
        form = JoinCodeForm(initial={"code": carried}, ask_rules=rules_due)
    context = {"form": form, "error": error, "verify_url": verify_url}
    if not user.is_authenticated:
        back = _back_url(request)
        context["signup_url"] = f"{reverse('account_signup')}?{urlencode({'next': back})}"
        context["login_url"] = f"{reverse('account_login')}?{urlencode({'next': back})}"
    return render(request, "slack_access/join_code.html", context, status=status)
