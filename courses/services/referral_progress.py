"""One cohort's invite program: verified progress, the leaderboard and rewards.

This module is the single place that decides how many verified invites a
member has for one exact cohort:

* :func:`verified_invites` returns a member's own count. The invite page,
  the reward download and the event registration rule
  (``events.registration_rules``) all read it.
* :func:`referral_leaderboard` ranks every inviter by the same definition
  (``courses.services.invite_links._confirmed_invites``), so a member's row and
  their own progress are always the same number.

A *scope* is a campaign plus the exact cohort its invitees must register for.
A cohort with a reward set uses the campaign the set names. Any other cohort
uses the campaign that registers people for it, so every course gets the link,
the progress and the leaderboard with no setup. Counts stay pinned to the
cohort after the campaign moves on to the next edition.

The leaderboard shows display names only: a learner's leaderboard name for the
cohort when they have one (hidden when they chose to hide it), otherwise a
stable generated name. It never shows a registration's name, address or invite
code.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from django.db.models import Count
from django.urls import reverse

from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.models.referral_rewards import ReferralReward, ReferralRewardSet
from courses.random_names import stable_random_name
from courses.services.invite_links import (
    cohort_invite_standings,
    confirmed_invite_counts,
    inviter_registration,
    pending_invite_count,
)

__all__ = [
    "LEADERBOARD_SIZE",
    "HIDDEN_NAME",
    "InviterStanding",
    "LeaderboardRow",
    "Milestone",
    "ReferralLeaderboard",
    "ReferralScope",
    "RewardGroup",
    "RewardState",
    "inviter_standing",
    "milestones",
    "next_group",
    "reward_noun",
    "pending_invites",
    "referral_leaderboard",
    "referral_scope",
    "reward_groups",
    "reward_states",
    "staff_reward_issues",
    "scope_for_campaign",
    "verified_invite_count",
    "verified_invites",
]

LEADERBOARD_SIZE = 25
HIDDEN_NAME = "Hidden participant"


@dataclass(frozen=True, slots=True)
class ReferralScope:
    campaign: RegistrationCampaign
    cohort: Cohort
    reward_set: ReferralRewardSet | None = None

    @property
    def accepting_invites(self) -> bool:
        """Whether a new invite link can still attribute to this cohort.

        A link attributes to the edition the campaign promotes now, so once
        the campaign moves on, earned progress stays and new links stop.
        """

        return bool(self.campaign.is_active and self.campaign.current_course_id == self.cohort.pk)


def scope_for_campaign(campaign: RegistrationCampaign, cohort: Cohort) -> ReferralScope:
    reward_set = ReferralRewardSet.objects.filter(cohort=cohort, campaign=campaign).first()
    return ReferralScope(campaign=campaign, cohort=cohort, reward_set=reward_set)


def referral_scope(cohort: Cohort) -> ReferralScope | None:
    """The campaign whose invites count for ``cohort``, or ``None`` when nobody registers for it."""

    reward_set = ReferralRewardSet.objects.select_related("campaign").filter(cohort=cohort).first()
    if reward_set is not None:
        return ReferralScope(campaign=reward_set.campaign, cohort=cohort, reward_set=reward_set)
    campaign = (
        RegistrationCampaign.objects.filter(current_course=cohort)
        .order_by("-is_active", "pk")
        .first()
    )
    if campaign is None:
        # The campaign has moved on to a later edition: the one most of this
        # cohort's registrations came through.
        row = (
            CourseRegistration.objects.filter(course=cohort)
            .values("campaign")
            .annotate(n=Count("pk"))
            .order_by("-n", "campaign")
            .first()
        )
        if row is None:
            return None
        campaign = RegistrationCampaign.objects.filter(pk=row["campaign"]).first()
        if campaign is None:
            return None
    return ReferralScope(campaign=campaign, cohort=cohort)


def verified_invites(user: Any, campaign: RegistrationCampaign, cohort_id: int) -> tuple[int, Any]:
    """The member's verified invites for one exact cohort, and their inviting registration.

    ``(0, None)`` unless the member is signed in with a registration on
    ``campaign`` that can invite (email confirmed; approved on an approval
    campaign, not rejected on an open one).
    """

    inviter = inviter_registration(user, campaign)
    if inviter is None:
        return 0, None
    return confirmed_invite_counts([inviter], cohort=cohort_id).get(inviter.pk, 0), inviter


def verified_invite_count(user: Any, scope: ReferralScope) -> int:
    return verified_invites(user, scope.campaign, scope.cohort.pk)[0]


# --- the leaderboard -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LeaderboardRow:
    """One inviter on the board.

    ``rank`` is competition ranking (1, 1, 1, 4). ``tied_above`` marks a row
    that shares its rank with the row before it, so the board prints the
    number once per tie group and "=" on the rest.
    """

    rank: int
    name: str
    verified: int
    is_you: bool = False
    tied_above: bool = False


@dataclass(frozen=True, slots=True)
class ReferralLeaderboard:
    """The ranked board, the viewer's own row when it is outside the top, and the totals."""

    rows: list[LeaderboardRow]
    you: LeaderboardRow | None
    total: int
    has_ties: bool
    viewer_rank: int | None = None
    viewer_verified: int = 0


