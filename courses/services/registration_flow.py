"""The course registration flow's business steps (owner decision 2026-12-06).

Three entrances, one outcome -- a ``CourseRegistration`` linked to a verified
account:

* a **member** registers from the course page (``save_member_registration``);
* a **new visitor** fills one form (email, profile, newsletter agreement and,
  for an application course, its questions); the answers wait in a
  ``PendingCourseRegistration`` (``start_pending_registration``) and the
  emailed link completes everything (``complete_pending_registration``) --
  on any device, because the link carries the pending row's opaque token;
* the confirm page asks for one explicit click, so a mail scanner that
  follows the link registers nobody.

Side effects kept from the old flow: the ``registration.submitted`` event, the
Relay newsletter push (``queue_registration_contacts``), the confirmation email
for an unverified account address, and -- new -- one "you're registered" email
when a registration is confirmed at once.

Email is the verification identity (intake 196ce58e,
``courses.services.email_verification``): an address gets one confirmation
request however many courses it signs up for, the link confirms every
registration waiting on it, and an address confirmed once is never asked again
-- its later registrations are confirmed at once.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from core.countries import region_for_country
from core.page_cache import count_mark_deferred
from core.request_cache import current_memo
from core.ttl_cache import MonotonicTTLCache
from course_management.observability import record_event
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration
from courses.registration_questions import REGISTRATION_QUESTION_KEYS
from courses.services.registration_contacts import queue_registration_contacts

logger = logging.getLogger(__name__)

PENDING_TTL = timedelta(days=7)
PENDING_MAX_SENDS = 5
PENDING_RESEND_COOLDOWN = timedelta(seconds=60)
PENDING_PURPOSE = "course-registration-pending"
REGISTERED_PURPOSE = "course-registered"
COURSE_REGISTRATION_SOURCE = "course registration"

#: The job that sends a new registration's email and queues its Relay push.
REGISTRATION_CREATED_HANDLER = "courses.registration_created"
REGISTRATION_CREATED_MAX_ATTEMPTS = 10
CONFIRMATION_KIND = "confirmation"
REGISTERED_KIND = "registered"
#: The address already has a confirmation email out: no new email, only the
#: Relay push (which skips an unconfirmed address anyway).
AWAITING_KIND = "awaiting"
CREATED_KINDS = (CONFIRMATION_KIND, REGISTERED_KIND, AWAITING_KIND)

#: The answers a new visitor's form submits that a pending row keeps.
PROFILE_PAYLOAD_KEYS = ("name", "country", "role", "company_name", "ukraine_region")
#: ``rollover`` and ``intent`` exist only while the campaign promotes no cohort
#: (``courses.services.self_paced``).
NEXT_COHORT_PAYLOAD_KEYS = ("rollover", "intent")
PAYLOAD_KEYS = (
    *PROFILE_PAYLOAD_KEYS,
    *REGISTRATION_QUESTION_KEYS,
    "accepted_newsletter",
    *NEXT_COHORT_PAYLOAD_KEYS,
)
#: The download a pending row came from; kept after completion so the
#: emailed link keeps handing over the file (intake 223bd9d8).
DOWNLOAD_PAYLOAD_KEY = "download_slug"


def campaign_requires_approval(campaign) -> bool:
    """Application-style campaign: registrations wait for operator review."""

    return bool(campaign is not None and getattr(campaign, "requires_approval", False))


def notify_only_sign_up(campaign, registration=None) -> bool:
    """MediaGen's campaign promotes no cohort: the sign-up is next-edition interest.

    ``stop_registration`` clears ``current_course`` and keeps the historical
    ``requires_approval`` policy, so that flag alone keeps calling a
    next-cohort sign-up an application under review.  Only this course's mail
    is corrected (intake 86d65727); every other course reads the flag as
    before.  A registration still attached to a cohort is an application for
    that cohort, never next-edition interest.
    """

    from courses.genmedia_policy import CAMPAIGN_SLUG

    if campaign is None or campaign.slug != CAMPAIGN_SLUG:
        return False
    if campaign.current_course_id is not None:
        return False
    return registration is None or registration.course_id is None


def _token_hash(token: str) -> str:
    return hashlib.sha256((token or "").encode()).hexdigest()


def normalized(email: str) -> str:
    return (email or "").strip().lower()


def existing_registration(
    campaign, *, user=None, email: str = "", include_stale: bool = False
) -> CourseRegistration | None:
    """The registration this person holds on ``campaign``, if any.

    A row for a past cohort on a campaign that now promotes none is *stale*
    (``self_paced.is_stale_registration``): registering again reopens it for
    the next cohort, so it does not count unless ``include_stale``.
    """

    found = _existing_registration(campaign, user=user, email=email)
    if found is not None and not include_stale:
        from courses.services.self_paced import is_stale_registration

        if is_stale_registration(found, campaign):
            return None
    return found


def _existing_registration(campaign, *, user=None, email: str = "") -> CourseRegistration | None:
    if user is not None and getattr(user, "is_authenticated", False):
        user_email = normalized(user.email or "")
        requested_email = normalized(email)
        if not requested_email or requested_email == user_email:
            from courses.services.viewer_state import viewer_registrations

            for registration in viewer_registrations(user):
                if registration.campaign_id == campaign.pk:
                    return registration
            return None
    identity = Q(pk__in=[])
    if user is not None and getattr(user, "is_authenticated", False):
        identity |= Q(user=user)
        email = email or user.email or ""
    if normalized(email):
        identity |= Q(email_normalized=normalized(email))
    return (
        CourseRegistration.objects.filter(campaign=campaign)
        .filter(identity)
        .select_related("campaign", "course")
        .first()
    )


# -- side effects -----------------------------------------------------------


def record_submitted(registration, request=None, user=None) -> None:
    record_event(
        "registration.submitted",
        request=request,
        user=user,
        properties={
            "campaign_slug": registration.campaign.slug,
            "course_slug": registration.course.slug if registration.course_id else "",
            "registration_id": registration.id,
            "accepted_newsletter": registration.accepted_newsletter,
            "requires_approval": campaign_requires_approval(registration.campaign),
            "registration_status": registration.status,
        },
    )


def send_registered_mail(registration, generation: str = "") -> None:
    """The "you're registered" (or "application received") email.

    Sent once per registration that is confirmed when it is created: a
    member whose account address is verified, or a new visitor whose link
    just proved the address.  Unverified members still get the
    double-opt-in confirmation email instead.  A "next cohort" registration
    that started self-paced gets the self-paced welcome instead;
    ``generation`` keys a reopened row's second email.
    """

    from courses.services import self_paced

    if registration.course_id is None and self_paced.self_paced_enrollment(registration):
        self_paced.send_self_paced_welcome(registration, generation)
        return

    from course_management.mail_payloads import (
        registration_confirmation_course_context,
        registration_confirmation_urls,
        registration_email,
    )
    from course_management.package_mail import mail_idempotency_key, send_package_mail
    from course_management.public_urls import slack_join_url

    email = registration_email(registration)
    if not email:
        return
    campaign = registration.campaign
    notify_only = notify_only_sign_up(campaign, registration)
    course = registration.course or campaign.current_course
    urls = registration_confirmation_urls(campaign, course, token="")
    course_context = registration_confirmation_course_context(course)
    send_package_mail(
        purpose=REGISTERED_PURPOSE,
        to=email,
        context={
            "course_title": course_context["course_title"] or campaign.title,
            "course_url": urls["course_url"] or urls["registration_url"],
            # Next-edition interest promises no date.
            "start_date": "" if notify_only else course_context["course_start_date"],
            "requires_approval": campaign_requires_approval(campaign),
            "notify_only": notify_only,
            "slack_url": slack_join_url(),
        },
        idempotency_key=mail_idempotency_key(
            "course-registered", str(registration.pk), *([generation] if generation else [])
        ),
        category="email_course_updates",
        user=registration.user,
    )


def after_registration_created(
    registration,
    *,
    confirmed: bool,
    token_issued: bool = False,
    awaiting: bool = False,
    generation: str = "",
) -> None:
    """Stamp the registration, then hand its mail and Relay push to one job.

    The confirmation (or "you're registered") email and the newsletter push
    used to run in ``on_commit`` inside the request: about twenty sequential
    primary-database round trips (mail context, delivery row, its deliver
    intent, the contacts intent and their own transactions), most of the
    registration POST's ~450 ms on the ~10 ms WireGuard link (intake
    488a5ac3). One durable intent written in the registration's own
    transaction now carries them (``run_registration_created``): it commits
    with the row, so a crash after commit no longer loses the email, and
    the mail and contacts idempotency keys are unchanged.  If the intent
    cannot be written, the old after-commit path still runs, so a failed
    enqueue never invalidates the saved registration.
    """

    from courses.registration_confirmation import (
        issue_confirmation_token,
        mark_registration_confirmed,
    )

    if confirmed:
        mark_registration_confirmed(registration)
    elif not token_issued:
        issue_confirmation_token(registration)
    if confirmed:
        kind = REGISTERED_KIND
    elif awaiting:
        kind = AWAITING_KIND
    else:
        kind = CONFIRMATION_KIND
    dispatch_registration_created(registration, kind, generation)


def dispatch_registration_created(registration, kind: str, generation: str = "") -> None:
    """Write the ``courses.registration_created`` intent in this transaction.

    If the intent cannot be written, the effects run after commit in this
    process instead, so a failed enqueue never loses the email or the push.
    """

    try:
        payload: dict[str, object] = {"registration_id": registration.pk, "kind": kind}
        key = f"registration-created:{registration.pk}"
        if generation:
            # A reopened row (``self_paced.reopen_registration``) is a new
            # registration for the next cohort: its own job and email.
            payload["generation"] = generation
            key = f"{key}:{generation}"
        insert_job_intent_once(
            REGISTRATION_CREATED_HANDLER,
            key,
            payload,
            max_attempts=REGISTRATION_CREATED_MAX_ATTEMPTS,
        )
    except Exception:
        logger.exception(
            "registration_created_dispatch_failed",
            extra={"registration_id": registration.pk},
        )
        transaction.on_commit(partial(_send_created_effects, registration, kind, generation))


@dataclass
class _PendingJobIntent:
    intent: Any
    after_submit: Callable[[], None] | None = None


_job_intent_batch: ContextVar[list[_PendingJobIntent] | None] = ContextVar(
    "courses.registration_flow.job_intent_batch", default=None
)
_batched_self_paced_enrollment: ContextVar[list[tuple[int, int]] | None] = ContextVar(
    "courses.registration_flow.batched_self_paced_enrollment", default=None
)


@contextmanager
def batch_job_intents() -> Iterator[None]:
    """Coalesce ``insert_job_intent_once`` writes inside one transaction into one SQL INSERT.

    Must wrap work inside an active ``transaction.atomic()`` block.  Nested
    calls share the outer batch so the single multi-row ``INSERT ... ON
    CONFLICT DO NOTHING RETURNING`` runs right before the outer block exits.
    Any self-paced ``Enrollment`` queued via :func:`_queue_batched_enrollment`
    rides in a ``WITH`` CTE on PostgreSQL so both land in one primary round trip.
    """

    existing = _job_intent_batch.get()
    if existing is not None:
        yield
        return
    batch: list[_PendingJobIntent] = []
    enrollments: list[tuple[int, int]] = []
    token = _job_intent_batch.set(batch)
    enr_token = _batched_self_paced_enrollment.set(enrollments)
    try:
        yield
        if batch or enrollments:
            _flush_job_intent_batch(batch, enrollments=enrollments)
    finally:
        _job_intent_batch.reset(token)
        _batched_self_paced_enrollment.reset(enr_token)


def _queue_batched_enrollment(student_id: int, course_id: int) -> bool:
    """Queue an idempotent ``Enrollment`` INSERT into the active ``batch_job_intents``."""

    enrollments = _batched_self_paced_enrollment.get()
    if enrollments is None:
        return False
    pair = (student_id, course_id)
    if pair not in enrollments:
        enrollments.append(pair)
    return True


def _enrollment_insert_sql(
    enrollments: list[tuple[int, int]], *, using: str
) -> tuple[str, tuple[Any, ...]]:
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    from courses.models.cohort import Enrollment

    now = timezone.now()
    rows: list[Any] = [
        Enrollment(student_id=student_id, course_id=course_id, enrollment_date=now)
        for student_id, course_id in enrollments
    ]
    fields = [
        field
        for field in Enrollment._meta.concrete_fields
        if not getattr(field, "generated", False) and field is not Enrollment._meta.pk
    ]
    query = InsertQuery(Enrollment, on_conflict=OnConflict.IGNORE)
    query.insert_values(fields, rows)
    ((sql, params),) = query.get_compiler(using=using).as_sql()
    return sql, tuple(params)


def _flush_job_intent_batch(
    batch: list[_PendingJobIntent],
    *,
    using: str = "default",
    enrollments: list[tuple[int, int]] | None = None,
) -> None:
    from community_base.jobs.dispatch import DispatchConflict, _best_effort_submit
    from community_base.jobs.models import JobIntent
    from django.db import connections
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    from accounts.session_store import combined_cycle_write

    connection = connections[using]
    enr_list = list(enrollments or ())
    if not batch:
        if enr_list:
            enr_sql, enr_params = _enrollment_insert_sql(enr_list, using=using)
            with connection.cursor() as cursor:
                cursor.execute(enr_sql, enr_params)
        return

    intents = [item.intent for item in batch]
    query = InsertQuery(JobIntent, on_conflict=OnConflict.IGNORE)
    query.insert_values(JobIntent._meta.concrete_fields, intents)
    ((sql, params),) = query.get_compiler(using=using).as_sql()
    pk_col = connection.ops.quote_name(JobIntent._meta.pk.column)
    key_col = connection.ops.quote_name(JobIntent._meta.get_field("key_hash").column)
    sql = f"{sql} RETURNING {pk_col}, {key_col}"
    if enr_list:
        enr_sql, enr_params = _enrollment_insert_sql(enr_list, using=using)
        if combined_cycle_write(using):
            sql = f"WITH enrolled AS ({enr_sql}) {sql}"
            params = (*enr_params, *params)
        else:
            with connection.cursor() as cursor:
                cursor.execute(enr_sql, enr_params)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        returned_keys = {row[1] for row in cursor.fetchall()}

    created_ids: list[object] = []
    after_submits: list[Callable[[], None]] = []
    missing_items: list[_PendingJobIntent] = []
    for item in batch:
        key_hash = item.intent.key_hash
        if key_hash in returned_keys:
            created_ids.append(item.intent.id)
            if item.after_submit is not None:
                after_submits.append(item.after_submit)
        else:
            missing_items.append(item)

    if missing_items:
        existing_by_key = {
            row.key_hash: row
            for row in JobIntent.objects.using(using).filter(
                key_hash__in=[item.intent.key_hash for item in missing_items]
            )
        }
        for item in missing_items:
            intent = item.intent
            existing = existing_by_key.get(intent.key_hash)
            if existing is None:
                continue
            immutable = (existing.handler, existing.payload_hash, existing.max_attempts)
            supplied = (
                intent.handler,
                intent.payload_hash,
                intent.max_attempts,
            )
            if immutable != supplied:
                raise DispatchConflict("deduplication key conflicts with an existing durable job")

    if created_ids or after_submits:

        def _submit_all() -> None:
            for intent_id in created_ids:
                _best_effort_submit(intent_id)
            for callback in after_submits:
                callback()

        transaction.on_commit(_submit_all, using=using, robust=True)


def insert_job_intent_once(
    handler: str,
    key: str,
    payload: dict,
    *,
    max_attempts: int,
    after_submit: Callable[[], None] | None = None,
) -> bool:
    """``community_base.jobs.dispatch_after_commit`` in one primary statement.

    The stock dispatch spends six on the primary (a savepoint, a
    ``get_or_create`` SELECT, its own savepoint, the INSERT and two
    releases); this is one ``INSERT ... ON CONFLICT DO NOTHING RETURNING``
    (intake 921b7eb3).  Same row, same validation (handler, payload, key,
    attempts), same submit after commit, same answer to a repeated key: the
    existing intent stands, and a key reused with a different handler,
    payload or attempt limit raises ``DispatchConflict``.  Returns whether
    this call wrote the intent.

    When called inside :func:`batch_job_intents`, validated intents are
    coalesced into one multi-row ``INSERT ... ON CONFLICT DO NOTHING
    RETURNING`` right before the transaction commits.

    No savepoint: the caller's transaction is the registration's, so an
    intent the database refuses rolls the registration back with it rather
    than committing a row without its job.  Errors before the statement
    (handler, payload, key) raise with the transaction intact, and the
    caller's fallback runs the effects after commit.
    """

    from community_base.jobs.dispatch import (
        DispatchConflict,
        DispatchError,
        _best_effort_submit,
        hash_key,
        hash_payload,
    )
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler, validate_payload
    from community_base.kernel.context import current_context
    from django.db import connections
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    using = "default"
    if not connections[using].in_atomic_block:
        raise DispatchError("durable dispatch requires an active transaction")
    get_handler(handler)
    normalized_payload = validate_payload(payload)
    if not 1 <= max_attempts <= 100:
        raise DispatchError("max attempts must be between 1 and 100")
    intent = JobIntent(
        handler=handler,
        key_hash=hash_key(key),
        payload=normalized_payload,
        payload_hash=hash_payload(normalized_payload),
        max_attempts=max_attempts,
        available_at=timezone.now(),
        correlation_id=current_context().correlation_id or "",
    )
    batch = _job_intent_batch.get()
    if batch is not None:
        for prior in batch:
            if prior.intent.key_hash == intent.key_hash:
                immutable = (
                    prior.intent.handler,
                    prior.intent.payload_hash,
                    prior.intent.max_attempts,
                )
                if immutable != (intent.handler, intent.payload_hash, intent.max_attempts):
                    raise DispatchConflict(
                        "deduplication key conflicts with an existing durable job"
                    )
                return False
        batch.append(_PendingJobIntent(intent=intent, after_submit=after_submit))
        return True
    query = InsertQuery(JobIntent, on_conflict=OnConflict.IGNORE)
    query.insert_values(JobIntent._meta.concrete_fields, [intent])
    connection = connections[using]
    ((sql, params),) = query.get_compiler(using=using).as_sql()
    sql = f"{sql} RETURNING {connection.ops.quote_name(JobIntent._meta.pk.column)}"
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        created = cursor.fetchone() is not None
    if not created:
        existing = JobIntent.objects.using(using).get(key_hash=intent.key_hash)
        immutable = (existing.handler, existing.payload_hash, existing.max_attempts)
        if immutable != (intent.handler, intent.payload_hash, intent.max_attempts):
            raise DispatchConflict("deduplication key conflicts with an existing durable job")
        return False
    intent_id = intent.id

    def _submit_one() -> None:
        _best_effort_submit(intent_id)
        if after_submit is not None:
            after_submit()

    transaction.on_commit(_submit_one, using=using, robust=True)
    return True


def _send_created_effects(registration, kind: str, generation: str = "") -> None:
    from core.page_cache import note_model_write
    from course_management.package_mail import send_registration_confirmation_mail

    # The public-count mark a finish click leaves to this job (intake
    # 59a84e14); a timestamp, so marking again for a member's save is harmless.
    note_model_write(CourseRegistration)
    queue_registration_contacts(registration.pk)
    if kind == REGISTERED_KIND:
        send_registered_mail(registration, generation)
    elif kind == CONFIRMATION_KIND and not registration.email_confirmed:
        send_registration_confirmation_mail(registration)


def run_registration_created(registration_id: int, kind: str, generation: str = "") -> str:
    """The job half of ``after_registration_created``.

    Queues the newsletter push (it never raises) and sends the email.  A
    confirmation email is skipped once the address is confirmed meanwhile
    (a sibling registration's link confirms this one too): it would ask the
    member to confirm what is already confirmed.  Retries are safe: both the
    mail and the contacts intent are keyed per registration.
    """

    if kind not in CREATED_KINDS:
        raise ValueError("invalid_registration_created_kind")
    registration = (
        CourseRegistration.objects.select_related(
            "campaign__current_course", "course__course", "user"
        )
        .filter(pk=registration_id)
        .first()
    )
    if registration is None:
        return "skipped"
    if registration.user_id is not None:
        # The member's invite code, off the request (intake 8885c3d4): pages
        # only read it, and the registered mail may carry the link.
        from courses.services.invite_links import invite_code_for

        invite_code_for(registration.user)
    _send_created_effects(registration, kind, generation)
    return "sent"


# -- members ----------------------------------------------------------------


_COHORT_SIGNUP_EVENTS_CACHE: MonotonicTTLCache[tuple[object, ...], bool] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset({"event_registrants.cohortsignupevents"}),
)
_SELF_PACED_COHORT_CACHE: MonotonicTTLCache[tuple[object, ...], int | None] = MonotonicTTLCache(
    ttl_seconds=60.0,
    invalidated_by_labels=frozenset(
        {"courses.registrationcampaign", "courses.cohort", "courses.course"}
    ),
)


def _warm_self_paced_cohort_id(campaign: RegistrationCampaign) -> int | None:
    """Resolve the self-paced cohort id for a next-cohort campaign before writes."""

    if campaign is None or campaign.current_course_id is not None:
        return None
    memo = current_memo()
    memo_key = ("courses.self_paced_cohort_id", campaign.pk)
    if memo is not None and memo_key in memo:
        return memo[memo_key]  # type: ignore[no-any-return]

    def _compute() -> int | None:
        from courses.services import self_paced

        cohort = self_paced.family_self_paced_cohort(self_paced.campaign_family(campaign))
        return int(cohort.pk) if cohort is not None else None

    cohort_id = _SELF_PACED_COHORT_CACHE.get_or_compute((campaign.pk, _savepoint_scope()), _compute)
    if memo is not None:
        memo[memo_key] = cohort_id
    return cohort_id


def _campaign_registration_known_absent(campaign: RegistrationCampaign, user: Any) -> bool:
    """Whether a pre-write ``member_state`` already proved ``user`` has no row on ``campaign``."""

    from core.db_router import request_has_written
    from onboarding.services import _MEMBER_STATE_ATTR, MemberState

    if user is None or not getattr(user, "is_authenticated", False) or request_has_written():
        return False
    state = getattr(user, _MEMBER_STATE_ATTR, None)
    return (
        isinstance(state, MemberState)
        and state.course_campaign == campaign.slug
        and not state.has_campaign_registration
    )


def _savepoint_scope() -> tuple[str, ...]:
    from django.db import connection

    savepoints = getattr(connection, "savepoint_ids", None)
    return tuple(savepoints) if savepoints else ()


def _warm_cohort_signup_events(cohort_id: Any) -> bool:
    """Seed ``cohort_has_signup_events``'s per-request memo from a TTL cache."""

    if cohort_id is None:
        return False
    memo = current_memo()
    memo_key = ("event_registrants.cohort_has_signup_events", cohort_id)
    if memo is not None and memo_key in memo:
        return bool(memo[memo_key])

    def _compute() -> bool:
        from event_registrants.models import CohortSignupEvents

        return CohortSignupEvents.objects.filter(cohort_id=cohort_id).exists()

    has_events = _COHORT_SIGNUP_EVENTS_CACHE.get_or_compute(
        (cohort_id, _savepoint_scope()), _compute
    )
    if memo is not None:
        memo[memo_key] = has_events
    return has_events


def save_member_registration(
    form, request=None, *, source: str = "", referred_by: CourseRegistration | None = None
):
    """Save a signed-in member's valid form; return ``(registration, created)``.

    A repeat submit (double click, back button) finds the registration the
    first one made and returns it, never an error.  A registration stays
    unconfirmed until a confirmation link for its address is clicked (t4344u)
    -- once: an address confirmed before registers confirmed at once, and one
    with a confirmation email already out waits on that email (intake
    196ce58e).  ``source`` (a cross-sell link's) and ``referred_by`` (a
    remembered personal invite) ride in the INSERT too (intakes 86f46b12,
    fdc1e170).
    """

    from courses.services import email_verification, self_paced

    user = form.user
    if _campaign_registration_known_absent(form.campaign, user):
        previous = None
    else:
        previous = existing_registration(form.campaign, user=user, include_stale=True)
    stale = self_paced.is_stale_registration(previous, form.campaign)
    if previous is not None and not stale:
        return previous, False
    intent = form.cleaned_data.get("intent") or ""
    already_confirmed = _address_already_confirmed(user)
    if current_memo() is not None and already_confirmed:
        # Warm the per-request memo from the process TTL cache (or standby on
        # miss) before entering the transaction so the confirmed-signup check
        # inside the transaction never hits the primary.
        _warm_cohort_signup_events(form.campaign.current_course_id)
    self_paced_cohort_id: int | None = None
    if form.campaign.current_course_id is None and intent == self_paced.INTENT_SELF_PACED:
        self_paced_cohort_id = _warm_self_paced_cohort_id(form.campaign)
    try:
        with transaction.atomic():
            with batch_job_intents():
                now = timezone.now()
                generation = ""
                if already_confirmed:
                    # ``EmailVerification.confirmed_at`` is monotonic (never
                    # cleared once set): skip the no-op primary upsert and row
                    # lock when ``member_state`` already proved the address
                    # confirmed.
                    decision = email_verification.CONFIRMED
                else:
                    _address, decision = email_verification.claim(user.email or "", now)
                if stale:
                    # Registering again for the next cohort: the past cohort's row
                    # is reopened, never a unique-pair failure (owner 2026-12-09).
                    form.instance = _reopened_instance(form, previous)
                    generation = str(int(now.timestamp()))
                # The token rides in the INSERT: one primary round trip fewer
                # than a separate UPDATE (intake 488a5ac3); a confirmed address
                # rides along the same way instead of a follow-up UPDATE.
                confirmed = decision == email_verification.CONFIRMED
                with count_mark_deferred():
                    registration = form.save(
                        before_insert=partial(
                            _before_member_insert,
                            source=source,
                            referred_by=referred_by,
                            confirmed=confirmed,
                            now=now,
                        )
                    )
                if (
                    registration.course_id is None
                    and intent == self_paced.INTENT_SELF_PACED
                    and self_paced_cohort_id is not None
                    and user is not None
                    and getattr(user, "pk", None) is not None
                ):
                    _queue_batched_enrollment(int(user.pk), self_paced_cohort_id)
                else:
                    self_paced.apply_intent(registration, intent)
                if decision == email_verification.CONFIRMED:
                    after_registration_created(registration, confirmed=True, generation=generation)
                    confirm_at_once(registration, now)
                else:
                    after_registration_created(
                        registration,
                        confirmed=False,
                        token_issued=True,
                        awaiting=decision == email_verification.AWAITING,
                        generation=generation,
                    )
    except IntegrityError:
        return existing_registration(form.campaign, user=user), False
    record_submitted(registration, request=request, user=user)
    return registration, True


def _reopened_instance(form, previous):
    """The stale row with the form's fresh answers, pointed at the next cohort."""

    from django.forms.models import construct_instance

    from courses.services.self_paced import reopen_registration

    instance = construct_instance(form, previous, fields=list(form.fields))
    reopen_registration(instance, rollover=form.cleaned_data.get("rollover", True))
    return instance


def confirm_at_once(registration, now) -> None:
    """What a confirm click does, for a member whose address is confirmed.

    Seats the cohort's events and records the ticked newsletter box with true
    double opt-in: an email + password account that already clicked its
    verification link is active at once, while a social account whose
    ``newsletter_subscribed`` is still false receives ``newsletter-confirm``
    and is not pushed to Relay until it clicks that link.  The contacts push
    and the "you're registered" email ride in the created job.
    """

    from accounts.services.newsletter_consent import STATE_OFF, newsletter_state
    from event_registrants.signup_events import queue_signup_events

    user = registration.user
    if (
        user is not None
        and registration.accepted_newsletter
        and newsletter_state(user) == STATE_OFF
        and user.newsletter_preference_changed_at is None
    ):
        _member_newsletter_opt_in(user)
    queue_signup_events(registration, stage="confirmed")


def _before_member_insert(
    registration,
    *,
    source: str = "",
    referred_by: CourseRegistration | None = None,
    confirmed: bool = False,
    now=None,
) -> None:
    from courses.registration_confirmation import issue_confirmation_token

    issue_confirmation_token(registration, save=False)
    if confirmed:
        # The address is already proven: the row is born confirmed, as the
        # onboarding confirm path's rows are
        # (``register_confirmed_address``), instead of an INSERT followed by
        # an UPDATE.  ``mark_registration_confirmed`` in
        # ``after_registration_created`` then finds nothing to do.
        registration.email_confirmed = True
        registration.email_confirmation_confirmed_at = now or timezone.now()
    if source:
        registration.source = source
    if referred_by is not None and registration.referred_by_id is None:
        registration.referred_by = referred_by


def save_registration_form(form):
    """Save a valid registration form; ``None`` when it is invalid or a duplicate.

    A duplicate that races past the form's own check loses on the unique
    (campaign, email) constraint: that becomes the form's "already
    registered" error, not a 500 (CMP bfe9924).  Unrelated integrity errors
    still raise.
    """

    from courses.services import email_verification

    if not form.is_valid():
        return None
    try:
        with transaction.atomic():
            _address, decision = email_verification.claim(form.cleaned_data.get("email", ""))
            confirmed = decision == email_verification.CONFIRMED
            if confirmed:
                # Nobody proved the address on this anonymous submit: it is
                # not asked again, but the box ticked here is not consent.
                form.instance.accepted_newsletter = False
            registration = form.save()
            after_registration_created(
                registration,
                confirmed=confirmed,
                awaiting=decision == email_verification.AWAITING,
            )
            if confirmed:
                from event_registrants.signup_events import queue_signup_events

                queue_signup_events(registration, stage="confirmed")
    except IntegrityError:
        email = normalized(form.cleaned_data.get("email", ""))
        if not CourseRegistration.objects.filter(
            campaign=form.campaign, email_normalized=email
        ).exists():
            raise
        form.add_error("email", "You have already registered for this course.")
        return None
    return registration


def _member_newsletter_opt_in(user) -> None:
    """A member's ticked box: an opt-in our confirmation click must confirm.

    Owner rule 2026-12-06: even a provider-verified address gets the
    ``newsletter-confirm`` email; an email + password account already clicked
    its verification link and is active at once (the 2026-11-26 rule).
    """

    from accounts.services.newsletter_consent import record_signup_email_choice

    record_signup_email_choice(
        user,
        subscribe=True,
        source=COURSE_REGISTRATION_SOURCE,
        already_confirmed=_verified_address_prewrite(user),
        defer_confirmation_mail=True,
    )


def _address_already_confirmed(user) -> bool:
    """Whether the member's address is already proven, before the transaction.

    The panel's questionnaire check (``member_state``) already ran before the
    save, so this is usually its cached verdict with no new query; otherwise
    one read, still outside any transaction and before the first write (the
    local standby in production).  ``False`` on any doubt: the transaction's
    own claim still decides, so a concurrent confirmation only skips the warm.
    """

    try:
        from onboarding.services import member_state

        return bool(member_state(user).address_confirmed)
    except Exception:
        return False


def _verified_address_prewrite(user) -> bool | None:
    """The newsletter ``already_confirmed`` read, free when the panel ran first.

    The registration POST's questionnaire check (``member_state``, memoized on
    the user for the rest of the request) already read whether this account's
    address is verified; reuse that instead of a second
    ``account_emailaddress`` round trip on the primary.  ``None`` when the
    cached verdict cannot stand in (the address the two checks would judge
    differently, or no cached check because the caller skipped the panel), so
    the choice computes it as before.
    """

    from onboarding.services import member_state

    email = user.email or ""
    if email != email.strip():
        return None
    try:
        state = member_state(user)
    except Exception:
        return None
    if not state.email_verified or not user.has_usable_password():
        return False
    # The questionnaire check (``member_state``, memoized on the user for the
    # rest of the request) already read whether a provider account is linked;
    # reuse it instead of a second primary round trip inside the registration
    # transaction (intake 28d500c6).
    return not state.has_social


def confirm_registration_newsletter(registration, now=None) -> bool:
    """The registration confirm click also confirms its ticked newsletter box.

    Only for an account that still has no newsletter state of its own (not
    subscribed, not pending, never changed it): the click is our own
    confirmation, so the subscription is active at once.
    """

    from accounts.services.newsletter_consent import (
        STATE_OFF,
        newsletter_state,
        record_confirmed_consent,
    )

    user = registration.user
    if user is None or not registration.accepted_newsletter:
        return False
    if newsletter_state(user) != STATE_OFF or user.newsletter_preference_changed_at is not None:
        return False
    record_confirmed_consent(user, source=COURSE_REGISTRATION_SOURCE, now=now)
    return True


# -- new visitors -----------------------------------------------------------


def answers_payload(cleaned_data: dict) -> dict:
    """The registration answers a valid form submits, as plain JSON values."""

    payload = {}
    for key in PAYLOAD_KEYS:
        if key in cleaned_data:
            value = cleaned_data[key]
            payload[key] = value if isinstance(value, bool) else str(value or "")
    return payload


def _confirm_url(token: str) -> str:
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('registration_pending_confirm', args=[token])}"


