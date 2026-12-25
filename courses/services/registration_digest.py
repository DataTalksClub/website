"""The daily operator digest of new course registrations.

Mirror of CMP's ``registration-digest-operator`` (``send_registration_digest``),
which this replaces now that registrations happen on this site: a new
registration emails the operators nothing; once per Europe/Berlin day, from
09:00 local time, the scheduled ``courses.registration-digest`` job sends each
operator one counts-only email of the registrations that arrived since the
previous digest, grouped by course, with confirmed and unconfirmed counts.
Open campaigns and application campaigns alike are counted; an application
campaign also shows how many applications wait for review in total and its
review link. Overdue applications are flagged even when nobody signed up.
One ``RegistrationDigest`` row per day plus per-day,
per-recipient idempotency keys make re-runs send nothing new.

Who counts, without naming anyone (the email carries counts only):

* **confirmed**: a ``CourseRegistration`` created in the window whose address
  is confirmed (a new visitor's confirm click creates it confirmed; a member's
  registration is confirmed by its emailed link);
* **unconfirmed**: a member's registration still waiting for its link, plus a
  new visitor's unconfirmed course sign-up (an onboarding ``PendingIntent``
  with ``action="course"`` or a legacy ``PendingCourseRegistration``) still
  waiting for its first click -- one per course and address however often the
  form was re-sent, and never for an address that already holds a registration
  there.

A visitor counted as unconfirmed is not counted again when a later click turns
the pending sign-up into a registration (the digest rows remember which pending
rows and onboarding intents they counted), so each person is counted once, on
the day they first signed up, like CMP's "created in the last 24 hours, current
state" rule.

Transport is the durable package mail path (``community_base.mail.send`` ->
Relay), so every send is replay-safe by its idempotency key and Relay failures
stay loud.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from courses.models import RegistrationCampaign
    from onboarding.models import PendingIntent

from django.db import IntegrityError, transaction
from django.db.models import Count, Min, Q
from django.utils import timezone
from django.utils.dateformat import format as format_date

from course_management.mail_payloads import registration_confirmation_course_context
from course_management.package_mail import (
    PURPOSE_REGISTRATION_DIGEST_OPERATOR,
    mail_idempotency_key,
    send_package_mail,
)
from courses.genmedia_policy import CAMPAIGN_SLUG as GENMEDIA_CAMPAIGN_SLUG
from courses.services.application_notifications import (
    application_review_url,
    operator_recipients,
    recipient_name,
    validate_operator_recipients,
)

logger = logging.getLogger(__name__)

#: The digest goes out once per Europe/Berlin day from 09:00 local time, the
#: CMP ``registration-digest-operator`` cadence.
DIGEST_TIMEZONE = ZoneInfo("Europe/Berlin")
DIGEST_SEND_HOUR = 9
APPLICATION_OVERDUE_DAYS = 2
#: The first digest (no earlier row) looks back one day, like CMP's window.
DIGEST_FIRST_WINDOW = timedelta(hours=24)
#: Each window starts this much before the previous one ended, so a
#: registration whose transaction committed just after the previous digest
#: read the table is still picked up; the previous digest's ids keep the
#: overlap from counting anything twice.
DIGEST_WINDOW_OVERLAP = timedelta(minutes=30)
#: How far back the "already counted as unconfirmed" memory reaches: a
#: pending row expires after seven days (``registration_flow.PENDING_TTL``),
#: so a confirm click can never come later than this.
PENDING_MEMORY = timedelta(days=9)
#: An onboarding ``PendingIntent`` can be resent until ``PURGE_AFTER`` (30 days),
#: so we remember counted intent ids slightly longer than that.
INTENT_MEMORY = timedelta(days=32)


@dataclass(frozen=True)
class PendingIntentSignup:
    """An unconfirmed onboarding course intent paired with its campaign."""

    intent: PendingIntent
    campaign: RegistrationCampaign


@dataclass
class DigestCollection:
    """What one digest window counts: registrations and waiting sign-ups."""

    registrations: list = field(default_factory=list)
    pending: list = field(default_factory=list)
    intents: list = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.registrations) + len(self.pending) + len(self.intents)

    @property
    def confirmed(self) -> int:
        return sum(1 for registration in self.registrations if registration.email_confirmed)

    @property
    def unconfirmed(self) -> int:
        return self.total - self.confirmed


def digest_day(now=None):
    return timezone.localtime(now or timezone.now(), DIGEST_TIMEZONE).date()


def digest_due(now=None) -> bool:
    """True from 09:00 Berlin until today's digest is recorded (sent or skipped)."""

    from courses.models import RegistrationDigest

    local = timezone.localtime(now or timezone.now(), DIGEST_TIMEZONE)
    if local.hour < DIGEST_SEND_HOUR:
        return False
    return not RegistrationDigest.objects.filter(date=local.date()).exists()


