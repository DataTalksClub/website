"""Campaign invitations: a member's personal invite link and what it earns.

The rules are written out in ``_docs/runbooks/referrals.md``. In short:

* Only a registration that is both email-confirmed and approved can hold a link
  or earn credit. An open campaign approves at submit, which on its own proves
  nothing about who typed the address.
* An invite is remembered in the session when its link is opened, and is
  stamped on the next registration created for that same campaign. It is never
  read from a form field and never changes afterwards.
* Credit is a count, set once, when the invitee's registration is confirmed
  and approved. It is not a course point and never reaches a leaderboard score.

Mirrors the legacy platform's ``courses/referrals.py`` (same-campaign link,
credited at most once per invitee, aggregate stats only), with an opaque token
in place of the registration id and no bonus points.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import parse_qsl, urlencode

from community_base.kernel.services import ServiceContext, validate_actor_ref
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import HttpRequest
from django.urls import reverse
from django.utils import timezone

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from course_management.observability import record_event
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.referral import (
    REFERRAL_ALIAS_MAX_LENGTH,
    ReferralAttribution,
    ReferralLink,
    ReferralProgram,
)

__all__ = [
    "INVITE_MEMORY",
    "InviteCounts",
    "LeaderboardRow",
    "ProgramAggregates",
    "ReferralAliasError",
    "ReferralProgramError",
    "SESSION_INVITE_KEY",
    "active_program",
    "attribute_registration",
    "clean_alias",
    "credit_registration",
    "decide_alias",
    "forwarded_invite_query",
    "invite_counts",
    "invite_landing_path",
    "invite_path",
    "invite_url",
    "leaderboard",
    "link_for_registration",
    "program_aggregates",
    "program_for_campaign",
    "registration_qualifies",
    "registration_state_changed",
    "remember_invite",
    "resweep_program",
    "resolve_invite",
    "set_link_excluded",
    "set_program_settings",
    "submit_alias",
]

logger = logging.getLogger(__name__)

#: Session key: ``{campaign_id: {"link": <id>, "at": <iso>}}``, one remembered
#: invite per campaign. It is separate from the cross-sell memory and from any
#: ``utm_*`` value, which say where a visit came from, not who invited it.
SESSION_INVITE_KEY = "referral_invite"
#: How long an opened link may wait for the registration it should credit.
INVITE_MEMORY = timedelta(days=30)
#: Query parameters an invite link hands on to the course page. Marketing
#: attribution travels with the visit; invitation attribution does not.
FORWARDED_QUERY_PREFIXES = ("utm_",)
#: Rows on a campaign leaderboard.
LEADERBOARD_SIZE = 25

_AUDIT_TARGET_TYPE = "courses.referral"


class ReferralAliasError(ValueError):
    """The leaderboard name a member typed cannot be shown."""


# -- who may invite -------------------------------------------------------------------


def registration_qualifies(registration: CourseRegistration) -> bool:
    """Whether a registration is a verified, accepted place in its campaign."""

    return bool(
        registration.email_confirmed and registration.status == CourseRegistration.Status.APPROVED
    )


def program_for_campaign(campaign: RegistrationCampaign) -> ReferralProgram | None:
    """The campaign's invitation program; ``None`` while it has none."""

    return ReferralProgram.objects.filter(campaign=campaign).first()


def active_program(campaign: RegistrationCampaign) -> ReferralProgram | None:
    """The campaign's program while it accepts invites, else ``None``.

    Off by default: a campaign with no program row, a program that is switched
    off, and a campaign that closed all look the same from here.
    """

    program = program_for_campaign(campaign)
    if program is None or not program.is_enabled or not campaign.is_active:
        return None
    return program


def _same_person(first: CourseRegistration, second: CourseRegistration) -> bool:
    """Whether two registrations are one person, by account or by address."""

    if first.user_id is not None and first.user_id == second.user_id:
        return True
    return first.email_normalized == second.email_normalized