def _send_pending_mail(pending: PendingCourseRegistration, token: str) -> None:
    from course_management.mail_payloads import registration_confirmation_course_context
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    campaign = pending.campaign
    notify_only = notify_only_sign_up(campaign)
    course_context = registration_confirmation_course_context(campaign.current_course)
    send_package_mail(
        purpose=PENDING_PURPOSE,
        to=pending.email_normalized,
        context={
            "course_title": course_context["course_title"] or campaign.title,
            "confirm_url": _confirm_url(token),
            # Next-edition interest promises no date.
            "start_date": "" if notify_only else course_context["course_start_date"],
            "requires_approval": campaign_requires_approval(campaign),
            "notify_only": notify_only,
        },
        idempotency_key=mail_idempotency_key(
            "course-registration-pending", str(pending.pk), _token_hash(token)[:24]
        ),
        category="account",
    )


def _issue_pending_token(pending: PendingCourseRegistration, now) -> str:
    token = secrets.token_urlsafe(32)
    pending.token_hash = _token_hash(token)
    pending.expires_at = now + PENDING_TTL
    pending.send_count = (pending.send_count or 0) + 1
    pending.last_sent_at = now
    return token


def start_pending_registration(
    campaign,
    email: str,
    cleaned_data: dict,
    now=None,
    *,
    always_send: bool = False,
    download_slug: str = "",
):
    """Keep a new visitor's answers and email the confirm link.

    A second submit for the same course and address replaces the answers and
    sends a fresh link (the old one stops working), within the send cap.

    Email is the verification identity (intake 196ce58e): an address that
    has a confirmation email out from the last day keeps waiting on that one
    -- its link completes this sign-up too -- and an address confirmed before
    is registered at once (``completed_at`` is set on the returned row), with
    no confirmation email and without signing anybody in.

    ``always_send`` (the anonymous download form, intake 223bd9d8): nobody
    proved the address on this request, so the row always waits for its own
    emailed link, even for an address confirmed or awaiting before; that
    click is what hands over ``download_slug``'s file
    (``registration_pending_confirm_view``).
    """

    from courses.services import email_verification

    now = now or timezone.now()
    email_normalized = normalized(email)
    payload = answers_payload(cleaned_data)
    if download_slug:
        payload[DOWNLOAD_PAYLOAD_KEY] = download_slug
    with transaction.atomic():
        address, decision = email_verification.claim(email_normalized, now)
        # Expired answers are personal data nobody can use any more.
        PendingCourseRegistration.objects.filter(
            completed_at__isnull=True, expires_at__lt=now
        ).delete()
        pending = (
            PendingCourseRegistration.objects.select_for_update()
            .filter(
                campaign=campaign,
                email_normalized=email_normalized,
                completed_at__isnull=True,
                expires_at__gt=now,
            )
            .first()
        )
        existing = pending is not None
        if pending is None:
            pending = PendingCourseRegistration(
                campaign=campaign, email=email.strip(), email_normalized=email_normalized
            )
            if decision != email_verification.REQUEST and not always_send:
                # No email for this row: a link it never sends, so only the
                # address's earlier link (or an explicit resend) completes it.
                pending.payload = payload
                pending.token_hash = _token_hash(secrets.token_urlsafe(32))
                pending.expires_at = now + PENDING_TTL
                pending.save()
                if decision == email_verification.CONFIRMED:
                    complete_pending_registration(pending, now=now, proven=False)
                    pending.refresh_from_db()
                return pending
        else:
            # A download asked on this row keeps its file through a later
            # course-form submit (no slug) for the same course and address:
            # the fresh link replaces the old one and must still hand it over.
            kept_slug = (pending.payload or {}).get(DOWNLOAD_PAYLOAD_KEY)
            if kept_slug and DOWNLOAD_PAYLOAD_KEY not in payload:
                payload[DOWNLOAD_PAYLOAD_KEY] = kept_slug
        if existing and pending.send_count >= PENDING_MAX_SENDS:
            pending.payload = payload
            pending.save(update_fields=["payload"])
            return pending
        pending.payload = payload
        token = _issue_pending_token(pending, now)
        pending.save()
        if decision == email_verification.AWAITING:
            # A resubmit for the same course is an explicit ask for the link.
            email_verification.note_requested(address, now)
        transaction.on_commit(partial(_send_pending_mail, pending, token))
    return pending


