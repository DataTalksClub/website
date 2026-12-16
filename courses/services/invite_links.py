"""Personal invite links: one per member per course, attributed on registration.

This is the CMP referral program (``course-management-platform``
``courses/referrals.py`` and ``remember_invite_click`` /
``attribute_invite_referrer``) carried over and opened to every course.  The
mechanism is unchanged:

1. a visit with ``?ref=`` is remembered in the session, keyed by the campaign
   the page registers through (``invite_referrers``, CMP's own key);
2. when that visitor's registration for the same campaign is saved, it gets
   ``referred_by`` = the inviter's registration on that campaign;
3. unknown codes, other campaigns and self-invites are ignored silently and
   never fail a registration.

Three things changed, because they are what kept it GenMedia-only or unsafe:

* **Who has a link.**  CMP offered one only to an *approved* registration, and
  only an approval campaign (GenMedia) ever approves; every open campaign's
  imported rows stay ``pending``.  Here a registration can invite once its
  email is confirmed and it is approved on an approval campaign, or simply not
  rejected on an open one (:func:`_eligible_registrations`).
* **What the link carries.**  CMP used ``?ref=<registration id>``, a guessable
  sequential row id.  The value is now the member's random
  :class:`~courses.models.invite.InviteCode`, the same on every course.
* **Where it points.**  The course page ``/courses/<family>``, which is
  becoming the registration page, instead of ``/courses/register/<campaign>/``.
  Both pages remember the visit, so a redirect between them keeps it as long
  as either sees the query.

Nothing personal reaches the visitor: no name, no "invited by", no count.  The
attribution waits in the session (the necessary session cookie, no new one)
for :data:`ATTRIBUTION_WINDOW`.
"""

from __future__ import annotations

import re
import secrets
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q, QuerySet
from django.db.models.functions import Coalesce, Lower, Trim
from django.urls import reverse
from django.utils import timezone

from courses.models.cohort import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.invite import InviteCode
from courses.services.learner_state import RegistrationSnapshot
from courses.services.registration_campaigns import (
    active_campaigns_for_cohorts,
    family_registration,
)
from courses.share_links import (
    course_share_text,
    course_share_topics,
    linkedin_share_url,
    x_share_url,
)

__all__ = [
    "ATTRIBUTION_WINDOW",
    "INVITE_QUERY_PARAM",
    "InviteLink",
    "InviterCount",
    "attribute_invite_referrer",
    "attribute_remembered_invite",
    "campaign_inviter_counts",
    "cohort_invite_standings",
    "confirmed_invite_counts",
    "family_campaign",
    "invite_code_for",
    "invite_link_for_campaign",
    "invite_link_for_family",
    "inviter_registration",
    "invite_links_for_families",
    "create_missing_invite_codes",
    "pending_invite_count",
    "stored_invite_code",
    "remember_invite_visit",
    "remembered_invite",
]

INVITE_QUERY_PARAM = "ref"
SESSION_KEY = "invite_referrers"

#: How long a remembered invite visit can still attribute a registration.  It
#: matches Django's default session lifetime (two weeks), which bounds it anyway.
ATTRIBUTION_WINDOW = timedelta(days=14)

#: Lowercase letters and digits without the look-alikes 0/o, 1/l/i: a code read
#: aloud or retyped from a screenshot still resolves.
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_LENGTH = 8
_CODE_PATTERN = re.compile(rf"^[{CODE_ALPHABET}]{{{CODE_LENGTH}}}$")
_CREATE_ATTEMPTS = 5


@dataclass(frozen=True, slots=True)
class InviteLink:
    """What the ``_invite_link.html`` include renders for one course."""

    url: str
    course_title: str
    share_text: str
    x_share_url: str
    joined_count: int
    linkedin_share_url: str = ""


@dataclass(frozen=True, slots=True)
class InviterCount:
    """One row of the Studio table: an inviter's registration and its invitees."""

    registration: CourseRegistration
    invited: int