@dataclass(frozen=True, slots=True)
class InviterStanding:
    """Where the viewer stands, without loading any names: the invite page's teaser."""

    total: int
    rank: int | None


def _display_names(cohort: Cohort, registrations: list[CourseRegistration]) -> dict[int, str]:
    user_ids = {reg.user_id for reg in registrations if reg.user_id is not None}
    enrollments = {
        enrollment.student_id: enrollment
        for enrollment in Enrollment.objects.filter(course=cohort, student_id__in=user_ids).only(
            "student_id", "display_name", "display_on_leaderboard"
        )
    }
    names: dict[int, str] = {}
    for reg in registrations:
        enrollment = enrollments.get(reg.user_id) if reg.user_id is not None else None
        if enrollment is not None and not enrollment.display_on_leaderboard:
            names[reg.pk] = HIDDEN_NAME
        elif enrollment is not None and enrollment.display_name:
            names[reg.pk] = enrollment.display_name
        else:
            names[reg.pk] = stable_random_name(f"referral-leaderboard:{reg.pk}")
    return names


def _ranked(scope: ReferralScope) -> tuple[list[tuple[int, int]], dict[int, int]]:
    """Every inviter with a verified invite, best first, and each one's competition rank.

    Most verified invites first. Within equal counts, whoever reached the count
    first comes first (the latest confirmation among their counted invitees),
    then the earlier registration.
    """

    standings = cohort_invite_standings(scope.campaign, scope.cohort.pk)
    far_future = datetime.max.replace(tzinfo=UTC)
    ordered = sorted(
        standings.items(),
        key=lambda item: (-item[1][0], item[1][1] or far_future, item[0]),
    )
    ranks: dict[int, int] = {}
    previous = None
    rank = 0
    for index, (pk, (count, _reached)) in enumerate(ordered, 1):
        if count != previous:
            rank = index
            previous = count
        ranks[pk] = rank
    return [(pk, count) for pk, (count, _reached) in ordered], ranks


def inviter_standing(scope: ReferralScope, viewer_inviter_id: int | None) -> InviterStanding:
    ordered, ranks = _ranked(scope)
    rank = ranks.get(viewer_inviter_id) if viewer_inviter_id is not None else None
    return InviterStanding(total=len(ordered), rank=rank)


def referral_leaderboard(
    scope: ReferralScope, *, viewer_inviter_id: int | None = None, limit: int | None = None
) -> ReferralLeaderboard:
    """The top ``limit`` inviters and, when outside them, the viewer's own row.

    ``limit`` defaults to :data:`LEADERBOARD_SIZE`.

    Ranked by :func:`_ranked`. Inviters with no verified invite are not listed.
    """

    if limit is None:
        limit = LEADERBOARD_SIZE
    ordered, ranks = _ranked(scope)
    counts = dict(ordered)
    top = ordered[:limit]
    wanted = [pk for pk, _ in top]
    viewer_outside = (
        viewer_inviter_id is not None
        and viewer_inviter_id in counts
        and (viewer_inviter_id not in wanted)
    )
    if viewer_outside:
        wanted.append(viewer_inviter_id)  # type: ignore[arg-type]
    registrations = list(CourseRegistration.objects.filter(pk__in=wanted).only("pk", "user_id"))
    names = _display_names(scope.cohort, registrations)
    rows = []
    previous_rank = None
    for pk, count in top:
        rows.append(
            LeaderboardRow(
                rank=ranks[pk],
                name=names.get(pk, HIDDEN_NAME),
                verified=count,
                is_you=pk == viewer_inviter_id,
                tied_above=ranks[pk] == previous_rank,
            )
        )
        previous_rank = ranks[pk]
    you = None
    if viewer_outside:
        you = LeaderboardRow(
            rank=ranks[viewer_inviter_id],  # type: ignore[index]
            name=names.get(viewer_inviter_id, HIDDEN_NAME),  # type: ignore[arg-type]
            verified=counts[viewer_inviter_id],  # type: ignore[index]
            is_you=True,
        )
    rank_counts = Counter(ranks.values())
    return ReferralLeaderboard(
        rows=rows,
        you=you,
        total=len(ordered),
        has_ties=any(rank_counts[row.rank] > 1 for row in [*rows, *([you] if you else [])]),
        viewer_rank=ranks.get(viewer_inviter_id) if viewer_inviter_id is not None else None,
        viewer_verified=counts.get(viewer_inviter_id, 0) if viewer_inviter_id is not None else 0,
    )


# --- rewards ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class RewardState:
    """One reward as one viewer sees it.

    ``unlocked`` is the viewer's verified count against the threshold.
    ``ready`` means the reward can be delivered now. ``issues`` lists, for
    staff, what still stands between the reward and ``ready``.
    """

    reward: ReferralReward
    unlocked: bool
    ready: bool
    remaining: int
    action_url: str = ""
    action_label: str = ""
    issues: tuple[str, ...] = field(default_factory=tuple)