def resend_pending_registration(pending: PendingCourseRegistration, now=None) -> str:
    """Send a fresh link; return ``sent``, ``cooldown``, ``limit`` or ``done``."""

    from courses.services import email_verification

    now = now or timezone.now()
    with transaction.atomic():
        # The address first, then the row: the confirm click's lock order.
        address = email_verification.lock_address(pending.email_normalized)
        pending = PendingCourseRegistration.objects.select_for_update().get(pk=pending.pk)
        if pending.completed_at is not None:
            return "done"
        if pending.send_count >= PENDING_MAX_SENDS:
            return "limit"
        if pending.last_sent_at and now - pending.last_sent_at < PENDING_RESEND_COOLDOWN:
            return "cooldown"
        token = _issue_pending_token(pending, now)
        pending.save()
        if address.confirmed_at is None:
            email_verification.note_requested(address, now)
        transaction.on_commit(partial(_send_pending_mail, pending, token))
    return "sent"


def pending_for_token(token: str) -> PendingCourseRegistration | None:
    if not token:
        return None
    return (
        PendingCourseRegistration.objects.select_related("campaign", "campaign__current_course")
        .filter(token_hash=_token_hash(token))
        .first()
    )


def pending_is_usable(pending: PendingCourseRegistration | None, now=None) -> bool:
    now = now or timezone.now()
    return bool(
        pending is not None
        and pending.completed_at is None
        and pending.expires_at > now
        and pending.campaign.is_active
    )


