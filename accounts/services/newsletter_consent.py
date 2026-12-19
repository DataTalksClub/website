"""Record explicit consent for course and community emails.

An opt-in from a verified address is active immediately, including when a
trusted provider verified the address. An unverified address follows the
existing confirmation flow. Active consent records the notice version,
timestamp and source. Account settings displays the state and unsubscribes.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.urls import reverse
from django.utils import timezone

SIGNUP_ONBOARDING_SOURCE = "signup onboarding"
CONFIRM_PURPOSE = "newsletter-confirm"
CONFIRM_SALT = "accounts.newsletter-confirm"
CONFIRM_MAX_AGE_SECONDS = 7 * 24 * 3600
CONFIRM_MAIL_HANDLER = "accounts.newsletter_confirm_mail"
CONFIRM_MAIL_MAX_ATTEMPTS = 10

STATE_ACTIVE = "active"
STATE_PENDING = "pending"
STATE_OFF = "off"

_FIELDS = (
    "newsletter_subscribed",
    "newsletter_confirmation_sent_at",
    "newsletter_consent_version",
    "newsletter_consent_source",
    "newsletter_consented_at",
)


def newsletter_state(user) -> str:
    if user.newsletter_subscribed:
        return STATE_ACTIVE
    if user.newsletter_confirmation_sent_at is not None:
        return STATE_PENDING
    return STATE_OFF


def user_needs_email_confirmation(user) -> bool:
    """Whether ``user`` is a signed-in member with a pending email confirmation.

    Only pending rows need an address lookup to check for existing proof.
    """

    if (
        user is None
        or not getattr(user, "is_authenticated", False)
        or not getattr(user, "pk", None)
    ):
        return False
    if not (getattr(user, "email", "") or "").strip():
        return False
    return newsletter_state(user) == STATE_PENDING and not email_signup_already_confirmed(user)


def email_signup_already_confirmed(user) -> bool:
    """Whether this account's current address has already been verified."""

    from accounts.services.email_verification import is_account_email_verified

    return is_account_email_verified(user, user.email)


ACCOUNT_SETTINGS_SOURCE = "account settings"


def _activate(user, now, source=None) -> None:
    user.newsletter_subscribed = True
    user.newsletter_confirmation_sent_at = None
    user.newsletter_consent_version = settings.SIGNUP_NEWSLETTER_CONSENT_VERSION
    user.newsletter_consent_source = (
        source or user.newsletter_consent_source or SIGNUP_ONBOARDING_SOURCE
    )
    user.newsletter_consented_at = now


def unsubscribe(user) -> None:
    """The member's own account-page opt-out; Relay is told after commit.

    This is the only "no" the site pushes as an unsubscribe: an unticked
    onboarding or event box is not one (email-audience-merge.md rule 6).
    """

    from accounts.services.newsletter_relay import queue_account_opt_out

    user.newsletter_subscribed = False
    user.newsletter_confirmation_sent_at = None
    user.save(update_fields=["newsletter_subscribed", "newsletter_confirmation_sent_at"])
    queue_account_opt_out(user)


def confirmation_token(user) -> str:
    return signing.dumps({"u": user.pk, "e": (user.email or "").lower()}, salt=CONFIRM_SALT)


