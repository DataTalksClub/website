"""The cohort's "Invite friends" page and its protected reward download.

``/courses/<family>/<cohort>/invite`` gives a learner their personal invite
link, their verified progress, the cohort's milestone rewards and the invite
leaderboard. It is separate from the course (score) leaderboard. Every number
comes from ``courses.services.referral_progress``, which the event gate reads
too.

Both views are private dynamic responses (``core.cache_policy``). The page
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
    next_milestone,
    referral_leaderboard,
    referral_scope,
    reward_readiness,
    reward_states,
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


def _link_state(user, scope, inviter, invite_link) -> str:
    if not getattr(user, "is_authenticated", False):
        return "signed_out"
    if invite_link is not None:
        return "can_invite"
    if inviter is not None:
        return "closed"
    registration = _viewer_registration(user, scope.campaign)
    if registration is None:
        return "not_registered"
    if not registration.email_confirmed:
        return "unconfirmed"
    return "not_eligible"


@never_cache
@require_GET
def referral_page_view(request, course_slug: str, cohort_identifier: str):
    cohort = get_cohort_or_404(course_slug, cohort_identifier)
    request._resolved_cohort = cohort  # type: ignore[attr-defined]
    scope = referral_scope(cohort)
    user = request.user
    context: dict = {
        "course": cohort,
        "course_family": cohort.course,
        "scope": scope,
        "login_url": f"{reverse('login')}?next={quote(request.path)}",
        "course_family_url": reverse("course_family", kwargs={"course_slug": cohort.course.slug}),
    }
    if scope is None:
        context.update({"link_state": "no_program", "rows": [], "you_row": None, "rewards": []})
        return render(request, "courses/referrals.html", context)

    verified, inviter = verified_invites(user, scope.campaign, cohort.pk)
    invite_link = None
    if inviter is not None and scope.accepting_invites:
        invite_link = invite_link_for_campaign(user, scope.campaign)
    is_staff = bool(getattr(user, "is_staff", False))
    reward_set = scope.reward_set
    show_rewards = reward_set is not None and (reward_set.published or is_staff)
    rewards = reward_states(scope, verified) if show_rewards else []
    upcoming = next_milestone(rewards)
    rows, you_row = referral_leaderboard(
        scope, viewer_inviter_id=inviter.pk if inviter is not None else None
    )
    progress_max = upcoming.reward.threshold if upcoming is not None else None
    link_state = _link_state(user, scope, inviter, invite_link)
    context.update(
        {
            "link_state": link_state,
            # Only a member with an inviting registration has progress to show.
            "tracking": link_state in {"can_invite", "closed"},
            "invite_link": invite_link,
            "verified": verified,
            "rewards": rewards,
            "rewards_preview": show_rewards and reward_set is not None and not reward_set.published,
            "show_issues": is_staff,
            "next_milestone": upcoming,
            "progress_max": progress_max,
            "progress_percent": (
                min(100, round(verified * 100 / progress_max)) if progress_max else 100
            ),
            "rows": rows,
            "you_row": you_row,
        }
    )
    return render(request, "courses/referrals.html", context)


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
    data = (
        ReferralReward.objects.filter(pk=reward.pk).values_list("file_bytes", flat=True).first()
    )
    if not data:
        raise Http404("No such reward.")
    record_event(
        "referral_reward.downloaded",
        request=request,
        user=request.user,
        properties={"reward_id": reward.pk, "cohort_id": cohort.pk, "verified": verified},
    )
    response = HttpResponse(bytes(data), content_type=reward.file_content_type or "application/octet-stream")
    filename = reward.file_name or f"reward-{reward.pk}"
    response["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(filename)}"
    response["Content-Length"] = str(len(data))
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    patch_cache_control(response, private=True, no_store=True)
    return response