@transaction.atomic
def link_for_registration(
    registration: CourseRegistration, program: ReferralProgram
) -> ReferralLink | None:
    """The member's invite link, created the first time one is needed.

    Only a confirmed, approved registration of the program's own campaign gets
    one. An excluded member keeps the row, but :func:`resolve_invite` stops
    resolving it and nothing more is credited.
    """

    if program.campaign_id != registration.campaign_id:
        return None
    if not registration_qualifies(registration):
        return None
    existing = ReferralLink.objects.filter(registration=registration).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            return ReferralLink.objects.create(registration=registration, program=program)
    except IntegrityError:
        # Two first views raced; the member has one link either way.
        return ReferralLink.objects.filter(registration=registration).first()


# -- the link -------------------------------------------------------------------------


def invite_path(link: ReferralLink) -> str:
    return reverse("referral_invite", kwargs={"token": link.token})


def invite_url(request: HttpRequest, link: ReferralLink) -> str:
    """The absolute link a member shares.

    It is built on the host the member is using. That host serves this route by
    definition, which the SEO canonical origin does not guarantee while the
    apex domain still points at the legacy site.
    """

    return request.build_absolute_uri(invite_path(link))


def resolve_invite(token: str) -> ReferralLink | None:
    """The live link behind an invite token, or ``None``.

    An unknown token, a program that is off, a campaign that closed, an owner
    who no longer has a confirmed place and an excluded member all resolve to
    the same ``None``.
    """

    token = (token or "").strip()
    if not token or len(token) > 32:
        return None
    link = (
        ReferralLink.objects.select_related("registration", "program", "program__campaign")
        .filter(token=token)
        .first()
    )
    return _live_link(link)


def _live_link(link: ReferralLink | None) -> ReferralLink | None:
    if link is None or link.excluded_at is not None:
        return None
    if not link.program.is_enabled or not link.program.campaign.is_active:
        return None
    if not registration_qualifies(link.registration):
        return None
    return link


def invite_landing_path(link: ReferralLink) -> str:
    """Where an opened link lands: the course page, or the campaign without one.

    The course page carries the registration call to action; a campaign that
    promotes no cohort yet has no course page to offer.
    """

    cohort = link.program.campaign.current_course
    if cohort is not None and cohort.course.visible and cohort.visible:
        return reverse("course_family", kwargs={"course_slug": cohort.course.slug})
    return reverse("registration_campaign", kwargs={"campaign_slug": link.program.campaign.slug})


def forwarded_invite_query(query_string: str) -> str:
    """The ``utm_*`` part of an invite link's query, for the landing redirect."""

    forwarded = [
        (name, value)
        for name, value in parse_qsl(query_string, keep_blank_values=False)
        if name.lower().startswith(FORWARDED_QUERY_PREFIXES)
    ]
    return urlencode(forwarded)


# -- remembering a click --------------------------------------------------------------


def remember_invite(request: HttpRequest, link: ReferralLink) -> None:
    """Keep an opened invite for the campaign it belongs to, replacing any earlier one."""

    remembered = request.session.get(SESSION_INVITE_KEY, {})
    if not isinstance(remembered, dict):
        remembered = {}
    remembered[str(link.program.campaign_id)] = {
        "link": link.pk,
        "at": timezone.now().isoformat(),
    }
    request.session[SESSION_INVITE_KEY] = remembered


def _remembered_link(request: HttpRequest, campaign: RegistrationCampaign) -> ReferralLink | None:
    """The still-live invite remembered for ``campaign``, or ``None``.

    Only the entry for this exact campaign is read, so a link opened for
    another campaign can never be credited here.
    """

    remembered = request.session.get(SESSION_INVITE_KEY, {})
    if not isinstance(remembered, dict):
        return None
    entry = remembered.get(str(campaign.pk))
    if not isinstance(entry, dict):
        return None
    try:
        link_id = int(entry["link"])
        opened_at = datetime.fromisoformat(entry["at"])
    except (KeyError, TypeError, ValueError):
        return None
    if opened_at.tzinfo is None or timezone.now() - opened_at > INVITE_MEMORY:
        return None
    link = (
        ReferralLink.objects.select_related("registration", "program", "program__campaign")
        .filter(pk=link_id, program__campaign_id=campaign.pk)
        .first()
    )
    return _live_link(link)


def _forget_invite(request: HttpRequest, campaign: RegistrationCampaign) -> None:
    remembered = request.session.get(SESSION_INVITE_KEY, {})
    if not isinstance(remembered, dict):
        return
    remembered.pop(str(campaign.pk), None)
    request.session[SESSION_INVITE_KEY] = remembered