def _new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def stored_invite_code(user) -> str | None:
    """The member's code if it exists, else ``None``; never writes.

    Pages call this (intake 8885c3d4): creating the code on a learner's first
    cohort-page view was an INSERT inside a GET that sent the rest of the
    request to the primary.  The code is created off-request instead -- by the
    registration's job and by :func:`create_missing_invite_codes` on the worker
    -- and until then the page simply has no invite link.
    """

    from courses.services.learner_state import built_learner_state, learner_value_active

    if learner_value_active():
        built = built_learner_state(user)
        if built is not None:
            return built.invite_code
        from courses.services.learner_state import learner_invite_code

        return learner_invite_code(user)
    return InviteCode.objects.filter(user=user).values_list("code", flat=True).first()


def invite_code_for(user) -> str:
    """The member's code, created on first use and stable from then on (off-request only)."""

    existing = stored_invite_code(user)
    if existing:
        return existing
    for _ in range(_CREATE_ATTEMPTS):
        try:
            with transaction.atomic():
                return InviteCode.objects.create(user=user, code=_new_code()).code
        except IntegrityError:
            # Either a code collision (retry with a new one) or a concurrent
            # request created this user's row first (read it back).
            existing = InviteCode.objects.filter(user=user).values_list("code", flat=True).first()
            if existing:
                return existing
    raise RuntimeError("could not allocate a unique invite code")


#: Members given a code per worker run; the rest wait for the next run.
INVITE_CODE_SWEEP_LIMIT = 2000


def create_missing_invite_codes(limit: int = INVITE_CODE_SWEEP_LIMIT) -> int:
    """Give a code to every member with a confirmed registration and none yet.

    Runs on the worker (``courses.invite_code_jobs``), so existing learners get
    their code without a page view writing it.  A code collision or a row a
    concurrent run created is skipped by ``ignore_conflicts`` and retried on
    the next run.  Returns how many members were missing one.

    Two capped probes, no per-user correlated subquery over a sliced window:
    the old ``Exists(linked) | Exists(by_email)`` evaluated two subplans per
    user (1.8 s on prod: 35k users, 196k registrations), while slicing users
    *before* matching starved every confirmed member past the window (prod
    copy: the first 500 code-less members by pk have no confirmed registration
    at all, so the sweep returned 0 forever).  Instead each side of the exact
    same ``Exists(linked) | Exists(by_email)`` match is capped on its own --
    distinct confirmed ``user_id``s without a code, and code-less members
    matching a confirmed registration by normalized email -- and the union is
    ordered by pk and capped at ``limit`` in Python.  Capping each side (not
    the users up front) keeps the first-``limit`` eligible members exact: any
    member of the first ``limit`` eligible is in the first ``limit`` of at
    least one side.
    """

    from django.db import connections

    precheck_db = (
        "replica"
        if "replica" in settings.DATABASES and not connections["default"].in_atomic_block
        else "default"
    )
    confirmed = CourseRegistration.objects.using(precheck_db).filter(email_confirmed=True)
    linked_ids = list(
        confirmed.filter(user_id__isnull=False)
        .exclude(user_id__in=InviteCode.objects.using(precheck_db).values("user_id"))
        .values_list("user_id", flat=True)
        .distinct()
        .order_by("user_id")[:limit]
    )
    by_email = confirmed.exclude(email_normalized="").filter(
        email_normalized=Lower(Trim(OuterRef("email")))
    )
    email_ids = list(
        get_user_model()
        .objects.using(precheck_db)
        .filter(invite_code__isnull=True)
        .filter(Exists(by_email))
        .order_by("pk")
        .values_list("pk", flat=True)[:limit]
    )
    user_ids = sorted(set(linked_ids) | set(email_ids))[:limit]
    if not user_ids:
        return 0
    InviteCode.objects.bulk_create(
        [InviteCode(user_id=user_id, code=_new_code()) for user_id in user_ids],
        batch_size=500,
        ignore_conflicts=True,
    )
    if user_ids:
        # A bulk_create sends no post_save: bump the minted learners explicitly.
        from courses.services.learner_state import bump_learner_state

        bump_learner_state(user_ids=user_ids)
    return len(user_ids)


