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

from onboarding.models import PendingIntent

from . import appeals, request_details, services, shared_links
from .existing_member import WORKSPACE_URL, current_member
from .forms import (
    KNOWN_MEMBER_VOUCH_WARNING,
    VOUCH_WARNING,
    KnownMemberVouchForm,
    LinkedInEvidenceForm,
    SlackProfileForm,
    VouchForm,
    VouchLinksForm,
    linkedin_post_lines,
)
from .models import (
    Application,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
    SharedLink,
    Suspension,
)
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
    if action == "shared_links":
        # The fold under the vouch link (intake 7e1fa8d3): the same request,
        # the same vouch link, only its links change.
        links_form = VouchLinksForm(
            request.POST,
            profile_link=_offered_linkedin(request),
            kept_linkedin=shared_links.kept_linkedin(_own_application(request.user)),
        )
        if links_form.is_valid():
            shared_links.save(request.user, links_form)
            return _links_saved("slack-access:application")
        return _application_page(request, _own_application(request.user), links_form=links_form)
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
    if action == "manual_renewal":
        services.request_manual_renewal(request.user)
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
    current = _own_application(request.user)
    if (
        current is None
        and current_member(request.user) is None
        # A completed Slack signup that could not open a request (a revoked
        # account) keeps this page's own explanation instead of a loop.
        and not PendingIntent.objects.filter(
            user=request.user, action="slack", completed_at__isnull=False
        ).exists()
    ):
        # The Slack form lives only on /slack (intake 2955fb98, ac_revision 4):
        # without a request, this page (and a stray questionnaire POST) sends
        # the person to the Join Slack section with the link's own context.
        from onboarding.slack_join import redirect_to_join

        return redirect_to_join(request.GET)
    return _application_page(request, current)


def _own_application(user):
    return Application.objects.filter(user=user).first()


def _profile_step_form(request, data=None):
    """The appeal's profile step, prefilled from the profile like the request's."""

    return SlackProfileForm(
        data,
        initial=request_details.profile_initial(request.user),
    )


def _offered_linkedin(request):
    """The profile's LinkedIn URL as the sharing box can name it, or ``""``.

    ``""`` when the profile holds none, or one stored before profile links were
    validated: the section then asks for the link instead of offering it.
    """
    stored = request_details.profile_initial(request.user).get("linkedin_url") or ""
    try:
        return shared_links.clean_profile_url(stored)
    except ValueError:
        return ""


def _links_form(request, current, *, data=None):
    """The fold's form: the posted one, or one that opens on the request's saved links."""
    offered = _offered_linkedin(request)
    return VouchLinksForm(
        data,
        initial=None if data is not None else shared_links.initial(current, offered),
        profile_link=offered,
        kept_linkedin=shared_links.kept_linkedin(current),
    )


def _links_context(request, current, links_form=None):
    """What the request and appeal pages draw the links fold with (intake 7e1fa8d3).

    Only a request still waiting for a vouch has the fold, and only its
    applicant reaches these pages.
    """
    if links_form is None and not shared_links.awaiting(current):
        return {"links_form": None, "links_count": 0, "links_saved": False}
    return {
        "links_form": links_form if links_form is not None else _links_form(request, current),
        "links_count": shared_links.count(current),
        "links_saved": request.GET.get("links") == "saved",
    }


def _links_saved(page):
    """Back from a save: the page again, with the fold open to confirm what it holds."""
    return redirect(f"{reverse(page)}?links=saved#vouch-links")


