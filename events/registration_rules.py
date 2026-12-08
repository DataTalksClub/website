"""Who may register for an event: ordinary registration or confirmed course referrals.

An event's rule lives on its site-owned ``EventOperatorConfig``
(``registration_rule``, ``referral_campaign``, ``referral_threshold``).  The
ordinary rule lets anyone register.  The referral rule admits a signed-in
member once ``threshold`` people they invited hold a confirmed registration on
the rule's course campaign for its cohort -- the count of
``courses.services.invite_links.confirmed_invite_counts``, the same number the
member's "Invite a friend" link shows.  Nothing is stored for it: progress is
read from the registrations themselves every time.

Every path that seats someone asks :func:`may_register` (the public form, the
emailed confirmation link) or skips a gated event outright (seats created on a
course signup or a series attach), so the rule has no side door.  The title and
description stay public; only the seat is gated.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.urls import reverse

from event_registrants.models import EventOperatorConfig, RegistrationRule

__all__ = [
    "ReferralRule",
    "RulePrompt",
    "is_gated",
    "may_register",
    "referral_rule",
    "rule_prompt",
]


@dataclass(frozen=True, slots=True)
class ReferralRule:
    """One event's referral rule: ``threshold`` confirmed invites to a campaign's cohort."""

    campaign_id: int
    cohort_id: int
    threshold: int


@dataclass(frozen=True, slots=True)
class RulePrompt:
    """What the registration card says to one viewer about the rule.

    ``course_title`` and ``course_url`` are public; ``confirmed``, ``eligible``
    and ``invite_link`` belong to the signed-in viewer and are never cached.
    """

    threshold: int
    course_title: str
    course_url: str
    confirmed: int = 0
    eligible: bool = False
    invite_link: Any = None

    @property
    def remaining(self) -> int:
        return max(self.threshold - self.confirmed, 0)


def _config(event: Any) -> EventOperatorConfig | None:
    try:
        return event.operator_config
    except EventOperatorConfig.DoesNotExist:
        return None


def referral_rule(event: Any) -> ReferralRule | None:
    """The event's referral rule, or ``None`` when anyone may register."""

    config = _config(event)
    if config is None or config.registration_rule != RegistrationRule.COURSE_REFERRALS:
        return None
    if (
        config.referral_campaign_id is None
        or config.referral_cohort_id is None
        or not config.referral_threshold
    ):
        return None
    return ReferralRule(
        campaign_id=config.referral_campaign_id,
        cohort_id=config.referral_cohort_id,
        threshold=int(config.referral_threshold),
    )


def is_gated(event: Any) -> bool:
    return referral_rule(event) is not None


def _confirmed_referrals(user: Any, campaign: Any, cohort_id: int) -> tuple[int, Any]:
    """The member's confirmed invites to ``campaign``'s cohort and their inviting registration."""

    from courses.services.invite_links import confirmed_invite_counts, inviter_registration

    inviter = inviter_registration(user, campaign)
    if inviter is None:
        return 0, None
    return confirmed_invite_counts([inviter], cohort=cohort_id).get(inviter.pk, 0), inviter


def may_register(user: Any, event: Any, *, rule: ReferralRule | None = None) -> bool:
    """Whether ``user`` may take a seat at ``event`` under its rule.

    Always true for an ordinary event.  For a referral event only a signed-in
    account with an address qualifies, judged by its own registrations -- never
    an address typed into a form.
    """

    rule = rule if rule is not None else referral_rule(event)
    if rule is None:
        return True
    if not getattr(user, "is_authenticated", False) or not (user.email or "").strip():
        return False
    from courses.models import RegistrationCampaign

    campaign = RegistrationCampaign.objects.filter(pk=rule.campaign_id).first()
    if campaign is None:
        return False
    confirmed, _inviter = _confirmed_referrals(user, campaign, rule.cohort_id)
    return confirmed >= rule.threshold


def rule_prompt(rule: ReferralRule, user: Any) -> RulePrompt | None:
    """The card's rule text, and for a signed-in member their verified progress."""

    from courses.models import Cohort, RegistrationCampaign
    from courses.services.invite_links import invite_link_for_campaign

    campaign = RegistrationCampaign.objects.filter(pk=rule.campaign_id).first()
    cohort = Cohort.objects.select_related("course").filter(pk=rule.cohort_id).first()
    if campaign is None or cohort is None:
        return None
    course_title = cohort.title
    course_url = reverse("course_family", kwargs={"course_slug": cohort.course.slug})
    prompt = RulePrompt(threshold=rule.threshold, course_title=course_title, course_url=course_url)
    if not getattr(user, "is_authenticated", False) or not (user.email or "").strip():
        return prompt
    confirmed, inviter = _confirmed_referrals(user, campaign, rule.cohort_id)
    # The link attributes to the edition the campaign promotes now; it is
    # offered only while that is the rule's cohort, so its count is this one.
    invite_link = (
        invite_link_for_campaign(user, campaign)
        if inviter is not None and campaign.current_course_id == rule.cohort_id
        else None
    )
    return RulePrompt(
        threshold=rule.threshold,
        course_title=course_title,
        course_url=course_url,
        confirmed=confirmed,
        eligible=confirmed >= rule.threshold,
        invite_link=invite_link,
    )