@dataclass(frozen=True)
class Completion:
    registration: CourseRegistration
    user: object
    created_account: bool
    created_registration: bool


def _account_for_email(email: str):
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    from accounts_ext.models import IdentityState

    # The learner profile rides in the same read: the click fills it next.
    address = (
        EmailAddress.objects.filter(email__iexact=email)
        .select_related("user", "user__learner_profile")
        .first()
    )
    if address is not None:
        return address.user

    # The OR across the identity join forced a full scan of every user row.
    # Union the two candidate key sets instead, then fetch by primary key.
    user_model = get_user_model()
    email_pks = (
        user_model.objects.filter(email__iexact=email).order_by().values_list("pk", flat=True)
    )
    identity_pks = (
        IdentityState.objects.filter(normalized_email=email)
        .order_by()
        .values_list("user_id", flat=True)
    )
    candidate_pks = email_pks.union(identity_pks, all=True)

    return (
        user_model.objects.filter(pk__in=candidate_pks)
        .select_related("learner_profile")
        .order_by("pk")
        .first()
    )


def _unique_username(email: str) -> str:
    import re

    from django.contrib.auth import get_user_model

    base = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0].lower())[:120] or "member"
    candidate = base
    while get_user_model().objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}-{secrets.token_hex(3)}"
    return candidate