def _send_confirmation(user, *, nonce: str = "") -> None:
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    token = confirmation_token(user)
    confirm_url = f"{site}{reverse('newsletter_confirm')}?{urlencode({'token': token})}"
    key_parts = [CONFIRM_PURPOSE, str(user.pk), token[-24:]]
    if nonce:
        key_parts.append(nonce)
    send_package_mail(
        purpose=CONFIRM_PURPOSE,
        to=user.email,
        context={"confirm_url": confirm_url},
        idempotency_key=mail_idempotency_key(*key_parts),
        category="account",
        user=user,
        extra=({"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None),
    )


def resend_signup_confirmation(user, *, now=None) -> bool:
    """Resend the pending ``newsletter-confirm`` email for ``user``."""

    import uuid

    if newsletter_state(user) != STATE_PENDING or not user.email:
        return False
    if activate_pending_verified_consent(user):
        return False
    now = now or timezone.now()
    user.newsletter_confirmation_sent_at = now
    user.save(update_fields=["newsletter_confirmation_sent_at"])
    _send_confirmation(user, nonce=uuid.uuid4().hex[:12])
    return True


def _queue_confirmation_mail(user, now) -> None:
    """Queue ``newsletter-confirm`` as one durable job inside the caller's transaction.

    Inline ``send_package_mail`` spends ~10 primary statements (delivery check,
    template publication, operational settings, savepoint-wrapped job intent
    and delivery insert); deferring it to a single ``INSERT ... ON CONFLICT``
    job keeps the welcome POST lean and submits the email off-request.
    """

    from courses.services.registration_flow import insert_job_intent_once

    key = f"newsletter-confirm-mail:{user.pk}:{int(now.timestamp() * 1_000_000)}"
    insert_job_intent_once(
        CONFIRM_MAIL_HANDLER,
        key,
        {"user_id": user.pk},
        max_attempts=CONFIRM_MAIL_MAX_ATTEMPTS,
    )


def _save_pending_with_mail_job(user, now) -> bool:
    """Persist the pending state and queue ``newsletter-confirm`` in one statement.

    On PostgreSQL a data-modifying ``WITH`` updates ``accounts_user`` and
    inserts the durable mail ``JobIntent`` together, so an autocommitted
    request spends one primary statement instead of ``BEGIN``, the user
    ``UPDATE``, the job ``INSERT`` and ``COMMIT``.  Returns ``False`` (nothing
    written) when the one-statement shape does not apply -- another database,
    or a loaded subscription flag that would need ``User.save``'s decision
    stamp -- and the caller runs the transactional path.
    """

    from django.contrib.auth import get_user_model
    from django.db import DEFAULT_DB_ALIAS, connections, transaction

    from accounts.session_store import combined_cycle_write

    using = DEFAULT_DB_ALIAS
    if not combined_cycle_write(using):
        return False
    if getattr(user, "_loaded_newsletter_subscribed", None) not in (None, False):
        return False

    import json
    import uuid

    from community_base.jobs.dispatch import _best_effort_submit, hash_key, hash_payload
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler, validate_payload
    from community_base.kernel.context import current_context

    key = f"newsletter-confirm-mail:{user.pk}:{int(now.timestamp() * 1_000_000)}"
    get_handler(CONFIRM_MAIL_HANDLER)
    payload = validate_payload({"user_id": user.pk})
    intent_id = uuid.uuid4()
    ops = connections[using].ops
    # ``request.user`` is a lazy wrapper, so name the table from the model.
    users_table = ops.quote_name(get_user_model()._meta.db_table)
    jobs_table = ops.quote_name(JobIntent._meta.db_table)
    now_db = ops.adapt_datetimefield_value(timezone.now())
    # The trailing LSN folds the read-your-own-writes pin lookup into the
    # write itself (``accounts.session_store`` pattern): the middleware
    # reuses ``_committed_lsn`` instead of a separate
    # ``SELECT pg_current_wal_lsn()`` round trip (intake 00087aae).
    sql = (
        f"WITH updated_user AS ("
        f"UPDATE {users_table} SET "
        '"newsletter_subscribed" = FALSE, '
        '"newsletter_confirmation_sent_at" = %s, '
        '"newsletter_consent_version" = %s, '
        '"newsletter_consent_source" = %s, '
        '"newsletter_consented_at" = NULL '
        'WHERE "id" = %s RETURNING "id"'
        ") "
        f"INSERT INTO {jobs_table} ("
        '"id", "handler", "key_hash", "payload", "payload_hash", '
        '"status", "attempts", "max_attempts", "available_at", '
        '"lease_token", "lease_expires_at", "correlation_id", '
        '"external_id", "last_error", "created_at", "updated_at"'
        ") SELECT %s::uuid, %s, %s, %s::jsonb, %s, %s, 0, %s, %s, NULL, NULL, %s, '', '', %s, %s "
        'WHERE EXISTS (SELECT 1 FROM updated_user) ON CONFLICT ("key_hash") DO NOTHING '
        'RETURNING "id", pg_current_wal_insert_lsn()::text'
    )
    params = [
        ops.adapt_datetimefield_value(user.newsletter_confirmation_sent_at),
        user.newsletter_consent_version,
        user.newsletter_consent_source,
        user.pk,
        str(intent_id),
        CONFIRM_MAIL_HANDLER,
        hash_key(key),
        json.dumps(payload, sort_keys=True, separators=(",", ":")),
        hash_payload(payload),
        JobIntent.Status.PENDING,
        CONFIRM_MAIL_MAX_ATTEMPTS,
        now_db,
        current_context().correlation_id or "",
        now_db,
        now_db,
    ]
    with connections[using].cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
        created = row is not None
        if row is not None and len(row) > 1 and row[1]:
            from accounts.session_store import _note_primary_autocommit_lsn

            _note_primary_autocommit_lsn(connections[using], row[1])
    if created:
        transaction.on_commit(lambda: _best_effort_submit(intent_id), using=using, robust=True)
    return True


def send_pending_signup_confirmation(user_id: int) -> str:
    """Job handler body: send the pending ``newsletter-confirm`` email off-request."""

    from accounts.models import User

    user = User.objects.filter(pk=user_id).first()
    if user is None or newsletter_state(user) != STATE_PENDING or not (user.email or "").strip():
        return "skipped"
    if activate_pending_verified_consent(user):
        return "skipped"
    _send_confirmation(user)
    return "sent"


def record_signup_email_choice(
    user,
    *,
    subscribe: bool,
    now=None,
    source: str = SIGNUP_ONBOARDING_SOURCE,
    already_confirmed: bool | None = None,
    defer_confirmation_mail: bool = False,
) -> str:
    """Apply the onboarding (or settings) box; return the resulting state.

    The pending state remembers its source so the confirmation records where
    the consent was asked.

    ``already_confirmed`` reuses a caller's pre-write
    :func:`email_signup_already_confirmed` read, so a form that must ask can
    check before its first write (standby) instead of after it (primary);
    ``None`` computes it here, as before.

    ``defer_confirmation_mail`` queues ``newsletter-confirm`` through one
    durable job in the same transaction as ``user.save()`` so the request
    avoids inline package-mail primary round trips.
    """

    now = now or timezone.now()
    if not subscribe:
        if (
            not user.newsletter_subscribed
            and user.newsletter_confirmation_sent_at is None
            and user.newsletter_consent_version == ""
            and user.newsletter_consent_source == ""
            and user.newsletter_consented_at is None
        ):
            return STATE_OFF
        user.newsletter_subscribed = False
        user.newsletter_confirmation_sent_at = None
        user.newsletter_consent_version = ""
        user.newsletter_consent_source = ""
        user.newsletter_consented_at = None
    else:
        if already_confirmed is None:
            already_confirmed = email_signup_already_confirmed(user)
        if already_confirmed:
            _activate(user, now, source)
        else:
            if newsletter_state(user) == STATE_PENDING and user.newsletter_consent_source == source:
                return STATE_PENDING
            user.newsletter_subscribed = False
            user.newsletter_confirmation_sent_at = now
            user.newsletter_consent_source = source
            user.newsletter_consent_version = ""
            user.newsletter_consented_at = None
            if defer_confirmation_mail:
                from django.db import transaction

                if _save_pending_with_mail_job(user, now):
                    return newsletter_state(user)
                with transaction.atomic():
                    user.save(update_fields=list(_FIELDS))
                    _queue_confirmation_mail(user, now)
                return newsletter_state(user)
            _send_confirmation(user)
    user.save(update_fields=list(_FIELDS))
    # Only an active (confirmed) consent reaches Relay; pending never does.
    _push_if_active(user)
    return newsletter_state(user)


def record_confirmed_consent(user, *, source: str, now=None) -> None:
    """Activate a subscription whose address an emailed click just proved.

    Used when the click that confirms a course registration also confirms
    the newsletter box ticked on the same form.
    """

    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)


def activate_signup_consent(user, *, source: str, now=None) -> bool:
    """Activate a signup form's explicit newsletter box; push it unless Relay opted out.

    The onboarding engine's consent (issue #670): the account records the
    decision now, and the push after commit first checks Relay for an
    unsubscribe, bounce or complaint, which always wins over a form's box
    (``newsletter_relay.queue_account_consent_checked``).  An already-active
    subscription is left as it is.  Returns whether anything changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return True


def activate_pending_verified_consent(user) -> bool:
    """Use existing verification for an account opt-in already awaiting a link."""
    from types import SimpleNamespace

    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model
    from django.db import transaction
    from django.db.models import Exists

    if newsletter_state(user) != STATE_PENDING or not email_signup_already_confirmed(user):
        return False
    proof = EmailAddress.objects.filter(user_id=user.pk, email__iexact=user.email, verified=True)
    active = SimpleNamespace(newsletter_consent_source=user.newsletter_consent_source)
    _activate(active, timezone.now())
    values = {field: getattr(active, field) for field in _FIELDS}
    with transaction.atomic():
        updated = (
            get_user_model()
            .objects.filter(
                Exists(proof),
                pk=user.pk,
                email=user.email,
                newsletter_subscribed=False,
                newsletter_confirmation_sent_at=user.newsletter_confirmation_sent_at,
                newsletter_consent_source=user.newsletter_consent_source,
            )
            .update(**values)
        )
        if not updated:
            user.refresh_from_db(fields=list(_FIELDS))
            return True
        for field, value in values.items():
            setattr(user, field, value)
        _push_if_active(user)
    return True


def record_list_signup(user, *, source: str, now=None) -> bool:
    """Record a confirmed signup that the newsletter's own Relay pipeline delivers.

    The newsletter form's signup goes to Relay through its one queued list
    call (``core.newsletter.queue_newsletter_subscription``); the account only
    remembers the decision so later forms do not ask again.  Nothing is
    pushed from here: a second push would be a second pipeline.  An
    already-active subscription is left as it is.  Returns whether anything
    changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    return True


def _push_if_active(user) -> None:
    """Push an active consent after commit.

    A box ticked on a signup or registration form never overrides an
    unsubscribe, bounce or complaint Relay already holds (#670): its push
    checks first.  Only the member's own choice on the account page pushes
    directly, so turning the newsletter back on there still works.
    """

    from accounts.services.newsletter_relay import (
        queue_account_consent,
        queue_account_consent_checked,
    )

    if newsletter_state(user) != STATE_ACTIVE:
        return
    if user.newsletter_consent_source == ACCOUNT_SETTINGS_SOURCE:
        queue_account_consent(user)
    else:
        queue_account_consent_checked(user)


class NewsletterConfirmError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _queue_confirmed_registration_contacts(registration_ids: list[int]) -> None:
    """Queue ``registration-contacts`` jobs for confirmed registrations in one transaction.

    Uses ``insert_job_intent_once`` (one ``INSERT ... ON CONFLICT`` per
    registration in a single transaction) instead of calling
    ``queue_registration_contacts`` in a loop (which spent six primary
    statements and its own transaction per registration).
    """

    from django.db import transaction

    from courses.services.registration_contacts import (
        HANDLER,
        MAX_ATTEMPTS,
        report_contacts_failure,
    )
    from courses.services.registration_flow import insert_job_intent_once

    try:
        with transaction.atomic():
            for registration_id in registration_ids:
                key = f"registration-contacts:{registration_id}:newsletter-confirmed"
                insert_job_intent_once(
                    HANDLER,
                    key,
                    {"registration_id": registration_id},
                    max_attempts=MAX_ATTEMPTS,
                )
    except Exception as error:
        for registration_id in registration_ids:
            report_contacts_failure(registration_id, error)


def _activate_and_enqueue_confirmation(user, *, moment, registration_ids: list[int]) -> None:
    """Persist confirmed newsletter consent and enqueue Relay sync jobs in <=1-2 primary SQL.

    On PostgreSQL, updates ``accounts_user`` (including ``User.save``'s
    ``newsletter_preference_changed_at`` local-decision stamp) and inserts the
    account-consent ``JobIntent`` plus any confirmed ``registration-contacts``
    ``JobIntent`` rows in one autocommitted data-modifying ``WITH`` CTE (zero
    ``BEGIN``/``COMMIT`` round trips).  On SQLite, performs one ``UPDATE`` on
    ``accounts_user`` and one multi-row ``INSERT ... ON CONFLICT DO NOTHING
    RETURNING`` on ``cb_jobs_jobintent``.  If durable job creation fails, the
    user's confirmed consent is still saved and ops failure reporting runs as
    before.
    """

    import json
    import uuid
    from functools import partial

    from community_base.jobs.backends import is_parallel_handler
    from community_base.jobs.dispatch import (
        _best_effort_submit,
        hash_key,
        hash_payload,
    )
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler, validate_payload
    from community_base.kernel.conf import get as cb_get
    from community_base.kernel.context import current_context
    from django.db import DEFAULT_DB_ALIAS, connections, transaction
    from django.db.models.constants import OnConflict
    from django.db.models.sql import InsertQuery

    from accounts.services.newsletter_relay import (
        CHECKED_CONSENT_HANDLER,
        CONSENT_HANDLER,
        _check_submission,
        _stamp,
    )
    from accounts.services.newsletter_relay import (
        MAX_ATTEMPTS as NEWSLETTER_MAX_ATTEMPTS,
    )
    from accounts.services.newsletter_relay import (
        report_failure as report_newsletter_failure,
    )
    from accounts.session_store import combined_cycle_write
    from courses.services.registration_contacts import (
        HANDLER as REG_CONTACTS_HANDLER,
    )
    from courses.services.registration_contacts import (
        MAX_ATTEMPTS as REG_CONTACTS_MAX_ATTEMPTS,
    )
    from courses.services.registration_contacts import (
        report_contacts_failure,
    )

    _activate(user, moment)
    changed_at = timezone.now()
    user.newsletter_preference_changed_at = changed_at
    user._loaded_newsletter_subscribed = True  # type: ignore[attr-defined]

    consent_handler = (
        CONSENT_HANDLER
        if user.newsletter_consent_source == ACCOUNT_SETTINGS_SOURCE
        else CHECKED_CONSENT_HANDLER
    )
    consent_prefix = (
        "newsletter-consent" if consent_handler == CONSENT_HANDLER else "newsletter-consent-checked"
    )
    consent_key = f"{consent_prefix}:{user.pk}:{_stamp(user.newsletter_consented_at)}"
    check_relay_submit = cb_get("JOBS_BACKEND") == "relay" and not cb_get("RELAY_SUBMIT_ASYNC")

    specs: list[tuple[str, str, dict[str, Any], int, Any]] = [
        (
            consent_handler,
            consent_key,
            {"user_id": user.pk},
            NEWSLETTER_MAX_ATTEMPTS,
            partial(_check_submission, hash_key(consent_key), {"user_id": user.pk})
            if check_relay_submit
            else None,
        ),
        *(
            (
                REG_CONTACTS_HANDLER,
                f"registration-contacts:{reg_id}:newsletter-confirmed",
                {"registration_id": reg_id},
                REG_CONTACTS_MAX_ATTEMPTS,
                None,
            )
            for reg_id in registration_ids
        ),
    ]

    from core.db_router import replica_reads

    using = DEFAULT_DB_ALIAS
    connection = connections[using]
    now_jobs = timezone.now()
    correlation_id = current_context().correlation_id or ""
    with replica_reads():
        deferred_handlers = cb_get("JOBS_DEFERRED_HANDLERS")
        parallel_handlers = {handler for handler, *_rest in specs if is_parallel_handler(handler)}

    def _fallback_user_only(error: Exception) -> None:
        from accounts.models import User

        User.objects.using(using).filter(pk=user.pk, newsletter_subscribed=False).update(
            newsletter_subscribed=True,
            newsletter_preference_changed_at=changed_at,
            newsletter_confirmation_sent_at=None,
            newsletter_consent_version=user.newsletter_consent_version,
            newsletter_consent_source=user.newsletter_consent_source,
            newsletter_consented_at=user.newsletter_consented_at,
        )
        report_newsletter_failure({"user_id": user.pk}, error)
        for reg_id in registration_ids:
            report_contacts_failure(reg_id, error)

    try:
        intents: list[JobIntent] = []
        after_submits: dict[uuid.UUID, Any] = {}
        for handler, key, raw_payload, max_attempts, after_cb in specs:
            get_handler(handler)
            normalized_payload = validate_payload(raw_payload)
            intent_id = uuid.uuid4()
            intents.append(
                JobIntent(
                    id=intent_id,
                    handler=handler,
                    key_hash=hash_key(key),
                    payload=normalized_payload,
                    payload_hash=hash_payload(normalized_payload),
                    status=JobIntent.Status.PENDING,
                    attempts=0,
                    max_attempts=max_attempts,
                    available_at=now_jobs,
                    correlation_id=correlation_id,
                )
            )
            after_submits[intent_id] = (handler, after_cb)

        created_ids: list[uuid.UUID] = []
        if combined_cycle_write(using):
            ops = connection.ops
            users_table = ops.quote_name(type(user)._meta.db_table)
            jobs_table = ops.quote_name(JobIntent._meta.db_table)
            changed_db = ops.adapt_datetimefield_value(changed_at)
            consented_db = ops.adapt_datetimefield_value(user.newsletter_consented_at)
            now_db = ops.adapt_datetimefield_value(now_jobs)
            values_sql = ", ".join(["(%s, %s, %s, %s, %s, %s::integer)"] * len(intents))
            sql = (
                f"WITH updated_user AS ("
                f"UPDATE {users_table} SET "
                '"newsletter_subscribed" = TRUE, '
                '"newsletter_preference_changed_at" = %s, '
                '"newsletter_confirmation_sent_at" = NULL, '
                '"newsletter_consent_version" = %s, '
                '"newsletter_consent_source" = %s, '
                '"newsletter_consented_at" = %s '
                'WHERE "id" = %s AND NOT "newsletter_subscribed" '
                'RETURNING "id"'
                "), inserted_jobs AS ("
                f"INSERT INTO {jobs_table} ("
                '"id", "handler", "key_hash", "payload", "payload_hash", '
                '"status", "attempts", "max_attempts", "available_at", '
                '"lease_token", "lease_expires_at", "correlation_id", '
                '"external_id", "last_error", "created_at", "updated_at"'
                ") SELECT "
                'v."id"::uuid, v."handler", v."key_hash", v."payload"::jsonb, v."payload_hash", '
                '%s, 0, v."max_attempts", %s, '
                "NULL, NULL, %s, "
                "'', '', %s, %s "
                f"FROM (VALUES {values_sql}) AS v("
                '"id", "handler", "key_hash", "payload", "payload_hash", "max_attempts"'
                ") "
                "WHERE EXISTS (SELECT 1 FROM updated_user) "
                'ON CONFLICT ("key_hash") DO NOTHING '
                'RETURNING "id"::text'
                ') SELECT "id", pg_current_wal_insert_lsn()::text FROM inserted_jobs'
            )
            params: list[Any] = [
                changed_db,
                user.newsletter_consent_version,
                user.newsletter_consent_source,
                consented_db,
                user.pk,
                JobIntent.Status.PENDING,
                now_db,
                correlation_id,
                now_db,
                now_db,
            ]
            for intent in intents:
                params.extend(
                    [
                        str(intent.id),
                        intent.handler,
                        intent.key_hash,
                        json.dumps(intent.payload, sort_keys=True, separators=(",", ":")),
                        intent.payload_hash,
                        intent.max_attempts,
                    ]
                )
            with connection.cursor() as cursor:
                cursor.execute(sql, params)
                rows = cursor.fetchall()
                created_ids = [uuid.UUID(str(row[0])) for row in rows]
                if rows and rows[0][1]:
                    from accounts.session_store import _note_primary_autocommit_lsn

                    _note_primary_autocommit_lsn(connection, rows[0][1])
        else:
            from accounts.models import User

            updated = (
                User.objects.using(using)
                .filter(pk=user.pk, newsletter_subscribed=False)
                .update(
                    newsletter_subscribed=True,
                    newsletter_preference_changed_at=changed_at,
                    newsletter_confirmation_sent_at=None,
                    newsletter_consent_version=user.newsletter_consent_version,
                    newsletter_consent_source=user.newsletter_consent_source,
                    newsletter_consented_at=user.newsletter_consented_at,
                )
            )
            if updated:
                query = InsertQuery(JobIntent, on_conflict=OnConflict.IGNORE)
                query.insert_values(JobIntent._meta.concrete_fields, intents)
                ((ins_sql, ins_params),) = query.get_compiler(using=using).as_sql()
                pk_col = connection.ops.quote_name(JobIntent._meta.pk.column)
                with connection.cursor() as cursor:
                    cursor.execute(f"{ins_sql} RETURNING {pk_col}", ins_params)
                    for (raw_id,) in cursor.fetchall():
                        created_ids.append(
                            raw_id if isinstance(raw_id, uuid.UUID) else uuid.UUID(str(raw_id))
                        )
    except Exception as error:
        if connection.in_atomic_block:
            raise
        _fallback_user_only(error)
        return

    if not created_ids:
        return

    def _submit_created() -> None:
        for intent_id in created_ids:
            handler_name, after_cb = after_submits[intent_id]
            if handler_name in deferred_handlers or handler_name in parallel_handlers:
                continue
            _best_effort_submit(intent_id)
            if after_cb is not None:
                after_cb()

    if connection.in_atomic_block:
        transaction.on_commit(_submit_created, using=using, robust=True)
    else:
        _submit_created()


def _user_with_confirmed_registrations(user_id, *, using: str | None = None):
    """The account a link names, with its confirmed registration ids in the same read.

    On PostgreSQL one ``SELECT`` carries the ids as an array subquery, so the
    confirm click spends one read instead of two before its write.  Other
    databases return the user alone (``_confirmed_registration_ids`` unset)
    and the caller reads the ids separately.
    """

    from accounts.models import User
    from accounts.session_store import combined_cycle_write

    queryset = User.objects.all()
    if using:
        queryset = queryset.using(using)
    if combined_cycle_write("default"):
        from django.db.models import F, Func, JSONField, OuterRef, Subquery

        from courses.models.cohort import CourseRegistration

        queryset = queryset.annotate(
            _confirmed_registration_ids=Subquery(
                CourseRegistration.objects.filter(user_id=OuterRef("pk"), email_confirmed=True)
                .order_by()
                .values("user_id")
                .annotate(
                    ids=Func(F("pk"), function="jsonb_agg", output_field=JSONField()),
                )
                .values("ids"),
                output_field=JSONField(),
            )
        )
    return queryset.filter(pk=user_id).first()


def confirm_from_token(token: str, now=None):
    """Activate the subscription a confirm link names; return the user."""

    from core.db_router import replica_reads

    try:
        payload = signing.loads(token or "", salt=CONFIRM_SALT, max_age=CONFIRM_MAX_AGE_SECONDS)
    except signing.SignatureExpired as error:
        raise NewsletterConfirmError("expired") from error
    except signing.BadSignature as error:
        raise NewsletterConfirmError("invalid") from error
    user_id = payload.get("u")
    with replica_reads():
        user = _user_with_confirmed_registrations(user_id)
    if user is None and user_id is not None:
        # Lagging standby fallback so a brand-new account's click never 400s.
        user = _user_with_confirmed_registrations(user_id, using="default")
    if user is None or (user.email or "").lower() != payload.get("e"):
        raise NewsletterConfirmError("invalid")
    if not user.newsletter_subscribed:
        if hasattr(user, "_confirmed_registration_ids"):
            registration_ids = user._confirmed_registration_ids or []
        else:
            from courses.models.cohort import CourseRegistration

            # Pure read before the first write: rides the local standby even
            # if the browser carries an unrelated recent-write pin cookie.
            with replica_reads():
                registration_ids = list(
                    CourseRegistration.objects.filter(
                        user_id=user.pk, email_confirmed=True
                    ).values_list("pk", flat=True)
                )
        _activate_and_enqueue_confirmation(
            user,
            moment=now or timezone.now(),
            registration_ids=list(registration_ids),
        )
    return user


# The one switch for a member with no recorded newsletter decision: whether a
# course or event registration must tick the newsletter box.  Owner ruling
# 2026-09-02 (signed-in-home.md §8.4 / §13-Q1) keeps it required; spec 04
# ("marketing consent is never required") says optional.  Flip to False to
# make the box optional for undecided members.
UNDECIDED_REGISTRATION_CONSENT_REQUIRED = True


def _request_registrations_usable() -> bool:
    """Whether the request's memoized registration snapshot is current."""

    from core.db_router import request_has_written
    from core.request_cache import current_memo

    return current_memo() is not None and not request_has_written()


def has_newsletter_decision(user) -> bool:
    """Whether this account already answered the newsletter question.

    Owner direction (2026-12-06): a member who is already subscribed -- or who
    already said no -- is not asked again when registering for a course or an
    event, and registering never changes that answer.  An account has a
    decision when it is subscribed or a confirmation is pending, when it
    changed the preference itself (``newsletter_preference_changed_at``), or
    when an earlier course or event registration of its ticked the box.

    Known gap: an unsubscribe applied by the Mailchimp import (``bulk_update``,
    no stamp) on an account with no ticked registration is indistinguishable
    from "never asked", so that member still sees the box.
    """

    if user is None or not getattr(user, "is_authenticated", False):
        return False
    if newsletter_state(user) != STATE_OFF:
        return True
    if user.newsletter_preference_changed_at is not None:
        return True
    from community_base.events.models import EventRegistration
    from django.db.models import Q

    from courses.models.cohort import CourseRegistration

    email = (user.email or "").strip().lower()
    event_consent: bool | None = None
    if _request_registrations_usable():
        # The course page already loaded the reader's registrations (same
        # owner filter) once for this request; reuse them instead of a second
        # round trip (intake 8b1768de).
        from courses.services.learner_state import built_learner_state, learner_value_active

        if learner_value_active():
            from courses.services import viewer_state as _viewer_state

            built = built_learner_state(user)
            rows: Any = (
                built.registrations
                if built is not None
                else _viewer_state.viewer_registrations(user)
            )
            if any(row.accepted_newsletter for row in rows):
                return True
            # The course family page reads the event tick in the same batched
            # query as the registrations (intake 61a4d1af).
            event_consent = getattr(built, "event_newsletter_consent", None)
        else:
            from courses.services.viewer_state import viewer_registrations

            if any(row.accepted_newsletter for row in viewer_registrations(user)):
                return True
    else:
        identity = Q(user=user)
        if email:
            identity |= Q(email_normalized=email)
        if CourseRegistration.objects.filter(identity, accepted_newsletter=True).exists():
            return True
    if event_consent is not None:
        return event_consent
    event_identity = Q(user=user)
    if email:
        event_identity |= Q(normalized_email=email)
    return EventRegistration.objects.filter(event_identity, newsletter_consent=True).exists()


def registration_asks_newsletter(user) -> bool:
    """Whether a registration form shows the newsletter box to this visitor."""

    return not has_newsletter_decision(user)


def request_consent_in_flow_mail(user, *, source: str, now=None) -> str:
    """A ticked box whose confirm link travels in the flow's own email.

    For a flow that already sends the member one email (the survey's "your
    tree" email) and must not send a second ``newsletter-confirm`` message:
    an email + password account that already clicked its verification link
    is active at once, exactly as :func:`record_signup_email_choice`; anyone
    else is left pending and the caller puts :func:`confirm_url` in its mail.
    Returns the resulting state.
    """

    now = now or timezone.now()
    if email_signup_already_confirmed(user):
        _activate(user, now, source)
    else:
        user.newsletter_subscribed = False
        user.newsletter_confirmation_sent_at = now
        user.newsletter_consent_source = source
        user.newsletter_consent_version = ""
        user.newsletter_consented_at = None
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return newsletter_state(user)


def confirm_url(user) -> str:
    """The ``newsletter_confirm`` link for ``user`` (absolute, signed, 7 days)."""

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('newsletter_confirm')}?{urlencode({'token': confirmation_token(user)})}"


def activate_confirmed_consent(user, *, source: str, now=None) -> bool:
    """Activate a consent the caller's own confirmation click just proved.

    The click on a link we emailed to ``user.email`` is the double opt-in
    (email-verification-and-list-quality.md): the subscription is active and
    pushed to Relay.  An already-active subscription is left as it is, so a
    newsletter-only subscriber is never subscribed twice.  Returns whether
    anything changed.
    """

    if user.newsletter_subscribed:
        return False
    _activate(user, now or timezone.now(), source)
    user.save(update_fields=list(_FIELDS))
    _push_if_active(user)
    return True