def _application_page(
    request, current, *, linkedin_form=None, error="", status=200, links_form=None
):
    # A current Slack member with no request (or one still pending) sees
    # workspace access instead of a questionnaire or the approval routes. A
    # declined, revoked, approved or joined request keeps its own page. Read
    # only: the request, the roster and the graph stay as they are.
    if (current is None or current.state == Application.State.PENDING) and current_member(
        request.user
    ) is not None:
        return render(
            request,
            "slack_access/already_member.html",
            {"workspace_url": WORKSPACE_URL},
            status=status,
        )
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
            # A suspended person (join-flow or abuse) cannot invite anyone.
            "suspended": (current is not None and current.state == Application.State.BANNED)
            or Membership.objects.filter(user=request.user, banned_at__isnull=False).exists(),
            # A join-flow suspension links to its appeal; an abuse ban does not.
            "join_flow_suspended": current is not None
            and current.state == Application.State.BANNED
            and current.suspension == Suspension.JOIN_FLOW,
            # The site's published contact address (also on the legal pages).
            "contact_email": settings.SITE_CONTACT_EMAIL,
            "error": error,
            "evidence": evidence,
            "linkedin_form": linkedin_form,
            "linkedin_post_lines": linkedin_post_lines(evidence.code) if evidence else (),
            "vouch_url": request.build_absolute_uri(
                reverse("slack-access:vouch", args=[current.vouch_key])
            )
            if current
            else "",
            **_links_context(request, current, links_form),
        },
        status=status,
    )


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def appeal(request):
    """The signed-in person's appeal of a join-flow suspension (#670 W4b).

    The same two evidence routes as a new request: a member vouch through the
    request's vouch link, or LinkedIn ownership evidence. An account without a
    Slack request completes the profile step first, the same one as the request
    (intake 2955fb98). Abuse bans are not appealable.
    """

    action = request.POST.get("action") if request.method == "POST" else None
    form = linkedin_form = links_form = None
    if action == "appeal_start":
        form = _profile_step_form(request, request.POST)
        if form.is_valid():
            request_details.submit_appeal(request.user, form.cleaned_data)
            return redirect("slack-access:appeal")
    elif action == "shared_links":
        # The fold under the appeal's vouch link (intake 7e1fa8d3).
        application = appeals.status(request.user).application
        if not shared_links.awaiting(application):
            raise PermissionDenied("Unsupported appeal action.")
        links_form = VouchLinksForm(
            request.POST,
            profile_link=_offered_linkedin(request),
            kept_linkedin=shared_links.kept_linkedin(application),
        )
        if links_form.is_valid():
            shared_links.save(request.user, links_form)
            return _links_saved("slack-access:appeal")
    elif action == "linkedin_code":
        services.linkedin_code(request.user)
        return redirect("slack-access:appeal")
    elif action == "linkedin":
        linkedin_form = LinkedInEvidenceForm(request.POST)
        if linkedin_form.is_valid():
            services.submit_linkedin(request.user, **linkedin_form.cleaned_data)
            return redirect("slack-access:appeal")
    elif request.method == "POST":
        raise PermissionDenied("Unsupported appeal action.")
    current = appeals.status(request.user)
    application = current.application
    evidence = (
        LinkedInEvidence.objects.filter(application=application).first()
        if current.state == "open" and application is not None
        else None
    )
    if linkedin_form is None and evidence is not None:
        linkedin_form = LinkedInEvidenceForm(
            initial={"post_url": evidence.post_url, "profile_url": evidence.profile_url}
        )
    reinstated = (
        current.appeal is not None
        and current.appeal.join.suspension == MemberJoinEvent.Suspension.REINSTATED
    )
    return render(
        request,
        "slack_access/appeal.html",
        {
            "status": current.state,
            "appeal": current.appeal,
            "application": application,
            "reinstated": reinstated,
            "contact_email": settings.SITE_CONTACT_EMAIL,
            "form": form
            if form is not None
            else (
                _profile_step_form(request)
                if current.state == "open" and application is None
                else None
            ),
            "evidence": evidence,
            "linkedin_form": linkedin_form,
            "linkedin_post_lines": linkedin_post_lines(evidence.code) if evidence else (),
            "vouch_url": request.build_absolute_uri(
                reverse("slack-access:vouch", args=[application.vouch_key])
            )
            if application is not None
            else "",
            "route_subject": "appeal",
            **_links_context(request, application, links_form),
        },
    )


def _verified_member(user):
    """Whether ``user`` may vouch: a current Slack member with a verified account."""
    try:
        services.active_member(user)
    except PermissionDenied:
        return False
    return True


@private
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def vouch(request, key):
    current = get_object_or_404(Application, vouch_key=key)
    is_appeal = current.state == Application.State.BANNED and services.appealing(current)
    form_class = KnownMemberVouchForm if is_appeal else VouchForm
    form = form_class(request.POST or None)
    confirmed = False
    if request.method == "POST":
        if not request.user.is_authenticated:
            raise PermissionDenied("Sign in to vouch.")
        if form.is_valid():
            current = services.vouch(request.user, key)
            confirmed = True
    pending = current.state == Application.State.PENDING and not current.sponsor_id
    # Whose page this is (intake 7e1fa8d3). The applicant's links are read
    # only for the applicant and for a signed-in, verified Slack member, and
    # only while the request still waits for a vouch: a signed-out visitor or
    # an account that is not a member gets the page without them, as before.
    own_view = request.user.is_authenticated and request.user.pk == current.user_id
    applicant_links = None
    if (
        not confirmed
        and shared_links.awaiting(current)
        and request.user.is_authenticated
        and (own_view or _verified_member(request.user))
    ):
        applicant_links = shared_links.listed(current)
    return render(
        request,
        "slack_access/vouch.html",
        {
            "form": form,
            "warning": KNOWN_MEMBER_VOUCH_WARNING if is_appeal else VOUCH_WARNING,
            "confirmed": confirmed,
            "is_appeal": is_appeal,
            "pending": pending,
            "automatic_approval": current.state == Application.State.APPROVED
            and current.approval_source == Application.VOUCH_APPROVAL,
            "applicant_id": current.user_id,
            "requested_at": current.created_at,
            "own_view": own_view,
            "applicant_links": applicant_links,
            "links_need_slack": any(
                link["kind"] == SharedLink.Kind.SLACK for link in applicant_links or ()
            ),
            "links_edit_url": reverse(
                "slack-access:appeal" if is_appeal else "slack-access:application"
            ),
        },
    )


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def member_invite(request):
    member = services.active_member(request.user)
    form = KnownMemberVouchForm(request.POST or None)
    invite_url = ""
    if request.method == "POST" and form.is_valid():
        token = signing.dumps(member.pk, salt="slack-member-invite")
        # The invitation opens the Join Slack section of /slack, which keeps
        # the signed token through sign-in (intake 2955fb98).
        from onboarding.slack_join import join_url

        invite_url = request.build_absolute_uri(join_url({"invite": token}))
    return render(
        request,
        "slack_access/invite.html",
        {
            "form": form,
            "warning": KNOWN_MEMBER_VOUCH_WARNING,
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