def _create_account(email: str, name: str):
    """A verified account without a password, like the event quick account.

    Members sign in with Google, GitHub or Slack, whose verified address
    finds this account, or set a password with "Forgot password".
    """

    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    first_name, _, last_name = (name or "").strip().partition(" ")
    user = get_user_model()(
        email=email,
        username=_unique_username(email),
        first_name=first_name[:150],
        last_name=last_name.strip()[:150],
    )
    user.set_unusable_password()
    user.save()
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
    return user


def _apply_profile(
    user,
    payload: dict,
    *,
    overwrite: bool,
    now,
    new_account: bool,
    profile_step: dict | None = None,
) -> None:
    """Fill the learner profile without reading it again (intake 59a84e14).

    A new account was made in this transaction, so it has no row: one INSERT
    carries the values.  An existing account arrives with its row (or its
    absence) joined by ``_account_for_email``; anything else reads it as before.

    ``profile_step`` is the questionnaire's own profile step (the bio and
    links the onboarding engine keeps in the intent's entrance): carried in
    the same write, so the engine's follow-up ``_save_profile_step`` finds
    nothing left to change and costs no second ``UPDATE``.
    """

    from courses.models.learner_profile import LearnerProfile, ensure_learner_profile

    values = {
        "certificate_name": (payload.get("name") or "").strip(),
        "country": payload.get("country") or "",
        "region": region_for_country(payload.get("country") or ""),
        "registration_role": payload.get("role") or "",
        "company_name": (payload.get("company_name") or "").strip(),
    }
    if profile_step:
        from slack_access.request_details import PROFILE_FIELDS

        for name in PROFILE_FIELDS:
            step_value = str(profile_step.get(name) or "").strip()
            if step_value:
                values[name] = step_value
    reverse = LearnerProfile.user.field.remote_field
    if new_account:
        fields = {field: value for field, value in values.items() if value}
        if overwrite:
            fields["profile_confirmed_at"] = now
        created = LearnerProfile.objects.create(user=user, **fields)
        reverse.set_cached_value(user, created)
        return
    cached = reverse.get_cached_value(user, default=None) if reverse.is_cached(user) else None
    profile: LearnerProfile = (
        cached if isinstance(cached, LearnerProfile) else ensure_learner_profile(user)
    )
    changed = []
    for field, value in values.items():
        if not value:
            continue
        if overwrite or not (getattr(profile, field) or "").strip():
            setattr(profile, field, value)
            changed.append(field)
    if overwrite:
        profile.profile_confirmed_at = now
        changed.append("profile_confirmed_at")
    if changed:
        profile.save(update_fields=list(dict.fromkeys(changed)))


