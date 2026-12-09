"""Staff services behind ``dtc courses self-paced show|open``.

Owner rule 2026-12-09: course data is changed through the dtc CLI.  "Start
self-paced" (``courses.services.self_paced``) needs two things on a family:
an open self-paced cohort to enroll learners in, and a registration campaign
whose form the family page shows.  :func:`open_self_paced` provides both and
is idempotent:

* the family's self-paced cohort (``delivery_mode=self_paced``, identifier
  ``self-paced``) is created when missing, or made visible and unfinished;
  it follows the family's shared curriculum, with one placement per published
  module.  Its ``year`` is display-only but unique per family: below every
  live edition (``BETWEEN``: the family still runs live cohorts) or, with
  ``self_paced_only``, above them (``SELF_PACED_ONLY``: MLOps Zoomcamp);
* when no campaign offers the family a registration, a campaign with the
  family's slug is created (promoting no cohort, the "next cohort" state) and
  bound to the family through the self-paced cohort's ``registration_url``.

Production AI Agents for Generative Media is refused (owner: "don't change
anything there").
"""

from __future__ import annotations

from typing import Any

from django.db import transaction
from django.db.models import Max

from courses.genmedia_policy import CAMPAIGN_SLUG as GENMEDIA_SLUG
from courses.models import CohortSharedModule, SharedCurriculum, SharedModule
from courses.models.cohort import (
    Cohort,
    Course,
    CurriculumFormat,
    DeliveryMode,
    RegistrationCampaign,
)

SELF_PACED_IDENTIFIER = "self-paced"
CAMPAIGN_URL = "https://courses.datatalks.club/register/{slug}/"
EXCLUDED_FAMILIES = frozenset({GENMEDIA_SLUG})


class SelfPacedAdminError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _family(slug: str) -> Course:
    family = Course.objects.filter(slug=slug).first()
    if family is None:
        raise SelfPacedAdminError(404, "unknown_course", "Course was not found.")
    if family.slug in EXCLUDED_FAMILIES:
        raise SelfPacedAdminError(
            409, "excluded_course", "This course is not changed by the self-paced command."
        )
    return family


def _self_paced_cohort(family: Course) -> Cohort | None:
    return (
        Cohort.objects.filter(course=family, delivery_mode=DeliveryMode.SELF_PACED)
        .order_by("-year", "-id")
        .first()
    )


def _campaign(family: Course) -> RegistrationCampaign | None:
    from courses.services.registration_campaigns import family_registration

    return family_registration(family).campaign


def _serialize(family: Course, *, changes: list[str] | None = None) -> dict[str, Any]:
    from courses.services.self_paced import family_is_self_paced_only

    cohort = _self_paced_cohort(family)
    campaign = _campaign(family)
    placements = (
        CohortSharedModule.objects.filter(cohort=cohort).count() if cohort is not None else 0
    )
    return {
        "course": family.slug,
        "course_title": family.title,
        "self_paced_cohort": (
            {
                "identifier": cohort.identifier,
                "slug": cohort.slug,
                "year": cohort.year,
                "visible": cohort.visible,
                "finished": cohort.finished,
                "curriculum_format": cohort.curriculum_format,
                "module_placements": placements,
            }
            if cohort is not None
            else None
        ),
        "campaign": (
            {
                "slug": campaign.slug,
                "is_active": campaign.is_active,
                "promotes_cohort": campaign.current_course_id is not None,
            }
            if campaign is not None
            else None
        ),
        "self_paced_only": family_is_self_paced_only(family),
        "changes": changes or [],
    }


def read_self_paced(
    payload: dict[str, Any], *, course_slug: str, context: Any = None
) -> dict[str, Any]:
    return _serialize(_family(course_slug))


def _flag(payload: dict[str, Any], name: str) -> bool:
    value = payload.get(name, False)
    if isinstance(value, str):
        value = value.strip().lower() in {"1", "true", "on", "yes"}
    if not isinstance(value, bool):
        raise SelfPacedAdminError(400, "invalid_self_paced", f"{name} must be true or false.")
    return value


def _display_year(family: Course, *, above: bool) -> int:
    years = set(Cohort.objects.filter(course=family).values_list("year", flat=True))
    if not years:
        from django.utils import timezone

        return timezone.localdate().year
    year = max(years) + 1 if above else min(years) - 1
    while year in years:
        year += 1 if above else -1
    return year


