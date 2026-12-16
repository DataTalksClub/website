"""Private applicant pages: the request, vouching, and the single-use DTC invite."""

from functools import wraps

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef
from django.http import HttpResponse, HttpResponseRedirect
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from core.db_router import caught_up_replica_reads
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
    linkedin_post_lines,
)
from .models import (
    Application,
    LinkedInEvidence,
    MemberJoinEvent,
    Membership,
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


#: Standby-safe pre-write reads, mirrored in ``DB_REPLICA_UNTIL_WRITE_URL_NAMES``
#: (``website/settings/base.py``). GETs on these routes already read from the
#: standby via the replica middleware, and POST pre-write reads (session, user,
#: pre-validation reads) ride the standby until the first primary write;
#: post-write renders ride it via ``caught_up_replica_reads`` in this module.
#: Every mutation re-reads its row under the graph lock on the primary, so a
#: lagging read costs work, never correctness.
STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES = frozenset(
    {
        "slack-access:vouch",
        "slack-access:redeem",
        "slack-access:application",
        "slack-access:invite",
        "slack-access:join-vouch",
        "slack-access:join-linkedin",
        "slack-access:join-code",
    }
)


@private
@login_required
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def application(request):
    # The buttons post branch first: none needs a form, and each service call
    # reads the Application under its own lock, so the request reads it once
    # on success (intake 7e1c92f6).
    action = request.POST.get("action") if request.method == "POST" else None
    if action in {"linkedin_code", "linkedin"}:
        outcome = _linkedin_action(request, action)
        if isinstance(outcome, HttpResponse):
            return outcome
        return _application_page(request, linkedin_form=outcome)
    if action == "redeem":
        # The same single-use invite the approval email carries; the signed-in
        # session is the account binding, so no token is needed.
        try:
            return HttpResponseRedirect(services.redeem_current(request.user))
        except PermissionDenied as exc:
            error, status = str(exc), 403
        except ValueError as exc:
            error, status = str(exc), 503
        return _application_page(request, error=error, status=status)
    if action == "reissue":
        services.reissue(request.user)
        return redirect("slack-access:application")
    if action == "manual_renewal":
        services.request_manual_renewal(request.user)
        return redirect("slack-access:application")
    if action == "request_invite_review":
        services.request_invite_review(request.user)
        return redirect("slack-access:application")
    # The page itself (a GET, or a stray POST). Every read, the request row
    # included, sits inside the caught-up block: a request that already wrote
    # re-reads from the standby once it has replayed the write, instead of
    # pinning these reads to the remote primary. A request that never wrote
    # reads the standby anyway, so the block is inert.
    with caught_up_replica_reads():
        return _application_view(request)


def _linkedin_action(request, action, *, back="slack-access:application"):
    """The LinkedIn route's two POSTs: a redirect, or the bound form to show again.

    ``back`` is the page the applicant stays on: the request page, or the
    LinkedIn method's own page (``slack_access.join_methods``).
    """

    if action == "linkedin_code":
        services.linkedin_code(request.user)
        return redirect(back)
    linkedin_form = LinkedInEvidenceForm(request.POST)
    if linkedin_form.is_valid():
        services.submit_linkedin(request.user, **linkedin_form.cleaned_data)
        return redirect(back)
    return linkedin_form


def _entry_member_state(request):
    """The member state ``/community/slack/``'s entry already read, or ``None``.

    The entry (``onboarding.views.slack_entry``) decides each GET with
    ``member_state(user)``, which stays on the user object for the request,
    so asking again costs no statement and answers whether a request or a
    completed Slack signup exists. A POST never had it read; an account
    without an address has no meaningful state.
    """

    if request.method not in {"GET", "HEAD"} or not (request.user.email or "").strip():
        return None
    from onboarding.services import member_state

    return member_state(request.user)


def _application_view(request):
    user = request.user
    state = _entry_member_state(request)
    # A member the entry already found without a request skips the row read.
    current = (
        None if state is not None and not state.has_slack_application else _own_application(user)
    )
    if current is None and current_member(user) is None:
        # A completed Slack signup that could not open a request (a revoked
        # account) keeps this page's own explanation instead of a loop.
        completed_signup = (
            state.has_completed_slack_intent
            if state is not None
            else PendingIntent.objects.filter(
                user=user, action="slack", completed_at__isnull=False
            ).exists()
        )
        if not completed_signup:
            # Without a request, the method chooser (/community/slack/join/)
            # sends the person to the method's own page, carrying the link's
            # own context.
            from onboarding.slack_join import redirect_to_join

            return redirect_to_join(request.GET)
    return _application_render(request, current)


def _own_application(user):
    """The caller's request, with its evidence row and membership/link flags.

    One statement: the LinkedIn evidence rides a ``LEFT OUTER JOIN`` (the
    render would otherwise re-read it by application id), the website-ban
    check rides an ``EXISTS`` subquery, ``_has_present_membership`` lets the
    render skip ``current_member()`` for non-members, and ``_has_shared_links``
    lets ``shared_links.listed()`` skip reading ``SharedLink`` when the
    request has none. Callers that only mutate (redeem, reissue) re-read under
    the graph lock anyway, so the wider row costs them nothing extra.
    """

    return (
        Application.objects.filter(user=user)
        .select_related("linkedin_evidence")
        .annotate(
            _banned_member=Exists(
                Membership.objects.filter(user=OuterRef("user_id"), banned_at__isnull=False)
            ),
            _has_present_membership=Exists(
                Membership.objects.filter(
                    user=OuterRef("user_id"),
                    present=True,
                    banned_at__isnull=True,
                    suspension="",
                )
            ),
            _has_shared_links=Exists(shared_links.shared_rows_for_outer_ref()),
        )
        .first()
    )


def _profile_step_form(request, data=None):
    """The appeal's profile step, prefilled from the profile like the request's."""

    return SlackProfileForm(
        data,
        initial=request_details.profile_initial(request.user),
    )


def _request_status_context(
    request, current, *, linkedin_form=None, error="", route_action=""
) -> dict:
    """What the request's status needs, shared by the request page and the method pages.

    ``methods`` is whether the request still waits for a vouch or a post: then
    the method chooser (``slack_access/join_methods.py``) follows the status.
    """

    evidence = None
    if current is not None and current.state == Application.State.PENDING:
        try:
            # Joined by ``_own_application``: no statement here in the common
            # case (a legacy request without evidence raises without one too).
            evidence = current.linkedin_evidence
        except LinkedInEvidence.DoesNotExist:
            evidence = None
    if linkedin_form is None and evidence is not None:
        # A resubmission starts from what the applicant sent before.
        linkedin_form = LinkedInEvidenceForm(
            initial={"post_url": evidence.post_url, "profile_url": evidence.profile_url}
        )
    if current is None:
        suspended = Membership.objects.filter(user=request.user, banned_at__isnull=False).exists()
    else:
        # Annotated by ``_own_application``: no statement here.
        suspended = current.state == Application.State.BANNED or current._banned_member
    from onboarding.slack_join import carried_query

    from .join_methods import methods

    pending = current is not None and current.state == Application.State.PENDING
    methods_shown = bool(
        pending
        and current.sponsor_id is None
        and not current.awaiting_manual_renewal
        and (evidence is None or evidence.status != "verified")
    )
    return {
        "application": current,
        "invite_status": current.invite_status() if current else "",
        # A suspended person (join-flow or abuse) cannot invite anyone.
        "suspended": suspended,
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
        "route_action": route_action,
        "join_code_url": reverse("slack-access:join-code"),
        "show_methods": methods_shown,
        "methods": methods(request, carried_query(request.GET)) if methods_shown else [],
    }


#: ``_application_page`` reads the caller's request inside its caught-up block.
_LOAD = object()


def _application_page(request, current=_LOAD, *, linkedin_form=None, error="", status=200):
    # After a refused POST (a rolled-back write) the rest of the request reads
    # the primary; the page, its request row included, re-reads from the
    # standby once it has replayed the write. A plain GET never wrote, so this
    # is inert.
    with caught_up_replica_reads():
        if current is _LOAD:
            current = _own_application(request.user)
        return _application_render(
            request,
            current,
            linkedin_form=linkedin_form,
            error=error,
            status=status,
        )


def _application_render(request, current, *, linkedin_form=None, error="", status=200):
    # A current Slack member with no request (or one still pending) sees
    # workspace access instead of a questionnaire or the approval routes. A
    # declined, revoked, approved or joined request keeps its own page. Read
    # only: the request, the roster and the graph stay as they are.
    if (
        (current is None or current.state == Application.State.PENDING)
        and (current is None or getattr(current, "_has_present_membership", True))
        and current_member(request.user) is not None
    ):
        return render(
            request,
            "slack_access/already_member.html",
            {"workspace_url": WORKSPACE_URL},
            status=status,
        )
    return render(
        request,
        "slack_access/application.html",
        _request_status_context(request, current, linkedin_form=linkedin_form, error=error),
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
    form = linkedin_form = None
    if action == "appeal_start":
        form = _profile_step_form(request, request.POST)
        if form.is_valid():
            request_details.submit_appeal(request.user, form.cleaned_data)
            return redirect("slack-access:appeal")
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
    from .join_methods import appeal_vouch_context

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
            "route_subject": "appeal",
            **appeal_vouch_context(request, application),
        },
    )