def _apply_newsletter(user, payload: dict, now) -> bool:
    """Record a ticked box as confirmed consent; never touch a decided member.

    The confirm click proved the address, so it is the double opt-in click
    (the 2026-11-26 rule) -- the subscription is active at once.
    """

    from accounts.services.newsletter_consent import (
        has_newsletter_decision,
        record_confirmed_consent,
    )

    if payload.get("accepted_newsletter") is not True:
        return False
    if has_newsletter_decision(user):
        return False
    record_confirmed_consent(user, source=COURSE_REGISTRATION_SOURCE, now=now)
    return True


def complete_pending_registration(
    pending: PendingCourseRegistration,
    now=None,
    *,
    send_registered: bool = True,
    proven: bool = True,
    cascade: bool = True,
) -> Completion:
    """Turn a confirmed pending registration into an account and a registration.

    Idempotent: a second click returns what the first one made.  An address
    that already has an account gets the registration on that account, but
    is never signed in by this link (the event quick-account rule): the
    caller signs in only a ``created_account``.

    ``send_registered=False`` skips the "you're registered" mail; the recovery
    command (``recover_failed_registrations``) sends its own apology instead.

    A click (``proven``) confirms the address, and with ``cascade`` every
    other registration and sign-up waiting on it (intake 196ce58e).
    ``proven=False`` is a sign-up for an address confirmed earlier: nobody
    proved it now, so the profile only fills blanks and the newsletter box
    is not taken as consent; the caller never signs anybody in.
    """

    from courses.services import email_verification

    now = now or timezone.now()
    with transaction.atomic():
        # The address first, then the row: every path takes them in this order.
        email_verification.lock_address(pending.email_normalized)
        pending = (
            PendingCourseRegistration.objects.select_for_update(of=("self",))
            .select_related("campaign", "campaign__current_course")
            .get(pk=pending.pk)
        )
        campaign: RegistrationCampaign = pending.campaign
        email = pending.email_normalized
        if pending.completed_at is not None and pending.registration_id:
            done = pending.registration
            assert done is not None
            return Completion(done, done.user, False, False)
        payload = dict(pending.payload or {})
        if not proven:
            payload.pop("accepted_newsletter", None)
        user = _account_for_email(email)
        created_account = user is None
        if created_account:
            user = _create_account(email, payload.get("name", ""))
        completion = register_confirmed_address(
            campaign,
            user,
            email=pending.email,
            payload=payload,
            now=now,
            overwrite_profile=created_account and proven,
            new_account=created_account,
            send_registered=send_registered,
        )
        registration = completion.registration
        pending.completed_at = now
        pending.registration = registration
        # The answers are personal data and go; the download slug is not.
        kept = payload.get(DOWNLOAD_PAYLOAD_KEY)
        pending.payload = {DOWNLOAD_PAYLOAD_KEY: kept} if kept else {}
        pending.save(update_fields=["completed_at", "registration", "payload"])
        if proven and cascade:
            email_verification.confirm_address(
                email,
                method=email_verification.EmailVerification.Method.PENDING_LINK,
                now=now,
                # A registration found already made for this course (a
                # member's, still unconfirmed) is confirmed by this click too.
                exclude_registration_id=registration.pk
                if completion.created_registration
                else None,
                exclude_pending_id=pending.pk,
            )
    if completion.created_registration:
        record_submitted(registration, user=user)
    return Completion(registration, user, created_account, completion.created_registration)


