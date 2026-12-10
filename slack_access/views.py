"""Private applicant pages: the request, vouching, and the single-use DTC invite."""

from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from . import services
from .forms import (
    VOUCH_WARNING,
    ApplicationForm,
    LinkedInEvidenceForm,
    VouchForm,
    linkedin_post_lines,
)
from .models import Application, LinkedInEvidence, Membership
from .rate_limits import business_rate


def private(view):
    @wraps(view)
    @never_cache
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        # Keep form POSTs same-origin for browser CSRF checks while withholding
        # opaque request/redemption paths from cross-origin destinations.
        response["Referrer-Policy"] = "same-origin"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return wrapped


def _invite_sponsor(token):
    try:
        pk = signing.loads(token, salt="slack-member-invite", max_age=7 * 86400)
        return Membership.objects.get(pk=pk, banned_at__isnull=True)
    except (signing.BadSignature, Membership.DoesNotExist, ValueError, TypeError):
        raise PermissionDenied("This member invitation is unavailable.") from None


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def application(request):
    # The button posts branch first: neither needs the questionnaire form, and
    # each service call reads the Application under its own lock, so the
    # request reads it once on success (intake 7e1c92f6).
    action = request.POST.get("action") if request.method == "POST" else None
    if action == "redeem":
        # The same single-use invite the approval email carries; the signed-in
        # session is the account binding, so no token is needed.
        try:
            return HttpResponseRedirect(services.redeem_current(request.user))
        except PermissionDenied as exc:
            error, status = str(exc), 403
        except ValueError as exc:
            error, status = str(exc), 503
        return _application_page(
            request, _own_application(request.user), error=error, status=status
        )
    if action == "reissue":
        services.reissue(request.user)
        return redirect("slack-access:application")
    if action == "linkedin_code":
        services.linkedin_code(request.user)
        return redirect("slack-access:application")
    if action == "linkedin":
        linkedin_form = LinkedInEvidenceForm(request.POST)
        if linkedin_form.is_valid():
            services.submit_linkedin(request.user, **linkedin_form.cleaned_data)
            return redirect("slack-access:application")
        # Like the questionnaire, an invalid form re-renders with its errors.
        return _application_page(
            request, _own_application(request.user), linkedin_form=linkedin_form
        )
    if request.method == "POST":
        # A valid questionnaire goes straight to the service, which reads the
        # Application under the graph lock and leaves an existing one as it
        # is, so the request does not read it first (intake 7e1c92f6).
        form = ApplicationForm(request.POST)
        if form.is_valid():
            sponsor = _invite_sponsor(request.GET["invite"]) if request.GET.get("invite") else None
            try:
                services.apply(request.user, sponsor=sponsor, **form.cleaned_data)
            except PermissionDenied:
                # An applicant whose existing request was refused still sees
                # its status page, as before; anyone else gets the 403.
                current = _own_application(request.user)
                if current is None:
                    raise
                return _application_page(request, current)
            return redirect("slack-access:application")
        current = _own_application(request.user)
        return _application_page(request, current, form=form if current is None else None)
    return _application_page(request, _own_application(request.user))


def _own_application(user):
    return Application.objects.filter(user=user).first()


def _application_page(request, current, *, form=None, linkedin_form=None, error="", status=200):
    evidence = (
        LinkedInEvidence.objects.filter(application=current).first()
        if current is not None and current.state == Application.State.PENDING
        else None
    )
    if linkedin_form is None and evidence is not None:
        # A resubmission starts from what the applicant sent before.
        linkedin_form = LinkedInEvidenceForm(
            initial={"post_url": evidence.post_url, "profile_url": evidence.profile_url}
        )
    return render(
        request,
        "slack_access/application.html",
        {
            "application": current,
            "invite_status": current.invite_status() if current else "",
            # The site's published contact address (also on the legal pages).
            "contact_email": settings.SITE_CONTACT_EMAIL,
            # Only the no-application page shows the questionnaire.
            "form": form if form is not None or current else ApplicationForm(),
            "error": error,
            "evidence": evidence,
            "linkedin_form": linkedin_form,
            "linkedin_post_lines": linkedin_post_lines(evidence.code) if evidence else (),
            "vouch_url": request.build_absolute_uri(
                reverse("slack-access:vouch", args=[current.vouch_key])
            )
            if current
            else "",
        },
        status=status,
    )


@private
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def vouch(request, key):
    current = get_object_or_404(Application, vouch_key=key)
    form = VouchForm(request.POST or None)
    confirmed = False
    if request.method == "POST":
        if not request.user.is_authenticated:
            raise PermissionDenied("Sign in to vouch.")
        if form.is_valid():
            services.vouch(request.user, key)
            confirmed = True
    return render(
        request,
        "slack_access/vouch.html",
        {
            "form": form,
            "warning": VOUCH_WARNING,
            "confirmed": confirmed,
            "pending": current.state == Application.State.PENDING,
            "applicant_id": current.user_id,
            "requested_at": current.created_at,
        },
    )


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def member_invite(request):
    member = services.active_member(request.user)
    form = VouchForm(request.POST or None)
    invite_url = ""
    if request.method == "POST" and form.is_valid():
        token = signing.dumps(member.pk, salt="slack-member-invite")
        invite_url = (
            request.build_absolute_uri(reverse("slack-access:application")) + "?invite=" + token
        )
    return render(
        request,
        "slack_access/invite.html",
        {
            "form": form,
            "warning": VOUCH_WARNING,
            "invite_url": invite_url,
        },
    )


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def redeem(request, token):
    """The emailed link: GET/HEAD only show a confirm button, POST consumes."""

    error = ""
    status = 200
    if request.method == "POST":
        try:
            return HttpResponseRedirect(services.redeem(request.user, token))
        except PermissionDenied:
            error = "This invitation is unavailable, expired or already used."
            status = 403
        except ValueError:
            error = "Slack invitation is temporarily unavailable. Please try again later."
            status = 503
    return render(request, "slack_access/redeem.html", {"error": error}, status=status)