def _eligible_registrations(campaign: RegistrationCampaign) -> QuerySet[CourseRegistration]:
    """Registrations on ``campaign`` that may invite, and so may be attributed to."""

    registrations = CourseRegistration.objects.filter(campaign=campaign, email_confirmed=True)
    if campaign.requires_approval:
        return registrations.filter(status=CourseRegistration.Status.APPROVED)
    return registrations.exclude(status=CourseRegistration.Status.REJECTED)


def _inviter_registration(user, campaign: RegistrationCampaign) -> CourseRegistration | None:
    email = (user.email or "").strip().lower()
    matches = Q(user=user)
    if email:
        matches |= Q(email_normalized=email)
    return _eligible_registrations(campaign).filter(matches).order_by("pk").first()


def family_campaign(family: Course) -> RegistrationCampaign | None:
    return family_registration(family).campaign


def _absolute(path: str) -> str:
    origin = getattr(settings, "CANONICAL_ORIGIN", "https://datatalks.club").rstrip("/")
    return f"{origin}{path}"


def invite_link_for_family(
    user,
    family: Course,
    *,
    cohorts: list[Cohort] | None = None,
    campaigns: list[RegistrationCampaign] | None = None,
    create_code: bool = False,
) -> InviteLink | None:
    """The member's personal invite link for ``family``, or ``None``.

    ``None`` unless the member is signed in, the family is taking registrations
    (it has an active campaign), and the member's own registration for that
    campaign can invite.  The page that link opens resolves the same campaign,
    so the link is offered exactly when it can attribute.
    """

    cohorts_by_family = {family.pk: cohorts} if cohorts is not None else None
    return invite_links_for_families(
        user,
        [family],
        cohorts_by_family=cohorts_by_family,
        campaigns=campaigns,
        create_code=create_code,
    ).get(family.pk)


def _can_invite(
    registration: CourseRegistration | RegistrationSnapshot, campaign: RegistrationCampaign
) -> bool:
    """:func:`_eligible_registrations` for a row already in memory."""

    if not registration.email_confirmed:
        return False
    if campaign.requires_approval:
        return registration.status == CourseRegistration.Status.APPROVED
    return registration.status != CourseRegistration.Status.REJECTED