def digest_window(now):
    """``(start, end, registration_ids, pending_ids, intent_ids)`` at ``now``.

    The counted ids are those of the previous digest, whose window the new
    one overlaps.
    """

    from courses.models import RegistrationDigest

    previous = (
        RegistrationDigest.objects.filter(window_end__lte=now).order_by("-window_end").first()
    )
    if previous is None:
        return now - DIGEST_FIRST_WINDOW, now, set(), set(), set()
    return (
        previous.window_end - DIGEST_WINDOW_OVERLAP,
        now,
        set(previous.registration_ids or []),
        set(previous.pending_ids or []),
        set(previous.intent_ids or []),
    )


def counted_pending_ids(now) -> set[int]:
    """Pending sign-ups an earlier digest already counted as unconfirmed."""

    from courses.models import RegistrationDigest

    counted: set[int] = set()
    for ids in RegistrationDigest.objects.filter(
        window_end__gte=now - PENDING_MEMORY, window_end__lte=now
    ).values_list("pending_ids", flat=True):
        counted.update(ids or [])
    return counted


def counted_intent_ids(now) -> set[int]:
    """Onboarding course intents an earlier digest already counted as unconfirmed."""

    from courses.models import RegistrationDigest

    counted: set[int] = set()
    for ids in RegistrationDigest.objects.filter(
        window_end__gte=now - INTENT_MEMORY, window_end__lte=now
    ).values_list("intent_ids", flat=True):
        counted.update(ids or [])
    return counted


def collect_new_registrations(
    start,
    end,
    exclude_registration_ids=(),
    exclude_pending_ids=(),
    counted_pending=(),
    exclude_intent_ids=(),
    counted_intents=(),
) -> DigestCollection:
    """Registrations and still-unconfirmed sign-ups that arrived in ``[start, end)``."""

    from courses.models import CourseRegistration, PendingCourseRegistration, RegistrationCampaign
    from onboarding.handlers.course import CAMPAIGN_KEY, CourseHandler
    from onboarding.models import PendingIntent

    registrations = list(
        CourseRegistration.objects.filter(created_at__gte=start, created_at__lt=end)
        .exclude(pk__in=list(exclude_registration_ids))
        .select_related("campaign", "course", "campaign__current_course")
        .order_by("created_at", "pk")
    )
    if counted_pending and registrations:
        # A confirm click turned an already-counted sign-up into this
        # registration: the person was counted on the day they signed up.
        completed = set(
            PendingCourseRegistration.objects.filter(
                pk__in=list(counted_pending),
                registration_id__in=[registration.pk for registration in registrations],
            ).values_list("registration_id", flat=True)
        )
        registrations = [item for item in registrations if item.pk not in completed]

    counted_intent_keys: set[tuple[str, str]] = set()
    if counted_intents:
        for context, email_normalized in PendingIntent.objects.filter(
            pk__in=list(counted_intents),
            action=CourseHandler.kind,
        ).values_list("context", "email_normalized"):
            slug = context.get(CAMPAIGN_KEY) if isinstance(context, dict) else None
            if isinstance(slug, str) and slug:
                counted_intent_keys.add((slug, email_normalized))
    if counted_intent_keys and registrations:
        # A confirm click turned an already-counted onboarding intent into this
        # registration: the person was counted on the day they signed up.
        registrations = [
            item
            for item in registrations
            if (item.campaign.slug, item.email_normalized) not in counted_intent_keys
        ]

    waiting = list(
        PendingCourseRegistration.objects.filter(
            created_at__gte=start, created_at__lt=end, completed_at__isnull=True
        )
        .exclude(pk__in=list(exclude_pending_ids))
        .select_related("campaign", "campaign__current_course")
        .order_by("created_at", "pk")
    )
    waiting_intents = list(
        PendingIntent.objects.filter(
            action=CourseHandler.kind,
            created_at__gte=start,
            created_at__lt=end,
            completed_at__isnull=True,
        )
        .exclude(pk__in=list(exclude_intent_ids))
        .order_by("created_at", "pk")
    )
    intent_slugs = {
        slug
        for item in waiting_intents
        if isinstance(item.context, dict)
        and isinstance((slug := item.context.get(CAMPAIGN_KEY)), str)
        and slug
    }
    campaigns_by_slug = (
        {
            campaign.slug: campaign
            for campaign in RegistrationCampaign.objects.filter(
                slug__in=intent_slugs
            ).select_related("current_course")
        }
        if intent_slugs
        else {}
    )
    resolved_intents: list[PendingIntentSignup] = []
    for intent_row in waiting_intents:
        slug = (
            intent_row.context.get(CAMPAIGN_KEY) if isinstance(intent_row.context, dict) else None
        )
        campaign = campaigns_by_slug.get(slug) if isinstance(slug, str) else None
        if campaign is not None:
            resolved_intents.append(PendingIntentSignup(intent=intent_row, campaign=campaign))

    waiting_campaign_ids = {row.campaign_id for row in waiting} | {
        signup.campaign.pk for signup in resolved_intents
    }
    waiting_emails = {row.email_normalized for row in waiting} | {
        signup.intent.email_normalized for signup in resolved_intents
    }
    registered: set[tuple[int, str]] = set()
    if waiting_campaign_ids and waiting_emails:
        registered = set(
            CourseRegistration.objects.filter(
                campaign_id__in=waiting_campaign_ids,
                email_normalized__in=waiting_emails,
            ).values_list("campaign_id", "email_normalized")
        )
    pending = []
    seen: set[tuple[int, str]] = set()
    for pending_row in waiting:
        identity = (pending_row.campaign_id, pending_row.email_normalized)
        if identity in seen or identity in registered:
            continue
        seen.add(identity)
        pending.append(pending_row)
    intents: list[PendingIntentSignup] = []
    for signup in resolved_intents:
        identity = (signup.campaign.pk, signup.intent.email_normalized)
        if (
            identity in seen
            or identity in registered
            or (signup.campaign.slug, signup.intent.email_normalized) in counted_intent_keys
        ):
            continue
        seen.add(identity)
        intents.append(signup)
    return DigestCollection(registrations=registrations, pending=pending, intents=intents)


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else (plural or singular + 's')}"


