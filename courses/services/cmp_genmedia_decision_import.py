"""Carry decisions CMP already made and announced onto pending GenMedia rows.

Until 2026-12-09 a legacy cron decided GenMedia applications in CMP's store
(courses.datatalks.club) and CMP emailed each applicant its decision, while the
same applications sat pending on this site.  Deciding them here through
``review_registration`` would email those applicants a second time, so this
importer records CMP's decision on the site row without any notification.

Rules:

* **Same application only.**  A site row matches a CMP row by normalized email
  and the same creation day (UTC).  A site row created on another day is a new
  application on this site and stays pending for the nightly decisions
  (``courses.genmedia_approval``), which notify through the standard path.
* **Pending site rows only, decided CMP rows only.**  A site decision is never
  overwritten; a CMP row that is still pending carries nothing.
* **No notification.**  CMP already sent it.  An approval still queues the
  cohort signup events, which the site owes every approved signup.
* **Idempotent; dry-run by default.**  A second ``apply`` records nothing.

The summary carries counts and registration ids only, never an email.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from django.db import transaction

from courses.genmedia_policy import CAMPAIGN_SLUG, excluded_reason
from courses.models.cohort import CourseRegistration, RegistrationCampaign

DECIDED = {
    "approved": CourseRegistration.Status.APPROVED,
    "rejected": CourseRegistration.Status.REJECTED,
}


class CmpGenmediaDecisionImportError(RuntimeError):
    pass


@dataclass
class CmpGenmediaDecisionImportResult:
    applied: bool
    site_pending: int = 0
    cmp_absent: int = 0
    cmp_pending: int = 0
    site_newer_application: int = 0
    recorded_approved: int = 0
    recorded_rejected: int = 0
    policy_disagreements: int = 0
    registration_ids: list[int] = field(default_factory=list)

    def summary(self) -> dict:
        return dict(self.__dict__)


def _normalize(email) -> str:
    return str(email or "").strip().lower()


def _creation_day(value) -> str:
    text = str(value or "")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return text[:10]


def load_cmp_rows(source: Path) -> dict[str, list[dict]]:
    """CMP registrations (the staff API's ``registrations`` rows) by normalized email."""

    try:
        payload = json.loads(Path(source).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CmpGenmediaDecisionImportError(f"unreadable CMP export: {error}") from error
    rows = payload.get("registrations") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        raise CmpGenmediaDecisionImportError("CMP export must be a list of registrations")
    by_email: dict[str, list[dict]] = {}
    for row in rows:
        by_email.setdefault(_normalize(row.get("email")), []).append(row)
    return by_email


def import_cmp_genmedia_decisions(source: Path, *, apply: bool = False):
    from event_registrants.signup_events import queue_signup_events

    cmp_rows = load_cmp_rows(source)
    result = CmpGenmediaDecisionImportResult(applied=apply)
    campaign = RegistrationCampaign.objects.filter(slug=CAMPAIGN_SLUG).first()
    if campaign is None:
        raise CmpGenmediaDecisionImportError(f"campaign {CAMPAIGN_SLUG!r} is missing")
    pending = CourseRegistration.objects.filter(
        campaign=campaign,
        course_id=campaign.current_course_id,
        status=CourseRegistration.Status.PENDING,
    ).order_by("created_at", "pk")
    for site in pending:
        result.site_pending += 1
        candidates = cmp_rows.get(site.email_normalized, [])
        if not candidates:
            result.cmp_absent += 1
            continue
        site_day = site.created_at.date().isoformat()
        same = [row for row in candidates if _creation_day(row.get("created_at")) == site_day]
        if not same:
            result.site_newer_application += 1
            continue
        decisions = {
            DECIDED[str(row.get("status"))] for row in same if row.get("status") in DECIDED
        }
        if len(decisions) != 1:
            result.cmp_pending += 1
            continue
        decision = decisions.pop()
        restricted = bool(excluded_reason(site))
        if restricted != (decision == CourseRegistration.Status.REJECTED):
            result.policy_disagreements += 1
        if decision == CourseRegistration.Status.APPROVED:
            result.recorded_approved += 1
        else:
            result.recorded_rejected += 1
        result.registration_ids.append(site.pk)
        if not apply:
            continue
        with transaction.atomic():
            locked = (
                CourseRegistration.objects.select_for_update()
                .filter(pk=site.pk, status=CourseRegistration.Status.PENDING)
                .first()
            )
            if locked is None:
                continue
            locked.status = decision
            locked.save(update_fields=["status", "updated_at"])
            if decision == CourseRegistration.Status.APPROVED:
                queue_signup_events(locked, stage="approved")
    return result