# -- attribution and credit -----------------------------------------------------------


@transaction.atomic
def attribute_registration(
    request: HttpRequest, registration: CourseRegistration
) -> ReferralAttribution | None:
    """Record that a just-saved registration arrived through a remembered invite.

    The remembered invite for the registration's own campaign is consumed here,
    whether or not it is credited, so one opened link can never attach to two
    registrations. Another campaign's link, the member's own link and a
    re-submitted registration all leave no row.
    """

    link = _remembered_link(request, registration.campaign)
    _forget_invite(request, registration.campaign)
    if link is None:
        return None
    attribution = None
    try:
        with transaction.atomic():
            attribution = ReferralAttribution.objects.create(link=link, registration=registration)
    except IntegrityError:
        return None
    if _same_person(link.registration, registration):
        # Cannot normally happen: one address registers once per campaign. A
        # second account with a matching address still earns nothing.
        attribution.delete()
        return None
    record_event(
        "referral.attributed",
        request=request,
        user=getattr(request, "user", None),
        properties={
            "campaign_slug": registration.campaign.slug,
            "registration_id": registration.pk,
            "link_id": link.pk,
        },
    )
    credit_registration(registration)
    return ReferralAttribution.objects.get(pk=attribution.pk)


def credit_registration(registration: CourseRegistration) -> bool:
    """Credit the invite behind ``registration`` once it qualifies.

    Idempotent: the credit timestamp is set once, under the attribution row's
    lock. Nothing is credited before the invitee's registration is both
    email-confirmed and approved, while the program is off, or while the
    inviter is excluded or no longer holds a confirmed place.
    """

    with transaction.atomic():
        # Lock the attribution row only. Every join here would be an inner
        # join, but the linked rows are read in their own queries so the lock
        # stays on the one row this transition writes.
        attribution = (
            ReferralAttribution.objects.select_for_update(of=("self",))
            .filter(registration_id=registration.pk)
            .first()
        )
        if attribution is None or attribution.credited_at is not None:
            return False
        invitee = CourseRegistration.objects.filter(pk=registration.pk).first()
        link = (
            ReferralLink.objects.select_related("registration", "program")
            .filter(pk=attribution.link_id)
            .first()
        )
        if invitee is None or link is None:
            return False
        if not registration_qualifies(invitee):
            return False
        if not link.program.is_enabled or link.excluded_at is not None:
            return False
        if not registration_qualifies(link.registration):
            return False
        if _same_person(link.registration, invitee):
            return False
        attribution.credited_at = timezone.now()
        attribution.save(update_fields=["credited_at"])
    record_event(
        "referral.credited",
        properties={
            "campaign_slug": invitee.campaign.slug,
            "registration_id": invitee.pk,
            "link_id": link.pk,
        },
    )
    return True


def registration_state_changed(registration: CourseRegistration) -> None:
    """Re-evaluate credits after a registration was confirmed or reviewed.

    As an invitee, its own invite may now qualify. As an inviter who has just
    been approved (or re-approved), the invites waiting on it may. Both are
    no-ops for a registration with no link and no attribution.
    """

    credit_registration(registration)
    link = ReferralLink.objects.filter(registration_id=registration.pk).first()
    if link is None:
        return
    pending = link.attributions.filter(credited_at__isnull=True).values_list(
        "registration_id", flat=True
    )
    for registration_id in list(pending):
        credit_registration(CourseRegistration(pk=registration_id))


# -- what a member sees ----------------------------------------------------------------


@dataclass(frozen=True)
class InviteCounts:
    """An inviter's own figures. Counts only: never who the invitees are."""

    confirmed: int
    waiting: int


def invite_counts(link: ReferralLink) -> InviteCounts:
    counts = link.attributions.aggregate(
        confirmed=Count("id", filter=Q(credited_at__isnull=False)),
        waiting=Count("id", filter=Q(credited_at__isnull=True)),
    )
    return InviteCounts(confirmed=counts["confirmed"], waiting=counts["waiting"])


@dataclass(frozen=True)
class LeaderboardRow:
    position: int
    alias: str
    confirmed: int