def _vouch_block_reason(user):
    try:
        services.active_member(user)
    except services.UnverifiedAccountEmail:
        return "email"
    except services.ActiveSlackMembershipRequired:
        return "membership"
    except PermissionDenied:
        return "account"
    return ""


@private
@business_rate
@require_http_methods(["GET", "HEAD", "POST"])
def vouch(request, key):
    # A valid POST vouches through the service's own locked read: the view's
    # pre-read only decided the form labels, so the success path skips it and
    # an anonymous POST is refused before any database read.
    if request.method == "POST":
        if not request.user.is_authenticated:
            raise PermissionDenied("Sign in to vouch.")
        form = VouchForm(request.POST)
        _tune_acknowledgement(form)
        if form.is_valid():
            try:
                current = services.vouch(request.user, key)
            except services.VouchUnavailable:
                return _invalid_vouch_response(request)
            return _vouch_response(
                request,
                current,
                form,
                confirmed=True,
                is_appeal=current.state == Application.State.BANNED and services.appealing(current),
            )
    try:
        current = Application.objects.get(vouch_key=key)
    except Application.DoesNotExist:
        return _invalid_vouch_response(request)
    is_appeal = current.state == Application.State.BANNED and services.appealing(current)
    form_class = KnownMemberVouchForm if is_appeal else VouchForm
    form = form_class(request.POST if request.method == "POST" else None)
    _tune_acknowledgement(form)
    return _vouch_response(request, current, form, confirmed=False, is_appeal=is_appeal)