def invite_links_for_families(
    user,
    families: Iterable[Course],
    *,
    cohorts_by_family: dict[UUID, list[Cohort]] | None = None,
    campaigns: list[RegistrationCampaign] | None = None,
    create_code: bool = False,
) -> dict[UUID, InviteLink]:
    """:func:`invite_link_for_family` for many families in a fixed number of queries.

    Keyed by family id; a family with no link is absent.  The member home asks
    once for every course it lists rather than once per course.  Only the
    member's own invite page passes ``create_code``; any other page reads the
    code and shows no link until it exists (:func:`stored_invite_code`).
    """

    families = list({family.pk: family for family in families}.values())
    if not families or not getattr(user, "is_authenticated", False):
        return {}
    if cohorts_by_family is not None and all(family.pk in cohorts_by_family for family in families):
        editions_by_family = {family.pk: cohorts_by_family[family.pk] for family in families}
    else:
        editions_by_family = {family.pk: [] for family in families}
        for cohort in Cohort.objects.filter(course__in=families, visible=True):
            editions_by_family[cohort.course_id].append(cohort)
    all_editions = [cohort for editions in editions_by_family.values() for cohort in editions]
    if campaigns is None:
        campaigns = active_campaigns_for_cohorts(all_editions)
    campaign_by_family = {}
    cohort_by_family: dict[UUID, Cohort] = {}
    for family in families:
        offer = family_registration(
            family, editions=editions_by_family[family.pk], campaigns=campaigns
        )
        if offer.campaign is not None:
            campaign_by_family[family.pk] = offer.campaign
        if offer.cohort is not None:
            cohort_by_family[family.pk] = offer.cohort
    if not campaign_by_family:
        return {}

    from courses.services.learner_state import learner_value_active

    inviter_by_campaign: dict[int, Any] = {}
    campaign_ids = {campaign.pk: campaign for campaign in campaign_by_family.values()}
    matching_regs: list[Any] = []
    if learner_value_active():
        from courses.services.learner_state import learner_registrations

        matching_regs = sorted(
            (r for r in learner_registrations(user) if r.campaign_id in campaign_ids),
            key=lambda r: r.pk,
        )
    else:
        email = (user.email or "").strip().lower()
        matches = Q(user=user)
        if email:
            matches |= Q(email_normalized=email)
        matching_regs = list(
            CourseRegistration.objects.filter(matches, campaign_id__in=campaign_ids).order_by("pk")
        )
    for registration in matching_regs:
        campaign = campaign_ids[registration.campaign_id]
        if registration.campaign_id not in inviter_by_campaign and _can_invite(
            registration, campaign
        ):
            inviter_by_campaign[registration.campaign_id] = registration
    if not inviter_by_campaign:
        return {}

    code = invite_code_for(user) if create_code else stored_invite_code(user)
    if not code:
        return {}
    if learner_value_active():
        from courses.services.learner_state import learner_invite_counts

        joined = learner_invite_counts(user)
    else:
        joined = confirmed_invite_counts(inviter_by_campaign.values())
    query = urlencode({INVITE_QUERY_PARAM: code})
    links: dict[UUID, InviteLink] = {}
    for family in families:
        promo = campaign_by_family.get(family.pk)
        inviter = inviter_by_campaign.get(promo.pk) if promo is not None else None
        if inviter is None:
            continue
        path = reverse("course_family", kwargs={"course_slug": family.slug})
        url = _absolute(f"{path}?{query}")
        edition = cohort_by_family.get(family.pk)
        share_text = course_share_text(
            course_title=family.title,
            start_date=edition.start_date if edition is not None else None,
            today=timezone.localdate(),
            topics=course_share_topics(family.slug),
        )
        links[family.pk] = InviteLink(
            url=url,
            course_title=family.title,
            share_text=share_text,
            x_share_url=x_share_url(share_text, url),
            joined_count=joined.get(inviter.pk, 0),
            linkedin_share_url=linkedin_share_url(url),
        )
    return links


def remember_invite_visit(request, campaign: RegistrationCampaign | None) -> None:
    """Remember a ``?ref=`` visit to a page that registers through ``campaign``.

    Silently does nothing for a missing or malformed code, an unknown code, the
    visitor's own code, or an inviter whose registration cannot invite.  The
    latest valid visit wins, as it did on CMP.
    """

    if campaign is None or request.method != "GET":
        return
    raw = (request.GET.get(INVITE_QUERY_PARAM) or "").strip().lower()
    if not _CODE_PATTERN.match(raw):
        return
    code = InviteCode.objects.filter(code=raw).select_related("user").first()
    if code is None:
        return
    if request.user.is_authenticated and request.user.pk == code.user_id:
        return
    inviter = _inviter_registration(code.user, campaign)
    if inviter is None:
        return
    remembered = dict(request.session.get(SESSION_KEY, {}))
    remembered[str(campaign.pk)] = {"registration": inviter.pk, "at": int(time.time())}
    request.session[SESSION_KEY] = remembered


def attribute_invite_referrer(request, registration: CourseRegistration) -> bool:
    """Stamp ``referred_by`` from a remembered invite visit; return whether it did.

    Same-campaign only, inside :data:`ATTRIBUTION_WINDOW`, never onto a
    registration that already has a referrer (a cross-sell source), and never a
    self-invite by row, account or address.  The remembered visit is consumed
    either way.
    """

    remembered = dict(request.session.get(SESSION_KEY, {}))
    entry = remembered.pop(str(registration.campaign_id), None)
    if entry is None:
        return False
    request.session[SESSION_KEY] = remembered
    return attribute_remembered_invite(registration, entry)