def register_confirmed_address(
    campaign: RegistrationCampaign,
    user,
    *,
    email: str,
    payload: dict,
    now,
    overwrite_profile: bool,
    new_account: bool = False,
    send_registered: bool = True,
    apply_newsletter: bool = True,
    profile_step: dict | None = None,
    source: str = "",
) -> Completion:
    """Register ``user`` on ``campaign`` for an address a click just confirmed.

    The registration half of a confirmed sign-up, shared by the new
    visitor's emailed link (``complete_pending_registration``) and the
    onboarding engine's ``course`` handler.  The caller holds the address
    lock.  The profile is filled from the answers (only blanks unless
    ``overwrite_profile``), a ticked newsletter box becomes consent when
    ``apply_newsletter`` (the onboarding engine records it itself), an
    existing registration is returned as it is (a past cohort's row is
    reopened), and a new one is confirmed at once: pending review on an
    application campaign, approved otherwise.  Its "you're registered" email,
    the contacts push and the cohort's event seats ride in the created job.
    """

    from courses.services import self_paced

    _apply_profile(
        user,
        payload,
        overwrite=overwrite_profile,
        now=now,
        new_account=new_account,
        profile_step=profile_step,
    )
    newsletter_ticked = _apply_newsletter(user, payload, now) if apply_newsletter else False
    email_normalized = normalized(email)
    registration = existing_registration(
        campaign, user=user, email=email_normalized, include_stale=True
    )
    generation = ""
    if self_paced.is_stale_registration(registration, campaign):
        # Registering again for the next cohort reopens the past row.
        assert registration is not None
        _apply_payload(registration, payload)
        self_paced.reopen_registration(registration, rollover=payload.get("rollover", True))
        registration.user = user
        generation = str(int(now.timestamp()))
        registration = _confirmed_save(registration, now)
        created_registration = True
    else:
        created_registration = registration is None
    if registration is None:
        registration = _build_registration(
            campaign, user, email, payload, newsletter_ticked, source=source
        )
        registration.email_confirmed = True
        registration.email_confirmation_confirmed_at = now
        # The email, the contacts push and the public-count mark ride in
        # one durable intent written with the row, as the member path's
        # do (intake 59a84e14).
        with count_mark_deferred():
            registration.save()
    if created_registration:
        self_paced.apply_intent(registration, str(payload.get("intent") or ""))
        dispatch_registration_created(
            registration, REGISTERED_KIND if send_registered else AWAITING_KIND, generation
        )
        from event_registrants.signup_events import queue_signup_events

        queue_signup_events(registration, stage="confirmed")
    assert registration is not None
    return Completion(registration, user, new_account, created_registration)