def leaderboard(program: ReferralProgram, limit: int = LEADERBOARD_SIZE) -> list[LeaderboardRow]:
    """The campaign's invite leaderboard: approved opt-in names by confirmed invites.

    Only a reviewed alias is shown, never a contact, and only members with at
    least one confirmed invite are listed. Equal counts share a position.
    """

    ranked = list(
        ReferralLink.objects.filter(
            program=program,
            excluded_at__isnull=True,
            alias_status=ReferralLink.AliasStatus.APPROVED,
        )
        .annotate(
            confirmed=Count("attributions", filter=Q(attributions__credited_at__isnull=False))
        )
        .filter(confirmed__gt=0)
        .order_by("-confirmed", "alias", "pk")
        .values_list("alias", "confirmed")[:limit]
    )
    rows: list[LeaderboardRow] = []
    previous_count: int | None = None
    position = 0
    for alias, confirmed in ranked:
        if confirmed != previous_count:
            position = len(rows) + 1
            previous_count = confirmed
        rows.append(LeaderboardRow(position=position, alias=alias, confirmed=confirmed))
    return rows


def clean_alias(raw: str) -> str:
    """The leaderboard name a member may be shown under.

    A name or a handle. Not an email address, a link or a row of digits: the
    leaderboard shows names, never contact details.
    """

    alias = " ".join((raw or "").split())
    if not 2 <= len(alias) <= REFERRAL_ALIAS_MAX_LENGTH:
        raise ReferralAliasError(f"Use between 2 and {REFERRAL_ALIAS_MAX_LENGTH} characters.")
    lowered = alias.lower()
    if "@" in alias or "://" in lowered or "www." in lowered:
        raise ReferralAliasError("Use a name or a handle, not an email address or a link.")
    if not any(character.isalpha() for character in alias):
        raise ReferralAliasError("Use a name or a handle, not only digits and symbols.")
    return alias


@transaction.atomic
def submit_alias(link: ReferralLink, raw: str) -> ReferralLink:
    """The member asks to appear on the leaderboard under ``raw``.

    Every new text waits for review; resubmitting an already approved name
    changes nothing.
    """

    alias = clean_alias(raw)
    if link.alias == alias and link.alias_status == ReferralLink.AliasStatus.APPROVED:
        return link
    link.alias = alias
    link.alias_status = ReferralLink.AliasStatus.PENDING
    link.alias_decided_at = None
    link.save(update_fields=["alias", "alias_status", "alias_decided_at", "updated_at"])
    return link


# -- operating a program ---------------------------------------------------------------


class ReferralProgramError(ValueError):
    """A program-level change is not allowed in the program's current state."""


def _audit_context(actor_ref: str, actor_id) -> AuditWriteContext:
    validate_actor_ref(actor_ref)
    service_context = ServiceContext.from_current(actor_ref=actor_ref)
    return AuditWriteContext.from_service_context(service_context, actor_id=actor_id)


def resweep_program(program: ReferralProgram) -> None:
    """Re-check every invite in ``program`` still waiting to be credited."""

    pending = ReferralAttribution.objects.filter(link__program=program, credited_at__isnull=True)
    for registration_id in pending.values_list("registration_id", flat=True):
        credit_registration(CourseRegistration(pk=registration_id))


@transaction.atomic
def set_program_settings(
    campaign: RegistrationCampaign,
    *,
    is_enabled: bool,
    leaderboard_published: bool,
    actor_ref: str,
    actor_id=None,
) -> ReferralProgram:
    """Create or change a campaign's invitation program.

    A campaign with no row gets one here, so nothing exists until an operator
    decides it should. Publishing the leaderboard needs an enabled program, and
    enabling re-checks the invites that waited while the program was off.
    """

    if leaderboard_published and not is_enabled:
        raise ReferralProgramError("Enable invitations before publishing the leaderboard.")
    program, created = ReferralProgram.objects.get_or_create(campaign=campaign)
    before = {
        "is_enabled": program.is_enabled,
        "leaderboard_published": program.leaderboard_published,
    }
    was_enabled = program.is_enabled
    program.is_enabled = is_enabled
    program.leaderboard_published = leaderboard_published
    program.save(update_fields=["is_enabled", "leaderboard_published", "updated_at"])
    record_audit_event(
        action=(
            "courses.referral_program.created" if created else "courses.referral_program.updated"
        ),
        target_type="courses.referral_program",
        target_label=campaign.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=_audit_context(actor_ref, actor_id),
        changes={
            name: {"before": before[name], "after": getattr(program, name)} for name in before
        },
        metadata={"campaign_id": campaign.pk, "program_id": program.pk},
    )
    if is_enabled and not was_enabled:
        resweep_program(program)
    return program


