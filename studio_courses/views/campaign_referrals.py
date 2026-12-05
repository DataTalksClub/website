"""Studio: one campaign's invitation program.

The page is the operator's whole view of a program (``courses/referrals.py``):
its counts, whether it is on and whether its leaderboard is public, and the
members who hold a link, with the two decisions an operator makes about a
member: is their leaderboard name acceptable, and may they keep inviting.

It sits behind the same course-operator right as the campaign's other pages
(``helpers.staff_required``) and every decision is written by the service with
an audit event.
"""

from django import forms
from django.contrib import messages
from django.core.paginator import Page
from django.db.models import BooleanField, Case, Count, Q, Value, When
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render

from courses import referrals
from courses.models.cohort import RegistrationCampaign
from courses.models.referral import ReferralLink

from .helpers import paginate_queryset, staff_required

MEMBERS_PAGE_SIZE = 50
MEMBER_FILTERS = ("all", "pending", "excluded")
_SETTINGS_ACTION = "settings"
_ALIAS_ACTIONS = {
    "approve_alias": ReferralLink.AliasStatus.APPROVED,
    "reject_alias": ReferralLink.AliasStatus.REJECTED,
}


class ReferralProgramSettingsForm(forms.Form):
    """Whether the campaign accepts invites, and whether its leaderboard is public."""

    is_enabled = forms.BooleanField(
        required=False,
        label="Invitations are on",
        help_text=(
            "Members with a confirmed, approved registration get a personal link, "
            "and the invites they bring are counted."
        ),
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )
    leaderboard_published = forms.BooleanField(
        required=False,
        label="Leaderboard is public",
        help_text="Show the campaign's invite leaderboard to everyone.",
        widget=forms.CheckboxInput(attrs={"class": "form-check-input"}),
    )

    def clean(self):
        cleaned_data = super().clean() or {}
        if cleaned_data.get("leaderboard_published") and not cleaned_data.get("is_enabled"):
            raise forms.ValidationError(
                "Turn invitations on before publishing the leaderboard.",
                code="published_without_enabled",
            )
        return cleaned_data


def _actor_ref(request: HttpRequest) -> str:
    return f"user:{request.user.pk}"


def _apply_member_action(request: HttpRequest, campaign: RegistrationCampaign) -> None:
    """One operator decision about one member, posted from the member list."""

    link = get_object_or_404(
        ReferralLink.objects.select_related("program", "program__campaign"),
        pk=request.POST.get("link_id"),
        program__campaign=campaign,
    )
    action = request.POST.get("referral_action", "")
    try:
        if action in _ALIAS_ACTIONS:
            referrals.decide_alias(
                link,
                _ALIAS_ACTIONS[action],
                actor_ref=_actor_ref(request),
                actor_id=request.user.pk,
            )
            decision = "approved" if action == "approve_alias" else "rejected"
            messages.success(request, f"Leaderboard name {decision}.")
        elif action in {"exclude", "restore"}:
            referrals.set_link_excluded(
                link,
                action == "exclude",
                actor_ref=_actor_ref(request),
                actor_id=request.user.pk,
            )
            state = "excluded from" if action == "exclude" else "restored to"
            messages.success(request, f"Member {state} invitations.")
        else:
            messages.error(request, "Unknown invitation action.")
    except referrals.ReferralAliasError as error:
        messages.error(request, str(error))


def _members_page(request: HttpRequest, program, show: str) -> Page:
    """The program's links: names awaiting review first, then latest change."""

    members = ReferralLink.objects.filter(program=program)
    if show == "pending":
        members = members.filter(alias_status=ReferralLink.AliasStatus.PENDING)
    elif show == "excluded":
        members = members.filter(excluded_at__isnull=False)
    members = members.annotate(
        awaiting=Case(
            When(alias_status=ReferralLink.AliasStatus.PENDING, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        ),
        confirmed=Count("attributions", filter=Q(attributions__credited_at__isnull=False)),
        waiting=Count("attributions", filter=Q(attributions__credited_at__isnull=True)),
    ).order_by("-awaiting", "-updated_at", "-pk")
    return paginate_queryset(request, members, MEMBERS_PAGE_SIZE)


@staff_required
def campaign_referrals(request: HttpRequest, campaign_slug: str) -> HttpResponse:
    campaign = get_object_or_404(
        RegistrationCampaign.objects.select_related("current_course"),
        slug=campaign_slug,
    )
    program = referrals.program_for_campaign(campaign)
    settings_form = ReferralProgramSettingsForm(
        initial={
            "is_enabled": bool(program and program.is_enabled),
            "leaderboard_published": bool(program and program.leaderboard_published),
        }
    )
    show = request.GET.get("show", "all")
    if show not in MEMBER_FILTERS:
        show = "all"

    if request.method == "POST":
        if request.POST.get("referral_action", "") == _SETTINGS_ACTION:
            settings_form = ReferralProgramSettingsForm(request.POST)
            if settings_form.is_valid():
                referrals.set_program_settings(
                    campaign,
                    is_enabled=settings_form.cleaned_data["is_enabled"],
                    leaderboard_published=settings_form.cleaned_data["leaderboard_published"],
                    actor_ref=_actor_ref(request),
                    actor_id=request.user.pk,
                )
                messages.success(request, "Invitation program saved.")
                return redirect("studio_courses_campaign_referrals", campaign_slug=campaign.slug)
        else:
            if program is None:
                messages.error(request, "This campaign has no invitation program yet.")
            else:
                _apply_member_action(request, campaign)
            return redirect("studio_courses_campaign_referrals", campaign_slug=campaign.slug)

    aggregates = referrals.program_aggregates(program) if program is not None else None
    members_page = _members_page(request, program, show) if program is not None else None
    return render(
        request,
        "studio_courses/campaign_referrals.html",
        {
            "campaign": campaign,
            "course": campaign.current_course,
            "program": program,
            "aggregates": aggregates,
            "settings_form": settings_form,
            "members_page": members_page,
            "page_range": (
                members_page.paginator.get_elided_page_range(members_page.number)
                if members_page is not None
                else []
            ),
            "show": show,
            # Carries the member filter through the paginator's page links.
            "pagination_querystring": f"&show={show}" if show != "all" else "",
        },
    )