def _tune_acknowledgement(form):
    acknowledgement = form.fields["acknowledge"]
    acknowledgement.help_text = ""
    acknowledgement.error_messages["required"] = "Check the box before you vouch."


def _invalid_vouch_response(request):
    return render(
        request,
        "slack_access/vouch.html",
        {"invalid_link": True, "show_email_confirm_banner": False},
    )


def _vouch_profile(request, current, *, own_view: bool) -> dict:
    """What the vouch page shows of the applicant: only what they approved.

    The community profile is never read onto a member's page by itself. With
    the request's consent the page shows the approved values (name, bio and
    links); without it, an older request's explicitly shared LinkedIn profile
    at most. The applicant's own view adds where to complete or share again.
    """

    shared = current.vouch_profile_consented_at is not None
    approved = shared_links.approved_values(current) if shared else {}
    own: dict = {}
    if own_view:
        from .join_methods import own_vouch_actions

        own = own_vouch_actions(request, current)
    return {
        "profile_shared": shared,
        "applicant_name": approved.get("display_name", ""),
        "applicant_bio": approved.get("about_me", ""),
        "applicant_links": shared_links.listed(current),
        **own,
    }


def _vouch_response(request, current, form, *, confirmed, is_appeal):
    # After a POST the rate-counter write pins the rest of the request to the
    # primary; the render only re-reads once the standby has replayed it.
    with caught_up_replica_reads():
        waiting = (
            not confirmed
            and not current.sponsor_id
            and (
                is_appeal
                or (current.state == Application.State.PENDING and current.joined_at is None)
            )
        )
        if not (waiting or confirmed):
            return _invalid_vouch_response(request)
        own_view = request.user.is_authenticated and request.user.pk == current.user_id
        signed_in_voucher = waiting and request.user.is_authenticated and not own_view
        block_reason = _vouch_block_reason(request.user) if signed_in_voucher else ""
        can_vouch = signed_in_voucher and not block_reason
        can_view_profile = waiting and (own_view or can_vouch)
        verify_vouch_email_url = (
            reverse(
                "account_email_verification_sent",
                query={"verify": "account", "next": request.path},
            )
            if block_reason == "email"
            else ""
        )
        profile = _vouch_profile(request, current, own_view=own_view) if can_view_profile else {}
        return render(
            request,
            "slack_access/vouch.html",
            {
                "form": form,
                "warning": KNOWN_MEMBER_VOUCH_WARNING if is_appeal else VOUCH_WARNING,
                "confirmed": confirmed,
                "is_appeal": is_appeal,
                "can_vouch": can_vouch,
                "block_reason": block_reason,
                "show_email_confirm_banner": False,
                "verify_vouch_email_url": verify_vouch_email_url,
                "automatic_approval": current.state == Application.State.APPROVED
                and current.approval_source == Application.VOUCH_APPROVAL,
                "applicant_id": current.user_id,
                "requested_at": current.created_at,
                "own_view": own_view,
                "can_view_profile": can_view_profile,
                **profile,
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
        # The invitation opens the vouch method's page, which keeps the signed
        # token through sign-in (#670).
        from onboarding.slack_join import join_vouch_url

        invite_url = request.build_absolute_uri(join_vouch_url({"invite": token}))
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
    # A refused POST already wrote the rate-counter row, which pins the rest of
    # the request to the primary; the confirm page re-reads from the standby
    # once it has replayed it. A plain GET never wrote, so this is inert.
    with caught_up_replica_reads():
        return render(request, "slack_access/redeem.html", {"error": error}, status=status)


def slash_redirect(request, name):
    """A join page's slashless twin: the same page with its trailing slash."""

    target = reverse(name)
    if request.META.get("QUERY_STRING"):
        target = f"{target}?{request.META['QUERY_STRING']}"
    return HttpResponseRedirect(target, status=301)