def _course_title(campaign, course=None) -> str:
    course = course or campaign.current_course
    title = registration_confirmation_course_context(course)["course_title"]
    return title or campaign.title


def group_registrations(collection: DigestCollection) -> list[dict]:
    """One group per campaign (one course, one review queue), largest first."""

    from courses.models import CourseRegistration

    groups: dict[int, dict] = {}
    campaigns = {}

    def group_for(campaign, course=None) -> dict:
        group = groups.get(campaign.pk)
        if group is None:
            group = {
                "title": _course_title(campaign, course),
                "total_count": 0,
                "confirmed_count": 0,
                "unconfirmed_count": 0,
                "review_url": "",
                "pending_review_label": "",
            }
            groups[campaign.pk] = group
            campaigns[campaign.pk] = campaign
        return group

    for registration in collection.registrations:
        group = group_for(registration.campaign, registration.course)
        group["total_count"] += 1
        if registration.email_confirmed:
            group["confirmed_count"] += 1
        else:
            group["unconfirmed_count"] += 1
    for pending in collection.pending:
        group = group_for(pending.campaign)
        group["total_count"] += 1
        group["unconfirmed_count"] += 1
    for item in collection.intents:
        group = group_for(item.campaign)
        group["total_count"] += 1
        group["unconfirmed_count"] += 1
    for campaign_pk, group in groups.items():
        campaign = campaigns[campaign_pk]
        if not campaign.requires_approval:
            continue
        waiting = CourseRegistration.objects.filter(
            campaign=campaign, status=CourseRegistration.Status.PENDING
        ).count()
        if waiting:
            group["review_url"] = application_review_url(campaign)
            group["pending_review_label"] = _plural(waiting, "application")
    return sorted(groups.values(), key=lambda item: (-item["total_count"], item["title"]))


def _period_label(start, end) -> str:
    local_start = timezone.localtime(start, DIGEST_TIMEZONE)
    local_end = timezone.localtime(end, DIGEST_TIMEZONE)
    return f"{format_date(local_start, 'M j, H:i')} to {format_date(local_end, 'M j, H:i')}"


def overdue_application_groups(now) -> list[dict]:
    """Counts of overdue applications by review queue, without learner data."""

    from courses.models import CourseRegistration, RegistrationCampaign

    groups = list(
        CourseRegistration.objects.filter(
            Q(campaign__requires_approval=True) | Q(course__requires_registration_approval=True),
            status=CourseRegistration.Status.PENDING,
            created_at__lt=now - timedelta(days=APPLICATION_OVERDUE_DAYS),
        )
        .exclude(campaign__slug=GENMEDIA_CAMPAIGN_SLUG, course__isnull=True)
        .values("campaign_id")
        .annotate(count=Count("pk"), oldest=Min("created_at"))
        .order_by("oldest", "campaign_id")
    )
    campaigns = RegistrationCampaign.objects.in_bulk(group["campaign_id"] for group in groups)
    return [
        {
            "title": campaign.title,
            "count_label": _plural(group["count"], "application"),
            "oldest_age_label": _plural((now - group["oldest"]).days, "day"),
            "review_url": application_review_url(campaign),
        }
        for group in groups
        if (campaign := campaigns.get(group["campaign_id"])) is not None
    ]