def _event_issues(reward: ReferralReward, scope: ReferralScope) -> tuple[list[str], str]:
    from events.lifecycle import is_published
    from events.registration_rules import referral_rule

    event = reward.event
    if event is None:
        return ["No event is linked yet."], ""
    issues = []
    if not is_published(event) or event.public_id is None:
        issues.append("The event is not published.")
    rule = referral_rule(event)
    if rule is None or (rule.campaign_id, rule.cohort_id, rule.threshold) != (
        scope.campaign.pk,
        scope.cohort.pk,
        reward.threshold,
    ):
        issues.append(
            "The event's registration rule is not this cohort's referral gate at this threshold."
        )
    url = f"/events/{event.public_id}/{event.slug}" if event.public_id is not None else ""
    return issues, url


def reward_readiness(reward: ReferralReward, scope: ReferralScope) -> tuple[tuple[str, ...], str]:
    """What still blocks ``reward`` (empty when deliverable) and where its action points."""

    issues: list[str] = []
    url = ""
    if reward.kind == ReferralReward.Kind.EVENT:
        issues, url = _event_issues(reward, scope)
    else:
        if not reward.has_file:
            issues.append("No file is uploaded yet.")
        url = reverse(
            "cohort_referral_reward_download",
            kwargs={
                "course_slug": scope.cohort.course.slug,
                "cohort_identifier": scope.cohort.identifier,
                "reward_id": reward.pk,
            },
        )
    if not reward.released:
        issues.append("Not released yet.")
    return tuple(issues), url


def _event_noun(reward: ReferralReward) -> str:
    """How the page names an event reward in a sentence: "the workshop" or "the event"."""

    text = f"{reward.title} {reward.description}".lower()
    return "the workshop" if "workshop" in text else "the event"


def reward_noun(reward: ReferralReward) -> str:
    """A reward named inside "1 more for …": the event's kind, or a download's title."""

    if reward.kind == ReferralReward.Kind.EVENT:
        return _event_noun(reward)
    return reward.title


def reward_states(scope: ReferralScope, verified: int) -> list[RewardState]:
    if scope.reward_set is None:
        return []
    rewards = (
        scope.reward_set.rewards.select_related("event")
        .defer("file_bytes")
        .order_by("threshold", "position", "pk")
    )
    states = []
    for reward in rewards:
        issues, url = reward_readiness(reward, scope)
        unlocked = verified >= reward.threshold
        ready = not issues
        label = ""
        if ready:
            label = (
                f"Register for {_event_noun(reward)}"
                if reward.kind == ReferralReward.Kind.EVENT
                else "Download"
            )
        states.append(
            RewardState(
                reward=reward,
                unlocked=unlocked,
                ready=ready,
                remaining=max(reward.threshold - verified, 0),
                action_url=url if ready and unlocked else "",
                action_label=label,
                issues=issues,
            )
        )
    return states


@dataclass(frozen=True, slots=True)
class RewardGroup:
    """Every reward at one threshold: the page heads the group once ("10 invites · 2 rewards")."""

    threshold: int
    states: list[RewardState]
    unlocked: bool
    remaining: int

    @property
    def target(self) -> str:
        """What reaching this threshold earns, inside "1 more for …"."""

        if len(self.states) == 1:
            return reward_noun(self.states[0].reward)
        return f"{len(self.states)} rewards"


def reward_groups(states: list[RewardState]) -> list[RewardGroup]:
    groups: dict[int, list[RewardState]] = {}
    for state in states:
        groups.setdefault(state.reward.threshold, []).append(state)
    return [
        RewardGroup(
            threshold=threshold,
            states=members,
            unlocked=members[0].unlocked,
            remaining=members[0].remaining,
        )
        for threshold, members in sorted(groups.items())
    ]


@dataclass(frozen=True, slots=True)
class Milestone:
    """One node on the invite page's milestone track."""

    threshold: int
    rewards: int
    reached: bool
    percent: int


def milestones(groups: list[RewardGroup]) -> tuple[list[Milestone], int]:
    """One node per distinct threshold on a track scaled to the highest one, and that maximum."""

    if not groups:
        return [], 0
    top = groups[-1].threshold
    nodes = [
        Milestone(
            threshold=group.threshold,
            rewards=len(group.states),
            reached=group.unlocked,
            percent=round(group.threshold * 100 / top) if top else 100,
        )
        for group in groups
    ]
    return nodes, top


def next_group(groups: list[RewardGroup]) -> RewardGroup | None:
    return next((group for group in groups if not group.unlocked), None)


def staff_reward_issues(states: list[RewardState]) -> list[RewardState]:
    """The rewards that are not deliverable yet, with what blocks each: staff only."""

    return [state for state in states if state.issues]


def pending_invites(inviter: CourseRegistration | None, scope: ReferralScope) -> int:
    """How many friends registered through the member's link and still have to confirm."""

    if inviter is None:
        return 0
    return pending_invite_count(inviter, scope.cohort.pk)
