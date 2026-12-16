"""Which registration campaign a cohort registers through.

Registration always happens on this site.  A cohort reaches its campaign through one of
two bindings, and the course management platform publishes both:

* ``RegistrationCampaign.current_course`` -- the edition the campaign is promoting *now*.
  CMP clears it when that edition stops taking registrations, so this is the binding that
  means "register for this edition".
* ``Cohort.registration_url`` -- the campaign page the cohort's own row names, of the form
  ``https://courses.datatalks.club/register/<campaign-slug>/``.  It outlives
  ``current_course``, so it is the binding that means "this course registers here", and it
  is what turns a finished edition's dead external link into an internal
  "register for the next edition".

Nothing is derived.  A registration URL that is not a campaign path, or that names a
campaign this database does not hold, resolves to nothing: the page then offers no
registration at all rather than guessing at one.  ``mlops-zoomcamp-2025`` is exactly that
case -- finished, with no successor and no campaign -- and it must stay silent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from community_base.kernel.services import ServiceContext, validate_actor_ref
from django.db import transaction
from django.db.models import Q

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from courses.models.cohort import Cohort, Course, RegistrationCampaign

__all__ = [
    "FamilyRegistration",
    "RegistrationCampaignStateError",
    "active_campaign_for_cohort",
    "active_campaigns_for_cohorts",
    "campaign_family",
    "campaign_slug_in_registration_url",
    "hosting_family",
    "family_registration",
    "next_edition_campaign_for_cohort",
    "next_edition_campaigns_for_cohorts",
    "open_new_cohort",
    "stop_registration",
]

# CMP's own public registration path.  The host is deliberately unconstrained: what is
# read is the campaign slug the platform published, not the origin it published it on.
_CAMPAIGN_PATH = re.compile(
    r"^https?://[^/]+/register/(?P<slug>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)/?$"
)


def campaign_slug_in_registration_url(registration_url: str) -> str:
    """Return the campaign slug a CMP registration URL names, or an empty string."""

    if not registration_url:
        return ""
    match = _CAMPAIGN_PATH.match(registration_url.strip())
    if match is None:
        return ""
    return match.group("slug")


def _all_active_campaigns() -> list[RegistrationCampaign]:
    """Every active campaign with its current cohort and family, memoized per request."""

    from core.request_cache import current_memo, memoized
    from core.shared_public_cache import shared_public_value

    def _rows() -> list[RegistrationCampaign]:
        return list(
            RegistrationCampaign.objects.filter(is_active=True)
            .select_related("current_course", "current_course__course")
            .order_by("id")
        )

    def _load() -> list[RegistrationCampaign]:
        # The active campaigns are the same for every reader; a campaign or
        # cohort write bumps the shared generation and re-reads them.
        return shared_public_value("all-active-campaigns", _rows)

    if current_memo() is None:
        return _load()
    return memoized("courses.all_active_campaigns", _load)


def active_campaign_for_cohort(cohort: Cohort) -> RegistrationCampaign | None:
    """Return the active campaign promoting this exact edition, if there is one."""

    from core.request_cache import current_memo

    if current_memo() is not None:
        return next((c for c in _all_active_campaigns() if c.current_course_id == cohort.pk), None)

    return (
        RegistrationCampaign.objects.filter(current_course=cohort, is_active=True)
        .order_by("id")
        .first()
    )


def next_edition_campaign_for_cohort(cohort: Cohort) -> RegistrationCampaign | None:
    """Return the campaign this cohort's course registers through, for a closed edition.

    Only meaningful when no campaign promotes this edition: it is the waiting list for
    whatever runs next.  A campaign that *is* promoting this edition is returned by
    :func:`active_campaign_for_cohort` instead, so this never duplicates it.
    """

    slug = campaign_slug_in_registration_url(cohort.registration_url)
    if not slug:
        return None
    from core.request_cache import current_memo

    if current_memo() is not None:
        campaign = next((c for c in _all_active_campaigns() if c.slug == slug), None)
    else:
        campaign = RegistrationCampaign.objects.filter(slug=slug, is_active=True).first()
    if campaign is None or campaign.current_course_id == cohort.id:
        return None
    return campaign


def next_edition_campaigns_for_cohorts(
    cohorts: Iterable[Cohort],
) -> dict[int, RegistrationCampaign]:
    """:func:`next_edition_campaign_for_cohort` for many cohorts, in one query.

    Keyed by cohort id; a cohort with no next-edition campaign is absent.  A surface
    listing several finished editions (the member home) asks once rather than once
    per edition, and editions of one family share a campaign.
    """

    slugs_by_cohort: dict[int, tuple[Cohort, str]] = {}
    for cohort in cohorts:
        slug = campaign_slug_in_registration_url(cohort.registration_url)
        if slug:
            slugs_by_cohort[cohort.id] = (cohort, slug)
    if not slugs_by_cohort:
        return {}
    from core.request_cache import current_memo

    wanted_slugs = {slug for _, slug in slugs_by_cohort.values()}
    campaigns: dict[str, RegistrationCampaign] = {}
    if current_memo() is not None:
        for campaign in _all_active_campaigns():
            if campaign.slug in wanted_slugs:
                campaigns.setdefault(campaign.slug, campaign)
    else:
        for campaign in RegistrationCampaign.objects.filter(
            slug__in=wanted_slugs, is_active=True
        ).order_by("id"):
            campaigns.setdefault(campaign.slug, campaign)
    result: dict[int, RegistrationCampaign] = {}
    for cohort_id, (cohort, slug) in slugs_by_cohort.items():
        campaign = campaigns.get(slug)
        if campaign is not None and campaign.current_course_id != cohort.id:
            result[cohort_id] = campaign
    return result


@dataclass(frozen=True, slots=True)
class FamilyRegistration:
    """What a course family currently offers a visitor who wants to register.

    ``cohort`` is set only when a campaign is promoting that exact edition, which is the
    one case where naming an edition is honest.  A family whose editions have all closed
    keeps the campaign and drops the edition, so the page can say "the next edition"
    without naming a cohort that is over.  Both empty means offer nothing.
    """

    campaign: RegistrationCampaign | None = None
    cohort: Cohort | None = None

    def __bool__(self) -> bool:
        return self.campaign is not None


def active_campaigns_for_cohorts(cohorts: Iterable[Cohort]) -> list[RegistrationCampaign]:
    """Every active campaign bound to any of ``cohorts``, by either binding, in one query.

    The two bindings are the ones the module docstring names: a campaign promoting one
    of the cohorts now (``current_course``), or one a cohort's own ``registration_url``
    names.  A surface that lists many families reads them all here once and hands the
    result to :func:`family_registration`, rather than asking once per family.
    """

    cohort_ids: set[int] = set()
    slugs: set[str] = set()
    for cohort in cohorts:
        cohort_ids.add(cohort.id)
        slug = campaign_slug_in_registration_url(cohort.registration_url)
        if slug:
            slugs.add(slug)
    if not cohort_ids:
        return []
    from core.request_cache import current_memo

    if current_memo() is not None:
        return [
            c
            for c in _all_active_campaigns()
            if c.current_course_id in cohort_ids or c.slug in slugs
        ]
    return list(
        RegistrationCampaign.objects.filter(
            Q(current_course_id__in=cohort_ids) | Q(slug__in=slugs),
            is_active=True,
        )
        .select_related("current_course", "current_course__course")
        .order_by("id")
    )


def family_registration(
    family: Course,
    *,
    editions: Sequence[Cohort] | None = None,
    campaigns: Sequence[RegistrationCampaign] | None = None,
) -> FamilyRegistration:
    """Return the registration a course family offers, newest edition first.

    ``campaigns`` is the result of :func:`active_campaigns_for_cohorts` for a set of
    cohorts that includes this family's editions; a campaign bound to some other
    family's cohort is simply never looked up.  Without it the family's own campaigns
    are read here.
    """

    ordered_editions = (
        sorted(editions, key=lambda cohort: (cohort.year, cohort.id), reverse=True)
        if editions is not None
        else list(family.cohorts.filter(visible=True).order_by("-year", "-id"))
    )
    if not ordered_editions:
        return FamilyRegistration()
    slugs_by_cohort_id = {
        cohort.id: campaign_slug_in_registration_url(cohort.registration_url)
        for cohort in ordered_editions
    }
    if campaigns is None:
        campaigns = active_campaigns_for_cohorts(ordered_editions)
    active_by_course_id: dict[int, RegistrationCampaign] = {}
    active_by_slug: dict[str, RegistrationCampaign] = {}
    for campaign in campaigns:
        if campaign.current_course_id is not None:
            active_by_course_id.setdefault(campaign.current_course_id, campaign)
        active_by_slug.setdefault(campaign.slug, campaign)
    for cohort in ordered_editions:
        campaign = active_by_course_id.get(cohort.id)
        if campaign is not None:
            return FamilyRegistration(campaign=campaign, cohort=cohort)
    for cohort in ordered_editions:
        slug = slugs_by_cohort_id[cohort.id]
        if not slug:
            continue
        campaign = active_by_slug.get(slug)
        if campaign is not None and campaign.current_course_id != cohort.id:
            return FamilyRegistration(campaign=campaign)
    return FamilyRegistration()


def hosting_family(campaign: RegistrationCampaign) -> Course | None:
    """The visible course family whose page hosts this campaign's registration.

    Registration lives on ``/courses/<family>`` (owner decision 2026-12-06).
    A campaign reaches its family through the cohort it promotes, a cohort
    whose ``registration_url`` names it, or -- for a campaign promoting nothing
    yet -- a family with the same slug; the family counts only when its page
    actually offers this campaign (:func:`family_registration`).  ``None``
    keeps the standalone campaign page.

    Memoized per request: a registration POST resolves its page path and the
    course page renders the same campaign several times, and the lookup fans
    out to one ``LIKE`` scan plus one read per candidate family.
    """

    from core.request_cache import current_memo, memoized

    if current_memo() is None:
        return _hosting_family_uncached(campaign)
    return memoized(
        f"courses.hosting_family:{campaign.pk}", lambda: _hosting_family_uncached(campaign)
    )


def _hosting_family_uncached(campaign: RegistrationCampaign) -> Course | None:

    from django.conf import settings

    if not getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
        return None

    def candidates() -> Iterable[Course]:
        # Try the promoted family before scanning indirect URL bindings.
        if campaign.current_course_id is not None:
            yield campaign.current_course.course
        for cohort in (
            Cohort.objects.filter(registration_url__contains=f"/register/{campaign.slug}")
            .select_related("course")
            .only("course")
        ):
            yield cohort.course
        same_slug = Course.objects.filter(slug=campaign.slug).first()
        if same_slug is not None:
            yield same_slug

    seen: set[int] = set()
    for family in candidates():
        if family is None or family.pk in seen or not family.visible:
            continue
        seen.add(family.pk)
        # Only the binding and edition order matter here. A full cohort
        # includes large descriptions that the redirect never displays.
        editions = list(
            family.cohorts.filter(visible=True).only("year", "registration_url", "course_id")
        )
        offered = family_registration(family, editions=editions).campaign
        if offered is not None and offered.pk == campaign.pk:
            return family
    return None


class RegistrationCampaignStateError(ValueError):
    """The campaign's ``current_course`` state does not allow this transition.

    A campaign is either promoting one cohort (``current_course`` set) or
    promoting nothing while it waits for the next edition ("future/none",
    ``current_course`` is ``None``).  Both write operations below fail closed
    rather than silently clobbering whichever state the campaign is actually
    in.
    """


def _campaign_write_context(
    context: ServiceContext | None,
    *,
    actor_ref: str,
    actor_id: object | None,
) -> AuditWriteContext:
    validate_actor_ref(actor_ref)
    service_context = context or ServiceContext.from_current(actor_ref=actor_ref)
    return AuditWriteContext.from_service_context(
        service_context,
        actor_id=actor_id,
    )


def stop_registration(
    campaign: RegistrationCampaign,
    *,
    actor_ref: str,
    actor_id: object | None = None,
    context: ServiceContext | None = None,
    using: str = "default",
) -> RegistrationCampaign:
    """Close registration for the cohort ``campaign`` currently promotes.

    Sets ``current_course`` to ``None`` -- the campaign's "future/none" state,
    from which :func:`open_new_cohort` can later open the next edition.  Fails
    closed when the campaign has nothing open to stop, rather than treating a
    repeated click as a harmless no-op.
    """

    audit_context = _campaign_write_context(context, actor_ref=actor_ref, actor_id=actor_id)
    with transaction.atomic(using=using):
        locked = RegistrationCampaign.objects.using(using).get(pk=campaign.pk)
        previous_cohort = locked.current_course
        if previous_cohort is None:
            raise RegistrationCampaignStateError(
                "This campaign has no open cohort to stop registration for."
            )
        locked.current_course = None
        locked.save(using=using, update_fields=("current_course", "updated_at"))
        record_audit_event(
            action="courses.registration_campaign.registration_stopped",
            target_type="courses.registration_campaign",
            target_label=locked.slug,
            outcome=AuditEvent.Outcome.SUCCEEDED,
            context=audit_context,
            changes={
                "current_course_id": {"before": previous_cohort.pk, "after": None},
            },
            metadata={
                "campaign_id": locked.pk,
                "previous_cohort_slug": previous_cohort.slug,
            },
            using=using,
        )
        return locked


def open_new_cohort(
    campaign: RegistrationCampaign,
    cohort: Cohort,
    *,
    actor_ref: str,
    actor_id: object | None = None,
    context: ServiceContext | None = None,
    using: str = "default",
) -> RegistrationCampaign:
    """Open registration for ``cohort`` through ``campaign``.

    Only valid while the campaign is in the "future/none" state.  A campaign
    that is still promoting a cohort must be stopped first via
    :func:`stop_registration` -- this never silently repoints an open
    campaign out from under whoever is currently registering.  Saving the
    campaign attaches its "next cohort" registrations and queues their
    rollover (``RegistrationCampaign.save``, ``courses.services.self_paced``).
    """

    if not isinstance(cohort, Cohort) or cohort.pk is None:
        raise RegistrationCampaignStateError("Choose an existing cohort to open registration for.")

    audit_context = _campaign_write_context(context, actor_ref=actor_ref, actor_id=actor_id)
    with transaction.atomic(using=using):
        locked = RegistrationCampaign.objects.using(using).get(pk=campaign.pk)
        if locked.current_course_id is not None:
            raise RegistrationCampaignStateError(
                "Stop registration for the current cohort before opening a new one."
            )
        locked.current_course = cohort
        locked.save(using=using, update_fields=("current_course", "updated_at"))
        record_audit_event(
            action="courses.registration_campaign.cohort_opened",
            target_type="courses.registration_campaign",
            target_label=locked.slug,
            outcome=AuditEvent.Outcome.SUCCEEDED,
            context=audit_context,
            changes={
                "current_course_id": {"before": None, "after": cohort.pk},
            },
            metadata={
                "campaign_id": locked.pk,
                "cohort_slug": cohort.slug,
            },
            using=using,
        )
        return locked


def campaign_family(campaign: RegistrationCampaign) -> Course | None:
    """The course family a campaign registers for, through the bindings above.

    The cohort it promotes, else a cohort whose ``registration_url`` names it,
    else the family that shares its slug.  ``None`` for a campaign that is no
    family's (a verification campaign).
    """

    promoted = campaign.current_course if campaign.current_course_id is not None else None
    if promoted is not None and promoted.course_id is not None:
        return promoted.course
    for cohort in Cohort.objects.filter(
        course__isnull=False, registration_url__contains=f"/register/{campaign.slug}"
    ):
        if campaign_slug_in_registration_url(cohort.registration_url) == campaign.slug:
            return cohort.course
    return Course.objects.filter(slug=campaign.slug).first()