def _lock_link(link: ReferralLink) -> ReferralLink:
    return (
        ReferralLink.objects.select_for_update()
        .select_related("program", "program__campaign")
        .get(pk=link.pk)
    )


def _record_link_decision(link: ReferralLink, action: str, changes: dict, *, actor_ref, actor_id):
    record_audit_event(
        action=action,
        target_type="courses.referral_link",
        target_label=link.program.campaign.slug,
        outcome=AuditEvent.Outcome.SUCCEEDED,
        context=_audit_context(actor_ref, actor_id),
        changes=changes,
        metadata={"campaign_id": link.program.campaign_id, "link_id": link.pk},
    )


@transaction.atomic
def decide_alias(
    link: ReferralLink, decision: str, *, actor_ref: str, actor_id=None
) -> ReferralLink:
    """Operator review of a leaderboard name: ``approved`` or ``rejected``."""

    if decision not in (ReferralLink.AliasStatus.APPROVED, ReferralLink.AliasStatus.REJECTED):
        raise ReferralAliasError("A leaderboard name is either approved or rejected.")
    locked = _lock_link(link)
    if not locked.alias:
        raise ReferralAliasError("This member has not asked to be on the leaderboard.")
    before = locked.alias_status
    locked.alias_status = decision
    locked.alias_decided_at = timezone.now()
    locked.save(update_fields=["alias_status", "alias_decided_at", "updated_at"])
    _record_link_decision(
        locked,
        "courses.referral_link.alias_decided",
        {"alias_status": {"before": before, "after": decision}},
        actor_ref=actor_ref,
        actor_id=actor_id,
    )
    return locked


@transaction.atomic
def set_link_excluded(
    link: ReferralLink, excluded: bool, *, actor_ref: str, actor_id=None
) -> ReferralLink:
    """Switch one member's participation off, or back on.

    While excluded the link stops resolving, nothing more is credited, and the
    member leaves the leaderboard. Credits already earned stay recorded.
    """

    locked = _lock_link(link)
    was_excluded = locked.excluded_at is not None
    if excluded and not was_excluded:
        locked.excluded_at = timezone.now()
    elif not excluded and was_excluded:
        locked.excluded_at = None
    locked.save(update_fields=["excluded_at", "updated_at"])
    _record_link_decision(
        locked,
        "courses.referral_link.exclusion_changed",
        {"excluded": {"before": was_excluded, "after": excluded}},
        actor_ref=actor_ref,
        actor_id=actor_id,
    )
    if not excluded and registration_qualifies(locked.registration):
        # An owner back in good standing: the invites that waited may qualify.
        for registration_id in locked.attributions.filter(credited_at__isnull=True).values_list(
            "registration_id", flat=True
        ):
            credit_registration(CourseRegistration(pk=registration_id))
    return locked


@dataclass(frozen=True)
class ProgramAggregates:
    """Operational counts for one program. No member is identified by them."""

    links: int
    excluded: int
    aliases_pending: int
    aliases_approved: int
    attributed: int
    confirmed: int


def program_aggregates(program: ReferralProgram) -> ProgramAggregates:
    links = ReferralLink.objects.filter(program=program)
    attributions = ReferralAttribution.objects.filter(link__program=program)
    link_counts = links.aggregate(
        excluded=Count("id", filter=Q(excluded_at__isnull=False)),
        aliases_pending=Count("id", filter=Q(alias_status=ReferralLink.AliasStatus.PENDING)),
        aliases_approved=Count("id", filter=Q(alias_status=ReferralLink.AliasStatus.APPROVED)),
    )
    attribution_counts = attributions.aggregate(
        total=Count("id"),
        confirmed=Count("id", filter=Q(credited_at__isnull=False)),
    )
    return ProgramAggregates(
        links=links.count(),
        excluded=link_counts["excluded"],
        aliases_pending=link_counts["aliases_pending"],
        aliases_approved=link_counts["aliases_approved"],
        attributed=attribution_counts["total"],
        confirmed=attribution_counts["confirmed"],
    )