def remembered_invite(request, campaign: RegistrationCampaign) -> dict | None:
    """The invite visit this session remembers for ``campaign``, left in place.

    A signup that finishes elsewhere (the onboarding engine's emailed link,
    on any device) carries it and hands it to :func:`attribute_remembered_invite`.
    """

    entry = (request.session.get(SESSION_KEY) or {}).get(str(campaign.pk))
    return dict(entry) if isinstance(entry, dict) else None


def attribute_remembered_invite(registration: CourseRegistration, entry: object) -> bool:
    """Stamp ``referred_by`` from one remembered visit (same rules as the session path)."""

    if not isinstance(entry, dict) or registration.referred_by_id is not None:
        return False
    try:
        inviter_id = int(entry["registration"])
        visited_at = int(entry["at"])
    except (KeyError, TypeError, ValueError):
        return False
    if time.time() - visited_at > ATTRIBUTION_WINDOW.total_seconds():
        return False
    campaign = registration.campaign
    inviter = _eligible_registrations(campaign).filter(pk=inviter_id).first()
    if inviter is None or inviter.pk == registration.pk:
        return False
    if inviter.user_id is not None and inviter.user_id == registration.user_id:
        return False
    if inviter.email_normalized == registration.email_normalized:
        return False
    registration.referred_by = inviter
    registration.save(update_fields=["referred_by", "updated_at"])
    return True


def confirmed_invite_counts(
    inviters: Iterable[Any], *, cohort: Cohort | int | None = None
) -> dict[int, int]:
    """Confirmed invitees per inviter registration id: the one count of an invite.

    A registration counts toward the inviter whose registration it is
    ``referred_by`` when it is on the inviter's *own* campaign (a cross-sell
    points at another campaign's row) for the edition ``cohort`` -- by default
    the edition the campaign promotes now, since one campaign spans editions --
    its email is confirmed, it is not rejected, it did not arrive as a
    cross-sell, and it is not the inviter by account or address.  Distinct
    addresses, so one person never counts twice.
    An inviter with none is absent.  The invite link's "registered with it so
    far" and the event registration rule (``events.registration_rules``) both
    read this, so they always agree.
    """

    inviter_ids = [inviter.pk for inviter in inviters]
    if not inviter_ids:
        return {}
    rows = _confirmed_invites(cohort).filter(referred_by__in=inviter_ids)
    return {int(inviter): int(count) for inviter, count in _counts_by_inviter(rows)}


def _confirmed_invites(cohort: Cohort | int | None) -> QuerySet[CourseRegistration]:
    """Every registration that counts as an invite for ``cohort``: the one definition.

    :func:`confirmed_invite_counts` narrows it to given inviters and
    :func:`cohort_invite_standings` to every inviter who can invite, so a member's
    own progress and their leaderboard row are the same number.
    """

    return _attributed_invites(cohort).filter(email_confirmed=True)


def _attributed_invites(cohort: Cohort | int | None) -> QuerySet[CourseRegistration]:
    """Every invite registration for ``cohort`` that would count once its email is confirmed."""

    return (
        CourseRegistration.objects.filter(
            referred_by__isnull=False,
            campaign=F("referred_by__campaign"),
        )
        .filter(Q(course=cohort) if cohort is not None else Q(course=F("campaign__current_course")))
        .exclude(status=CourseRegistration.Status.REJECTED)
        .exclude(source__startswith="xsell")
        .exclude(email_normalized=F("referred_by__email_normalized"))
        .exclude(user__isnull=False, user=F("referred_by__user"))
    )