def digest_context(collection: DigestCollection, day, start, end) -> dict:
    """The send context shared by every recipient (counts only, no personal data)."""

    groups = group_registrations(collection)
    return {
        "digest_date": day.isoformat(),
        "total_count": collection.total,
        "confirmed_count": collection.confirmed,
        "unconfirmed_count": collection.unconfirmed,
        "course_count": len(groups),
        "registration_count_label": _plural(collection.total, "new registration"),
        "period_label": _period_label(start, end),
        "digest_courses": groups,
        "overdue_days": APPLICATION_OVERDUE_DAYS,
        "overdue_applications": overdue_application_groups(end),
    }


def preview_registration_digest(now=None) -> dict | None:
    """Today's digest context as it would be sent now, or ``None`` when empty."""

    moment = now or timezone.now()
    start, end, registration_ids, pending_ids, intent_ids = digest_window(moment)
    collection = collect_new_registrations(
        start,
        end,
        registration_ids,
        pending_ids,
        counted_pending_ids(moment),
        intent_ids,
        counted_intent_ids(moment),
    )
    context = digest_context(collection, digest_day(moment), start, end)
    return context if collection.total or context["overdue_applications"] else None


def _recipient_user(email: str):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.filter(email__iexact=email).order_by("pk").first()


def digest_idempotency_key(day, recipient: str) -> str:
    return mail_idempotency_key("registration-digest-operator", day.isoformat(), recipient)


def send_registration_digest(now=None):
    """Queue today's operator digest of new registrations, at most once per day.

    Returns the day's new ``RegistrationDigest`` row, or ``None`` when the day
    already has one (nothing is queued again). With no new registrations or
    overdue applications, records ``skipped_empty``. The row and the durable deliveries
    commit together, so a failure records nothing and the next run retries.
    """

    from courses.models import RegistrationDigest

    moment = now or timezone.now()
    day = digest_day(moment)
    recipients = operator_recipients()
    validate_operator_recipients(recipients)
    try:
        with transaction.atomic():
            if RegistrationDigest.objects.filter(date=day).exists():
                return None
            start, end, registration_ids, pending_ids, intent_ids = digest_window(moment)
            collection = collect_new_registrations(
                start,
                end,
                registration_ids,
                pending_ids,
                counted_pending_ids(moment),
                intent_ids,
                counted_intent_ids(moment),
            )
            context = digest_context(collection, day, start, end)
            has_updates = bool(collection.total or context["overdue_applications"])
            digest = RegistrationDigest.objects.create(
                date=day,
                status=(
                    RegistrationDigest.Status.SENT
                    if has_updates
                    else RegistrationDigest.Status.SKIPPED_EMPTY
                ),
                window_start=start,
                window_end=end,
                total_count=collection.total,
                confirmed_count=collection.confirmed,
                unconfirmed_count=collection.unconfirmed,
                course_count=context["course_count"],
                registration_ids=[item.pk for item in collection.registrations],
                pending_ids=[item.pk for item in collection.pending],
                intent_ids=[item.intent.pk for item in collection.intents],
                recipient_count=len(recipients) if has_updates else 0,
            )
            for recipient in recipients if has_updates else []:
                user = _recipient_user(recipient)
                send_package_mail(
                    purpose=PURPOSE_REGISTRATION_DIGEST_OPERATOR,
                    to=recipient,
                    context={**context, "recipient_name": recipient_name(user)},
                    idempotency_key=digest_idempotency_key(day, recipient),
                    # Operational staff mail: no opt-out category, so an
                    # operator's newsletter preference never hides it.
                    category="",
                    user=user,
                )
    except IntegrityError:
        # A concurrent run recorded the day first; it owns the send.
        return None
    logger.info(
        "registration digest %s (%s): %d new (%d confirmed, %d unconfirmed) "
        "across %d course(s) to %d recipient(s)",
        day,
        digest.status,
        digest.total_count,
        digest.confirmed_count,
        digest.unconfirmed_count,
        digest.course_count,
        digest.recipient_count,
    )
    return digest


def send_scheduled_registration_digest(now=None):
    """The scheduled hook: send only once 09:00 Berlin has passed today."""

    moment = now or timezone.now()
    if not digest_due(moment):
        return None
    return send_registration_digest(now=moment)
