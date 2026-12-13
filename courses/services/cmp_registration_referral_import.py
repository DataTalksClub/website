"""Carry CMP's registration referrals onto the website's ``referred_by``.

CMP records who brought a registration in ``courses_courseregistration
.referred_by_id``: an invite-link referral points at the inviter's registration
on the *same* campaign (the GenMedia referral program), and a cross-sell
referral at the registration on *another* campaign whose success page
suggested this one.  The learner-history import copies registrations but never
this link (it looked for a ``referred_by`` column; the export's column is
``referred_by_id``, and a self-reference cannot be resolved inside one bulk
insert anyway), so every website registration arrived with ``referred_by``
empty.  This reconciler fills it in.

Rules:

* **Natural keys only.**  Both ends resolve through the registration's unique
  pair, campaign slug plus normalized email -- the same key the learner-history
  import writes with.  CMP row ids never cross over.  A pair the website does
  not hold is counted and skipped.
* **Fill blanks only.**  A website ``referred_by`` that is already set (an
  invite or cross-sell recorded on this site) is never overwritten.
* **Never a self-referral.**  A link that would point a registration at itself
  is skipped.
* **Idempotent; dry-run by default.**  A second ``apply`` updates nothing.  The
  source is opened read-only and immutable.

The summary carries counts only, never an email or an id.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from django.db import transaction

from courses.models.cohort import CourseRegistration


class CmpRegistrationReferralImportError(RuntimeError):
    pass


@dataclass
class CmpRegistrationReferralImportResult:
    applied: bool
    source_referrals: int = 0
    source_invite_referrals: int = 0
    source_cross_sell_referrals: int = 0
    invitee_missing: int = 0
    referrer_missing: int = 0
    self_referrals: int = 0
    already_set: int = 0
    already_set_differently: int = 0
    invite_referrals_set: int = 0
    cross_sell_referrals_set: int = 0

    def summary(self) -> dict:
        return dict(self.__dict__)


def _connect(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise CmpRegistrationReferralImportError("source-missing")
    for suffix in ("-wal", "-shm", "-journal"):
        if Path(f"{path}{suffix}").exists():
            raise CmpRegistrationReferralImportError("source-not-standalone")
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


Key = tuple[str, str]


def _read_source(path: Path) -> list[tuple[Key, Key]]:
    """Each CMP referral as (invitee key, referrer key), keyed by campaign slug + email."""

    connection = _connect(path)
    try:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(courses_courseregistration)")
        }
        if "referred_by_id" not in columns:
            raise CmpRegistrationReferralImportError("source-has-no-referrals")
        rows = connection.execute(
            """
            SELECT invitee_campaign.slug AS invitee_campaign,
                   invitee.email AS invitee_email,
                   referrer_campaign.slug AS referrer_campaign,
                   referrer.email AS referrer_email
            FROM courses_courseregistration AS invitee
            JOIN courses_courseregistration AS referrer ON referrer.id = invitee.referred_by_id
            JOIN courses_registrationcampaign AS invitee_campaign
              ON invitee_campaign.id = invitee.campaign_id
            JOIN courses_registrationcampaign AS referrer_campaign
              ON referrer_campaign.id = referrer.campaign_id
            WHERE invitee.referred_by_id IS NOT NULL
            ORDER BY invitee.id
            """
        )
        return [
            (
                (row["invitee_campaign"], (row["invitee_email"] or "").strip().lower()),
                (row["referrer_campaign"], (row["referrer_email"] or "").strip().lower()),
            )
            for row in rows
        ]
    finally:
        connection.close()


def import_cmp_registration_referrals(
    path: Path, *, apply: bool = False
) -> CmpRegistrationReferralImportResult:
    referrals = _read_source(Path(path))
    result = CmpRegistrationReferralImportResult(applied=apply, source_referrals=len(referrals))
    campaigns = {campaign for pair in referrals for campaign, _email in pair}

    with transaction.atomic():
        site = {
            (slug, email): (pk, referred_by_id)
            for pk, slug, email, referred_by_id in CourseRegistration.objects.filter(
                campaign__slug__in=campaigns
            ).values_list("pk", "campaign__slug", "email_normalized", "referred_by_id")
        }
        updates: dict[int, int] = {}
        for invitee_key, referrer_key in referrals:
            same_campaign = invitee_key[0] == referrer_key[0]
            if same_campaign:
                result.source_invite_referrals += 1
            else:
                result.source_cross_sell_referrals += 1
            invitee = site.get(invitee_key)
            if invitee is None:
                result.invitee_missing += 1
                continue
            referrer = site.get(referrer_key)
            if referrer is None:
                result.referrer_missing += 1
                continue
            invitee_pk, current_referrer = invitee
            referrer_pk = referrer[0]
            if invitee_pk == referrer_pk:
                result.self_referrals += 1
                continue
            if current_referrer is not None:
                if current_referrer == referrer_pk:
                    result.already_set += 1
                else:
                    result.already_set_differently += 1
                continue
            updates[invitee_pk] = referrer_pk
            if same_campaign:
                result.invite_referrals_set += 1
            else:
                result.cross_sell_referrals_set += 1
        if apply:
            rows = [
                CourseRegistration(pk=invitee_pk, referred_by_id=referrer_pk)
                for invitee_pk, referrer_pk in updates.items()
            ]
            # bulk_update writes only referred_by, so updated_at keeps CMP's time.
            CourseRegistration.objects.bulk_update(rows, ["referred_by"], batch_size=500)
            if updates:
                # No signal: bump the referred learners, their emails and the
                # inviters whose invite pages name them.
                from courses.services.learner_state import bump_learner_state

                touched = list(
                    CourseRegistration.objects.filter(pk__in=list(updates)).values_list(
                        "user_id", "email_normalized", "referred_by__user_id"
                    )
                )
                bump_learner_state(
                    user_ids=[uid for uid, _, inviter in touched for uid in (uid, inviter)],
                    emails=[email for _, email, _ in touched],
                )
        else:
            transaction.set_rollback(True)
    return result
