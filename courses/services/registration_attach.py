"""Attach a campaign's unlinked registrations to the cohort it now promotes.

A registration campaign keeps taking sign-ups between editions.  While it
promotes no cohort (``current_course`` is ``None``), each new
``CourseRegistration`` is saved with ``course = None``: the person registered
for "the next edition", which does not exist yet.  When the next cohort is
opened -- the campaign's ``current_course`` is pointed at it -- those waiting
registrations belong to that cohort.  This module moves them there.

The behaviour is ported from the course management platform (CMP), where it
is the staff registration reassignment of
``courses/registration_course_reassignment.py`` (commits ``38f2c11`` and
``4bbbd01``, 2026-12-04) -- the run that moved all of DE Zoomcamp's waiting
registrations onto ``de-zoomcamp-2027`` there.  The parts carried over:

* Rows are written with batched queryset ``update`` calls of
  :data:`DB_UPDATE_BATCH_SIZE` ids each, never ``CourseRegistration.save`` --
  so no confirmation email, application notification or contact job is
  queued, and identity, consent, confirmation and status stay untouched.
  A batch of ids keeps every statement bounded however large the waiting
  list is (CMP's speed fix: one statement per 500 rows instead of one save
  per row).
* The rows to move are locked first, so a registration arriving during the
  run is either attached in it or saved straight onto the new cohort.
* A dry run reports the same counts without writing.

What is not carried over is CMP's Relay list reconciliation (``9083afe``
batched those removals).  This site does not keep per-cohort Relay recipient
lists for registrations -- its contact sync pushes tags once, at
registration time, and imported or attached rows never enqueue it -- so there
is no list membership to move.

Only rows with no cohort are touched: a registration already tied to a
cohort (an earlier edition, or this one) is never moved, so the operation is
idempotent and a second run attaches nothing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

from django.db import transaction
from django.db.models import Case, F, Value, When
from django.utils import timezone

from courses.models.cohort import Cohort, CourseRegistration, RegistrationCampaign

__all__ = [
    "DB_UPDATE_BATCH_SIZE",
    "RegistrationAttachResult",
    "attach_unlinked_registrations",
]

DB_UPDATE_BATCH_SIZE = 500


@dataclass(frozen=True, slots=True)
class RegistrationAttachResult:
    applied: bool
    campaign: str
    cohort: str
    campaign_total: int
    unlinked_before: int
    attached: int
    cohort_count_before: int
    cohort_count_after: int

    def as_dict(self) -> dict:
        return asdict(self)


def attach_unlinked_registrations(
    campaign: RegistrationCampaign,
    cohort: Cohort,
    *,
    apply: bool,
    using: str = "default",
) -> RegistrationAttachResult:
    """Tie every registration of ``campaign`` that has no cohort to ``cohort``.

    Aggregate counts only are returned -- never a registration's identity.
    """

    campaign_rows = CourseRegistration.objects.using(using).filter(campaign_id=campaign.pk)
    campaign_total = campaign_rows.count()
    cohort_count_before = campaign_rows.filter(course_id=cohort.pk).count()
    # A learner who unticked "enroll me in the next cohort" (or chose "Stay
    # self-paced") keeps waiting with no cohort (courses.services.self_paced).
    unlinked = campaign_rows.filter(course__isnull=True, rollover=True)

    if not apply:
        unlinked_count = unlinked.count()
        return RegistrationAttachResult(
            applied=False,
            campaign=campaign.slug,
            cohort=cohort.slug,
            campaign_total=campaign_total,
            unlinked_before=unlinked_count,
            attached=0,
            cohort_count_before=cohort_count_before,
            cohort_count_after=cohort_count_before,
        )

    now = timezone.now()
    with transaction.atomic(using=using):
        ids = list(unlinked.select_for_update().order_by("pk").values_list("pk", flat=True))
        attached = 0
        owners: list[tuple[int | None, str]] = []
        for start in range(0, len(ids), DB_UPDATE_BATCH_SIZE):
            batch = ids[start : start + DB_UPDATE_BATCH_SIZE]
            rows = CourseRegistration.objects.using(using).filter(pk__in=batch, course__isnull=True)
            # A confirmed row is rolled over: the self-paced rollover job
            # enrolls it and sends "the cohort is announced" (only these).
            owners.extend(rows.values_list("user_id", "email_normalized"))
            attached += rows.update(
                course_id=cohort.pk,
                rolled_over_at=Case(
                    When(email_confirmed=True, then=Value(now)),
                    default=F("rolled_over_at"),
                ),
            )
        if owners:
            # A queryset ``update()`` sends no signal: bump the attached
            # learners (the same transaction also retires the member home).
            from courses.services.learner_state import bump_learner_state

            bump_learner_state(
                user_ids=[user_id for user_id, _ in owners],
                emails=[email for _, email in owners],
            )
        cohort_count_after = campaign_rows.filter(course_id=cohort.pk).count()

    return RegistrationAttachResult(
        applied=True,
        campaign=campaign.slug,
        cohort=cohort.slug,
        campaign_total=campaign_total,
        unlinked_before=len(ids),
        attached=attached,
        cohort_count_before=cohort_count_before,
        cohort_count_after=cohort_count_after,
    )
