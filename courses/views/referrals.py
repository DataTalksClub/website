"""The cohort's "Invite friends" page, its invite leaderboard and the protected reward download.

``/courses/<family>/<cohort>/invite`` gives a learner their personal invite
link, their verified progress and the cohort's milestone rewards, and ends with
one line on where they stand. ``/courses/<family>/<cohort>/invite/leaderboard``
is the ranking on its own page, public like the course (score) leaderboard and
separate from it. Every number comes from
``courses.services.referral_progress``, which the event gate reads too.

All three views are private dynamic responses (``core.cache_policy``). The page
carries the viewer's own link and progress, so no shared cache ever keeps it.
The download sends bytes from the database only to a signed-in member who has
the reward unlocked, with ``Cache-Control: private, no-store``. No public URL
exists for the file.
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, HttpResponseForbidden
from django.shortcuts import render
from django.urls import reverse
from django.utils.cache import patch_cache_control
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from course_management.observability import record_event
from courses.models import CourseRegistration
from courses.models.referral_rewards import ReferralReward
from courses.services.invite_links import invite_link_for_campaign
from courses.services.referral_progress import (
    RewardGroup,
    inviter_standing,
    milestones,
    next_group,
    pending_invites,
    referral_leaderboard,
    referral_scope,
    reward_groups,
    reward_readiness,
    reward_states,
    staff_reward_issues,
    verified_invites,
)
from courses.views.url_utils import get_cohort_or_404

logger = logging.getLogger(__name__)


def _viewer_registration(user, campaign) -> CourseRegistration | None:
    """The viewer's own registration on ``campaign``, confirmed or not."""

    if not getattr(user, "is_authenticated", False):
        return None
    from django.db.models import Q

    email = (user.email or "").strip().lower()
    matches = Q(user=user)
    if email:
        matches |= Q(email_normalized=email)
    return CourseRegistration.objects.filter(matches, campaign=campaign).order_by("pk").first()


def _link_state(user, scope, inviter, invite_link) -> tuple[str, CourseRegistration | None]:
    """The viewer's invite-link state, and their unconfirmed registration when that is the state."""

    if not getattr(user, "is_authenticated", False):
        return "signed_out", None
    if invite_link is not None:
        return "can_invite", None
    if inviter is not None:
        return "closed", None
    registration = _viewer_registration(user, scope.campaign)
    if registration is None:
        return "not_registered", None
    if not registration.email_confirmed:
        return "unconfirmed", registration
    return "not_eligible", None


def _base_context(request, cohort, scope) -> dict:
    return {
        "course": cohort,
        "course_family": cohort.course,
        "scope": scope,
        "login_url": f"{reverse('login')}?next={quote(request.path)}",
        "course_family_url": reverse("course_family", kwargs={"course_slug": cohort.course.slug}),
        "invite_url": reverse("cohort_referrals", args=[cohort.course.slug, cohort.identifier]),
        "invite_leaderboard_url": reverse(
            "cohort_referral_leaderboard", args=[cohort.course.slug, cohort.identifier]
        ),
    }


def _progress_line(
    verified: int, pending: int, upcoming: RewardGroup | None, has_rewards: bool
) -> str:
    """The hero's one line, e.g. "2 verified · 1 waiting to confirm · 1 more for the workshop"."""

    parts = [f"{verified} verified"]
    if pending:
        parts.append(f"{pending} waiting to confirm")
    if upcoming is not None:
        parts.append(f"{upcoming.remaining} more for {upcoming.target}")
    elif has_rewards:
        parts.append("every reward unlocked")
    return " · ".join(parts)


