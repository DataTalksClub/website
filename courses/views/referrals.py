"""Campaign invitation pages: where an invite link lands, and the invites page.

``referral_invite_view`` is the shareable link: it remembers the opened invite
in the session and sends the visitor on to the course page, whose call to
action is the registration.

``referral_dashboard_view`` is one page for a member's own invite link and for
the campaign's leaderboard. Its single primary action follows the visitor: copy
the link for a member who may invite, register for everyone else.
"""

from urllib.parse import quote

from django import forms
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods

from course_management.observability import record_event
from courses import referrals
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.referral import REFERRAL_ALIAS_MAX_LENGTH, ReferralLink, ReferralProgram
from courses.views.registration import (
    _active_registration_campaign,
    _existing_user_registration,
)


class ReferralAliasForm(forms.Form):
    """A member's request to appear on the leaderboard under a name."""

    alias = forms.CharField(
        label="Name on the leaderboard",
        max_length=REFERRAL_ALIAS_MAX_LENGTH,
        widget=forms.TextInput(
            attrs={
                "class": "field-input",
                "autocomplete": "off",
                "spellcheck": "false",
                "placeholder": "A name or a handle",
            }
        ),
        help_text=(
            "A moderator checks names before they appear. "
            "Use a name or a handle, not an email address."
        ),
    )

    def clean_alias(self):
        try:
            return referrals.clean_alias(self.cleaned_data["alias"])
        except referrals.ReferralAliasError as error:
            raise forms.ValidationError(str(error)) from error


@never_cache
@require_GET
def referral_invite_view(request: HttpRequest, token: str) -> HttpResponse:
    """An opened invite link: remember it, then land on the course page."""

    link = referrals.resolve_invite(token)
    if link is None:
        # An unknown token and a program that is switched off part here, so
        # neither can be told apart from the other.
        record_event("referral.invite_opened", request=request, properties={"resolved": False})
        return redirect("course_list")
    referrals.remember_invite(request, link)
    record_event(
        "referral.invite_opened",
        request=request,
        user=getattr(request, "user", None),
        properties={
            "resolved": True,
            "campaign_slug": link.program.campaign.slug,
            "link_id": link.pk,
        },
    )
    target = referrals.invite_landing_path(link)
    forwarded_query = referrals.forwarded_invite_query(request.META.get("QUERY_STRING", ""))
    if forwarded_query:
        target = f"{target}?{forwarded_query}"
    return redirect(target)


def _member_registration_state(
    registration: CourseRegistration | None,
) -> str:
    """Why a signed-in visitor cannot invite yet, or ``""`` once they can."""

    if registration is None:
        return "none"
    if referrals.registration_qualifies(registration):
        return ""
    if not registration.email_confirmed:
        return "unconfirmed"
    if registration.status == CourseRegistration.Status.REJECTED:
        return "rejected"
    return "pending"


def _registration_cta(campaign: RegistrationCampaign, state: str) -> dict:
    """The one primary action for a visitor who has no link to copy yet."""

    registration_url = reverse("registration_campaign", kwargs={"campaign_slug": campaign.slug})
    if state == "none":
        return {"label": "Register", "href": registration_url}
    if state == "unconfirmed":
        return {
            "label": "Finish your registration",
            "href": f"{registration_url}#registration-form-heading",
        }
    return {}


def _dashboard_context(
    request: HttpRequest,
    campaign: RegistrationCampaign,
    program: ReferralProgram,
    registration: CourseRegistration | None,
    alias_form: ReferralAliasForm | None,
    alias_saved: bool,
) -> dict:
    link: ReferralLink | None = None
    excluded = False
    state = _member_registration_state(registration)
    if registration is not None and referrals.registration_qualifies(registration):
        link = referrals.link_for_registration(registration, program)
        excluded = link is not None and link.excluded_at is not None
        if excluded:
            link = None
    leaderboard_rows = referrals.leaderboard(program) if program.leaderboard_published else []
    cta = _registration_cta(campaign, state) if link is None else {}
    return {
        "campaign": campaign,
        "course": campaign.current_course,
        "program": program,
        "registration": registration,
        "registration_state": state,
        "link": link,
        "invite_url": referrals.invite_url(request, link) if link is not None else "",
        "counts": referrals.invite_counts(link) if link is not None else None,
        "excluded": excluded,
        "leaderboard": leaderboard_rows,
        "leaderboard_published": program.leaderboard_published,
        "primary_cta": cta,
        # The name form is drawn wherever a link is: a bound form after a
        # rejected submission, an empty one otherwise.
        "alias_form": (alias_form or ReferralAliasForm()) if link is not None else None,
        "alias_saved": alias_saved,
    }


@never_cache
@require_http_methods(["GET", "POST"])
def referral_dashboard_view(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    """A member's own invite link, and the campaign's leaderboard."""

    campaign = _active_registration_campaign(campaign_slug)
    program = referrals.active_program(campaign)
    if program is None:
        # A campaign without invitations has no invites page, for anyone.
        raise Http404("This campaign has no invitation program.")
    if not request.user.is_authenticated and not program.leaderboard_published:
        login_url = reverse("login")
        return redirect(f"{login_url}?next={quote(request.get_full_path())}")

    registration = _existing_user_registration(request, campaign)
    alias_form = None
    alias_saved = False
    if request.method == "POST":
        link = None
        if registration is not None and referrals.registration_qualifies(registration):
            link = referrals.link_for_registration(registration, program)
        if link is None or link.excluded_at is not None:
            # Nothing to save a name for; the GET view explains why.
            return redirect("referral_dashboard", campaign_slug=campaign.slug)
        alias_form = ReferralAliasForm(request.POST)
        if alias_form.is_valid():
            referrals.submit_alias(link, alias_form.cleaned_data["alias"])
            request.session["referral_alias_saved"] = True
            return redirect(f"{request.path}#referral-name-heading")
    elif request.session.pop("referral_alias_saved", False):
        alias_saved = True

    context = _dashboard_context(request, campaign, program, registration, alias_form, alias_saved)
    return render(request, "courses/referrals.html", context)