def _confirmed_save(registration: CourseRegistration, now) -> CourseRegistration:
    registration.email_confirmed = True
    registration.email_confirmation_confirmed_at = (
        registration.email_confirmation_confirmed_at or now
    )
    registration.save()
    return registration


def _apply_payload(registration: CourseRegistration, payload: dict) -> None:
    for key in REGISTRATION_QUESTION_KEYS:
        if key in payload:
            setattr(registration, key, payload[key])


def _build_registration(
    campaign, user, email, payload, newsletter_ticked, *, source: str = ""
) -> CourseRegistration:
    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user)
    name = (payload.get("name") or "").strip() or (profile.certificate_name if profile else "")
    country = payload.get("country") or (profile.country if profile else "")
    role = payload.get("role") or (profile.registration_role if profile else "")
    registration = CourseRegistration(
        campaign=campaign,
        course=campaign.current_course,
        user=user,
        email=email,
        name=name or "",
        country=country or "",
        region=region_for_country(country or ""),
        role=role or "",
        company_name=(payload.get("company_name") or "").strip()
        or ((profile.company_name if profile else "") or ""),
        ukraine_region=payload.get("ukraine_region") or "",
        accepted_newsletter=newsletter_ticked or payload.get("accepted_newsletter") is True,
        status=(
            CourseRegistration.Status.PENDING
            if campaign_requires_approval(campaign)
            else CourseRegistration.Status.APPROVED
        ),
    )
    if profile is not None:
        # The member's own profile answers the columns the visitor form never asks.
        registration.years_experience = profile.years_experience or ""
        registration.linkedin_url = profile.linkedin_url or ""
        registration.github_url = profile.github_url or ""
    _apply_payload(registration, payload)
    if "rollover" in payload:
        registration.rollover = payload["rollover"] is True
    if source:
        registration.source = source
    return registration