def _counts_by_inviter(rows: QuerySet[CourseRegistration]) -> list[tuple[int, int]]:
    return [
        (int(inviter), int(count))
        for inviter, count in rows.values("referred_by")
        .annotate(count=Count("email_normalized", distinct=True))
        .values_list("referred_by", "count")
        if inviter is not None
    ]


def cohort_invite_standings(
    campaign: RegistrationCampaign, cohort: Cohort | int
) -> dict[int, tuple[int, datetime | None]]:
    """Confirmed invitees for ``cohort`` per inviter registration on ``campaign`` that can invite.

    The referral leaderboard's numbers: the rows of :func:`confirmed_invite_counts`
    for every inviter :func:`inviter_registration` could return, in one query.
    Each count comes with when the inviter reached it: the latest confirmation
    among their counted invitees (the registration time for a row imported
    without one), which orders inviters who are tied on the count.
    """

    inviters = _eligible_registrations(campaign).values("pk")
    rows = (
        _confirmed_invites(cohort)
        .filter(referred_by__in=inviters)
        .values("referred_by")
        .annotate(
            count=Count("email_normalized", distinct=True),
            reached=Max(Coalesce("email_confirmation_confirmed_at", "created_at")),
        )
        .values_list("referred_by", "count", "reached")
    )
    return {
        int(inviter): (int(count), reached)
        for inviter, count, reached in rows
        if inviter is not None
    }


def pending_invite_count(inviter: CourseRegistration, cohort: Cohort | int) -> int:
    """Friends who registered for ``cohort`` through ``inviter``'s link but have not confirmed yet.

    Only a number: the invite page says how many are waiting, never who.  An
    address that already counts (a second, unconfirmed row for a friend who
    confirmed another) is not waiting.
    """

    attributed = _attributed_invites(cohort).filter(referred_by=inviter)
    confirmed = attributed.filter(email_confirmed=True).values("email_normalized")
    return (
        attributed.filter(email_confirmed=False)
        .exclude(email_normalized__in=confirmed)
        .values("email_normalized")
        .distinct()
        .count()
    )


def inviter_registration(user, campaign: RegistrationCampaign) -> CourseRegistration | None:
    """The member's own registration on ``campaign`` that may invite, or ``None``."""

    if not getattr(user, "is_authenticated", False):
        return None
    return _inviter_registration(user, campaign)


def invite_link_for_campaign(
    user, campaign: RegistrationCampaign, *, create_code: bool = False
) -> InviteLink | None:
    """The member's invite link that attributes to ``campaign``, or ``None``.

    The link opens the campaign's course page, which remembers the visit for
    the campaign that page registers through; it is offered only while that is
    ``campaign`` itself, so every registration it brings counts here.
    """

    cohort = campaign.current_course
    if cohort is None:
        return None
    family = cohort.course
    if family_campaign(family) != campaign:
        return None
    return invite_link_for_family(user, family, create_code=create_code)


def campaign_inviter_counts(campaign: RegistrationCampaign, limit: int = 50) -> list[InviterCount]:
    """Who brought registrations to ``campaign`` through an invite link, most first.

    An invite referral is a registration whose ``referred_by`` is on the *same*
    campaign; a cross-sell referral points at another campaign's registration
    and is not counted.  CMP's GenMedia referrals, once reconciled
    (``scripts/prod/import_cmp_registration_referrals.py``), are counted the
    same way.
    """

    rows = (
        CourseRegistration.objects.filter(campaign=campaign, referred_by__campaign=F("campaign"))
        .values("referred_by")
        .annotate(invited=Count("pk"))
        .order_by("-invited", "referred_by")[:limit]
    )
    counts = {row["referred_by"]: row["invited"] for row in rows}
    inviters = CourseRegistration.objects.filter(pk__in=counts).select_related("user")
    by_pk = {inviter.pk: inviter for inviter in inviters}
    return [
        InviterCount(registration=by_pk[pk], invited=invited)
        for pk, invited in counts.items()
        if pk in by_pk
    ]