@never_cache
@require_GET
def referral_page_view(request, course_slug: str, cohort_identifier: str):
    cohort = get_cohort_or_404(course_slug, cohort_identifier)
    request._resolved_cohort = cohort  # type: ignore[attr-defined]
    scope = referral_scope(cohort)
    user = request.user
    context = _base_context(request, cohort, scope)
    if scope is None:
        context.update({"link_state": "no_program", "groups": [], "standing": None})
        return render(request, "courses/referrals.html", context)

    verified, inviter = verified_invites(user, scope.campaign, cohort.pk)
    invite_link = None
    if inviter is not None and scope.accepting_invites:
        # The member's own invite page: the one GET that may create their
        # code, if neither their registration nor the worker has yet.
        invite_link = invite_link_for_campaign(user, scope.campaign, create_code=True)
    is_staff = bool(getattr(user, "is_staff", False))
    reward_set = scope.reward_set
    show_rewards = reward_set is not None and (reward_set.published or is_staff)
    rewards = reward_states(scope, verified) if show_rewards else []
    groups = reward_groups(rewards)
    upcoming = next_group(groups)
    link_state, unconfirmed = _link_state(user, scope, inviter, invite_link)
    # Only a member with an inviting registration has progress to show.
    tracking = link_state in {"can_invite", "closed"}
    pending = pending_invites(inviter, scope) if tracking else 0
    nodes, track_max = milestones(groups)
    context.update(
        {
            "link_state": link_state,
            "tracking": tracking,
            "invite_link": invite_link,
            "unconfirmed_registration": unconfirmed,
            "verified": verified,
            "pending": pending,
            "progress_line": _progress_line(verified, pending, upcoming, bool(groups)),
            "groups": groups,
            "milestones": nodes,
            "track_max": track_max,
            "track_percent": (min(100, round(verified * 100 / track_max)) if track_max else 0),
            "rewards_preview": show_rewards and reward_set is not None and not reward_set.published,
            "standing": inviter_standing(scope, inviter.pk if inviter is not None else None),
            # Staff see one folded setup panel; a learner's HTML never carries it.
            "staff_issues": staff_reward_issues(rewards) if is_staff else [],
            "reward_set_admin_url": (
                reverse("admin:courses_referralrewardset_change", args=[reward_set.pk])
                if is_staff and reward_set is not None
                else ""
            ),
        }
    )
    return render(request, "courses/referrals.html", context)


@never_cache
@require_GET
def referral_leaderboard_view(request, course_slug: str, cohort_identifier: str):
    """The cohort's invite leaderboard: ranking only, public, display names only."""

    cohort = get_cohort_or_404(course_slug, cohort_identifier)
    request._resolved_cohort = cohort  # type: ignore[attr-defined]
    scope = referral_scope(cohort)
    context = _base_context(request, cohort, scope)
    context["course_leaderboard_url"] = reverse(
        "cohort_leaderboard", args=[cohort.course.slug, cohort.identifier]
    )
    if scope is None:
        context.update({"board": None, "viewer_inviter": False})
        return render(request, "courses/referral_leaderboard.html", context)
    _verified, inviter = verified_invites(request.user, scope.campaign, cohort.pk)
    board = referral_leaderboard(
        scope, viewer_inviter_id=inviter.pk if inviter is not None else None
    )
    context.update({"board": board, "viewer_inviter": inviter is not None})
    return render(request, "courses/referral_leaderboard.html", context)


@never_cache
@require_GET
@login_required
def referral_reward_download_view(
    request, course_slug: str, cohort_identifier: str, reward_id: int
):
    """Send an unlocked, released download reward to the member who earned it.

    404 for anything that is not a released download of a published set on this
    exact cohort (unreleased rewards stay invisible), 403 for a member who has
    not reached its threshold.
    """

    cohort = get_cohort_or_404(course_slug, cohort_identifier)
    scope = referral_scope(cohort)
    if scope is None or scope.reward_set is None or not scope.reward_set.published:
        raise Http404("No such reward.")
    reward = (
        ReferralReward.objects.filter(
            pk=reward_id, reward_set=scope.reward_set, kind=ReferralReward.Kind.DOWNLOAD
        )
        .defer("file_bytes")
        .first()
    )
    if reward is None:
        raise Http404("No such reward.")
    issues, _url = reward_readiness(reward, scope)
    if issues:
        raise Http404("No such reward.")
    verified, inviter = verified_invites(request.user, scope.campaign, cohort.pk)
    if inviter is None or verified < reward.threshold:
        return HttpResponseForbidden("This reward is not unlocked for your account.")
    data = ReferralReward.objects.filter(pk=reward.pk).values_list("file_bytes", flat=True).first()
    if not data:
        raise Http404("No such reward.")
    record_event(
        "referral_reward.downloaded",
        request=request,
        user=request.user,
        properties={"reward_id": reward.pk, "cohort_id": cohort.pk, "verified": verified},
    )
    response = HttpResponse(
        bytes(data), content_type=reward.file_content_type or "application/octet-stream"
    )
    filename = reward.file_name or f"reward-{reward.pk}"
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    response["Content-Length"] = str(len(data))
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    patch_cache_control(response, private=True, no_store=True)
    return response