def _create_cohort(family: Course, *, self_paced_only: bool) -> Cohort:
    from courses.services.curriculum_import import derived_cohort_description

    slug = f"{family.slug}-{SELF_PACED_IDENTIFIER}"
    if Cohort.objects.filter(course=family, identifier=SELF_PACED_IDENTIFIER).exists():
        raise SelfPacedAdminError(
            409, "identifier_taken", "A live cohort already uses the identifier self-paced."
        )
    if Cohort.objects.filter(slug=slug).exists():
        raise SelfPacedAdminError(409, "slug_taken", f"The cohort slug {slug} is taken.")
    curriculum = SharedCurriculum.objects.filter(course=family).first()
    cohort = Cohort(
        course=family,
        slug=slug,
        identifier=SELF_PACED_IDENTIFIER,
        year=_display_year(family, above=self_paced_only),
        title=f"{family.title} (self-paced)",
        description=derived_cohort_description(
            course_title=family.title, identifier=SELF_PACED_IDENTIFIER, self_paced=True
        ),
        delivery_mode=DeliveryMode.SELF_PACED,
        curriculum_format=(
            CurriculumFormat.SHARED if curriculum is not None else CurriculumFormat.LEGACY
        ),
        shared_curriculum=curriculum,
        visible=True,
        finished=False,
    )
    cohort.full_clean()
    cohort.save()
    return cohort


def _place_modules(cohort: Cohort) -> int:
    """One placement per published module of the shared curriculum; returns how many added."""

    if cohort.curriculum_format != CurriculumFormat.SHARED or cohort.shared_curriculum_id is None:
        return 0
    placed = set(
        CohortSharedModule.objects.filter(cohort=cohort).values_list("shared_module_id", flat=True)
    )
    position = (
        CohortSharedModule.objects.filter(cohort=cohort).aggregate(top=Max("position"))["top"] or 0
    )
    added = 0
    for module in SharedModule.objects.filter(
        curriculum_id=cohort.shared_curriculum_id, published=True, retired_at__isnull=True
    ).order_by("position", "id"):
        if module.pk in placed:
            continue
        position += 1
        CohortSharedModule.objects.create(cohort=cohort, shared_module=module, position=position)
        added += 1
    return added


def _ensure_campaign(family: Course, cohort: Cohort, changes: list[str]) -> None:
    campaign = _campaign(family)
    if campaign is not None:
        if campaign.slug in EXCLUDED_FAMILIES:
            raise SelfPacedAdminError(
                409, "excluded_course", "This campaign is not changed by the self-paced command."
            )
        return
    campaign = RegistrationCampaign.objects.filter(slug=family.slug).first()
    if campaign is None:
        campaign = RegistrationCampaign.objects.create(
            slug=family.slug, title=family.title, current_course=None, is_active=True
        )
        changes.append("campaign_created")
    elif not campaign.is_active:
        campaign.is_active = True
        campaign.save(update_fields=["is_active", "updated_at"])
        changes.append("campaign_activated")
    url = CAMPAIGN_URL.format(slug=campaign.slug)
    if cohort.registration_url != url:
        cohort.registration_url = url
        cohort.save(update_fields=["registration_url"])
        changes.append("campaign_bound")


def open_self_paced(
    payload: dict[str, Any], *, course_slug: str, context: Any = None
) -> dict[str, Any]:
    if not isinstance(payload, dict) or not set(payload) <= {"self_paced_only"}:
        raise SelfPacedAdminError(
            400, "invalid_self_paced", 'The body is {} or {"self_paced_only": true}.'
        )
    self_paced_only = _flag(payload, "self_paced_only")
    family = _family(course_slug)
    changes: list[str] = []
    with transaction.atomic():
        cohort = _self_paced_cohort(family)
        if cohort is None:
            cohort = _create_cohort(family, self_paced_only=self_paced_only)
            changes.append("cohort_created")
        else:
            fields = []
            if not cohort.visible:
                cohort.visible = True
                fields.append("visible")
            if cohort.finished:
                cohort.finished = False
                fields.append("finished")
            if fields:
                cohort.save(update_fields=fields)
                changes.append("cohort_reopened")
        added = _place_modules(cohort)
        if added:
            changes.append(f"modules_placed:{added}")
        _ensure_campaign(family, cohort, changes)
    return _serialize(family, changes=changes)
