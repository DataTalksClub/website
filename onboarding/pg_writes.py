"""PostgreSQL data-modifying CTE helpers for the onboarding hot paths.

Coalesces sequential primary round trips inside ``complete_intent`` /
``_complete`` and ``start_intent`` into single PostgreSQL ``WITH`` statements
while keeping SQLite and edge-case fallbacks on the ordinary ORM path:

1. ``pg_lock_and_prepare_confirm``: locks ``PendingIntent``, upserts
   ``EmailVerification`` as confirmed, checks the three cascade queues,
   resolves the account (with ``LearnerProfile`` + existence flags), marks
   ``EmailAddress.verified = TRUE`` when safe, and activates newsletter
   consent on an existing account — all in **one** primary statement.
2. ``pg_complete_course_cte``: for a clean first-time ``course`` registration
   (both ``confirm`` and ``at_once``), writes the new ``User`` +
   ``IdentityState`` + ``EmailAddress`` (when creating an account), or locks
   ``EmailVerification`` + activates newsletter (when ``at_once``), writes
   ``LearnerProfile`` (insert or conditional update), inserts
   ``CourseRegistration``, updates/inserts ``PendingIntent`` as completed, and
   inserts all ``JobIntent`` rows — all in **one** primary statement.
3. ``pg_finish_intent_and_jobs``: for any other handler (``slack``, ``event``,
   ``download``, ``newsletter``, ``series``), combines the final
   ``PendingIntent`` save with the batched ``JobIntent`` inserts (including
   ``onboarding.send-followup``) in **one** primary statement.
4. ``pg_save_intent_and_queue_verify_mail``: in ``start_intent``, combines
   saving ``PendingIntent`` with inserting ``EmailDelivery`` and its
   ``cb_mail.deliver`` ``JobIntent`` in **one** primary statement.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from allauth.account.models import EmailAddress
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, connections, transaction
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery
from django.utils import timezone

from accounts.services import newsletter_consent

from .jobs import MailPolicy
from .models import PendingIntent
from .registry import ActionHandler, CompletionResult

logger = logging.getLogger(__name__)

#: Hex-encoded ``b"community-base-job-key-v1\\x00"`` prefix used by
#: ``community_base.jobs.dispatch.hash_key``.
_JOB_KEY_PREFIX_HEX = b"community-base-job-key-v1\x00".hex()


def is_postgres(using: str = DEFAULT_DB_ALIAS) -> bool:
    return bool(connections[using].vendor == "postgresql")


def _pg_job_key_hash_sql(raw_key_expr: str) -> str:
    return (
        f"encode(sha256(decode('{_JOB_KEY_PREFIX_HEX}', 'hex') || "
        f"convert_to({raw_key_expr}, 'UTF8')), 'hex')"
    )


def _pg_sha256_text_sql(text_expr: str) -> str:
    return f"encode(sha256(convert_to({text_expr}, 'UTF8')), 'hex')"


def _compile_insert(
    instance: Any,
    *,
    using: str = DEFAULT_DB_ALIAS,
    include_pk: bool = False,
    references: dict[str, str] | None = None,
    source: str | None = None,
    on_conflict: str = "",
    returning: str = "",
) -> tuple[str, list[Any]]:
    """Compile a model instance's ``INSERT`` using Django's ``InsertQuery``.

    Automatically preserves every field default, ``auto_now`` / ``auto_now_add``
    value, and field database adapter without hardcoding column lists.
    """

    connection = connections[using]
    quote = connection.ops.quote_name
    cls = type(instance)
    refs = references or {}
    fields = [field for field in cls._meta.concrete_fields if include_pk or not field.primary_key]
    value_fields = [field for field in fields if field.attname not in refs]
    query = InsertQuery(cls)
    query.insert_values(value_fields, [instance])
    ((sql, raw_params),) = query.get_compiler(using=using).as_sql()
    params = list(raw_params)
    _, values_part = sql.split(" VALUES (", 1)
    placeholders = values_part.removesuffix(")")
    columns = [quote(field.column) for field in value_fields]
    columns.extend(quote(cls._meta.get_field(name).column) for name in refs)
    table = quote(cls._meta.db_table)
    if source is not None:
        exprs = [placeholders, *refs.values()] if placeholders else list(refs.values())
        stmt = f"INSERT INTO {table} ({', '.join(columns)}) SELECT {', '.join(exprs)} FROM {source}"
    else:
        exprs = [placeholders, *refs.values()] if placeholders else list(refs.values())
        stmt = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(exprs)})"
    if on_conflict:
        stmt = f"{stmt} {on_conflict}"
    if returning:
        stmt = f"{stmt} RETURNING {returning}"
    return stmt, params


def _model_select_columns(
    model: Any,
    alias: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
    selected: tuple[str, ...] | None = None,
) -> tuple[str, list[str]]:
    quote = connections[using].ops.quote_name
    fields = (
        [model._meta.get_field(name) for name in selected]
        if selected is not None
        else list(model._meta.concrete_fields)
    )
    cols = ", ".join(f"{alias}.{quote(f.column)}" for f in fields)
    names = [f.attname for f in fields]
    return cols, names


def _hydrate_model(
    model: Any,
    names: list[str],
    values: tuple[Any, ...],
    *,
    using: str = DEFAULT_DB_ALIAS,
) -> Any:
    connection = connections[using]
    converted: list[Any] = []
    for name, value in zip(names, values, strict=True):
        field = model._meta.get_field(name)
        for converter in field.get_db_converters(connection):
            value = converter(value, field, connection)
        converted.append(value)
    return model.from_db(using, names, tuple(converted))


def pg_token_lookup(
    token_hash: str, *, using: str
) -> tuple[PendingIntent | None, tuple[Any, Any, bool] | None]:
    """Fetch the link and its promoted course offer in one standby read."""

    from courses.models.cohort import Cohort, Course, RegistrationCampaign
    from event_registrants.models import CohortSignupEvents

    connection = connections[using]
    quote = connection.ops.quote_name
    pi = quote(PendingIntent._meta.db_table)
    campaign = quote(RegistrationCampaign._meta.db_table)
    cohort = quote(Cohort._meta.db_table)
    family = quote(Course._meta.db_table)
    events = quote(CohortSignupEvents._meta.db_table)
    models = (
        (PendingIntent, pi, None),
        (RegistrationCampaign, "campaign", None),
        (Cohort, "cohort", ("id", "course", "slug", "title", "year", "visible")),
        (Course, "family", ("id", "slug", "title", "visible")),
    )
    selections = [
        _model_select_columns(model, alias, using=using, selected=fields)
        for model, alias, fields in models
    ]
    cols = ", ".join(column_list for column_list, _ in selections)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT {cols},
                   EXISTS (SELECT 1 FROM {events} WHERE cohort_id = cohort.id),
                   EXISTS (
                       SELECT 1 FROM {campaign} rival
                       JOIN {cohort} edition ON edition.id = rival.current_course_id
                       WHERE rival.is_active AND edition.visible
                         AND edition.course_id = family.id
                         AND (edition.year, edition.id, -rival.id)
                             > (cohort.year, cohort.id, -campaign.id)
                   )
            FROM {pi}
            LEFT JOIN {campaign} campaign ON {pi}.action = 'course'
                AND {pi}.completed_at IS NULL
                AND campaign.slug = {pi}.context->>'campaign' AND campaign.is_active
            LEFT JOIN {cohort} cohort ON cohort.id = campaign.current_course_id
            LEFT JOIN {family} family ON family.id = cohort.course_id
            WHERE {pi}.token_hash = %s
            """,
            [token_hash],
        )
        row = cursor.fetchone()
    if row is None:
        return None, None

    objects: list[Any] = []
    start = 0
    for (model, _, _), (_, names) in zip(models, selections, strict=True):
        end = start + len(names)
        obj = _hydrate_model(model, names, row[start:end], using=using) if row[start] else None
        objects.append(obj)
        start = end
    intent, offer, edition, host = objects
    if offer is None:
        return intent, None
    offer.current_course = edition
    if edition is not None:
        edition.course = host
    if not getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
        host = None
    elif not (edition and edition.visible and host and host.visible and not row[start + 1]):
        # The family can still bind via a published registration URL.
        return intent, None
    return intent, (offer, host, bool(row[start]))


# ---- Phase 1: Confirm lock + EmailVerification + account prep -------------


@dataclass
class PgConfirmPrep:
    intent: PendingIntent
    already_done: bool
    expired: bool
    changed: bool
    has_wait_reg: bool
    has_wait_pcr: bool
    has_wait_seat: bool
    user: Any | None
    ambiguous: bool
    username_taken: bool
    queue_survey_certificate: bool
    newsletter_activated_in_cte: bool
    has_enrollments: bool
    has_user_registrations: bool
    has_slack_application: bool
    has_campaign_registration: bool


def pg_lock_and_prepare_confirm(
    intent: PendingIntent,
    *,
    handler: ActionHandler,
    now: datetime,
    newsletter_source: str,
    using: str = DEFAULT_DB_ALIAS,
) -> PgConfirmPrep | None:
    """Lock ``intent``, confirm ``EmailVerification``, check cascades, and prep account in 1 SQL.

    Returns ``None`` on non-PostgreSQL backends. Raises ``IntentError('invalid')``
    if the locked intent row does not match ``(pk, token_hash)``.
    """

    if not is_postgres(using):
        return None

    from community_base.events.models import EventRegistration
    from django.contrib.auth import get_user_model

    from accounts.identity_values import normalize_account_email
    from accounts_ext.models import IdentityState
    from courses.models.cohort import CourseRegistration, Enrollment, RegistrationCampaign
    from courses.models.email_verification import EmailVerification
    from courses.models.learner_profile import LearnerProfile
    from courses.models.pending_registration import PendingCourseRegistration
    from courses.registration_confirmation import EMAIL_CONFIRMATION_TOKEN_TTL_DAYS
    from slack_access.models import Application
    from surveys.models import SurveyResponse

    from .services import IntentError

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    User = get_user_model()

    pi_table = quote(PendingIntent._meta.db_table)
    ev_table = quote(EmailVerification._meta.db_table)
    user_table = quote(User._meta.db_table)
    lp_table = quote(LearnerProfile._meta.db_table)
    ea_table = quote(EmailAddress._meta.db_table)
    id_table = quote(IdentityState._meta.db_table)
    cr_table = quote(CourseRegistration._meta.db_table)
    pcr_table = quote(PendingCourseRegistration._meta.db_table)
    camp_table = quote(RegistrationCampaign._meta.db_table)
    er_table = quote(EventRegistration._meta.db_table)
    enr_table = quote(Enrollment._meta.db_table)
    app_table = quote(Application._meta.db_table)
    sr_table = quote(SurveyResponse._meta.db_table)

    pi_cols, pi_names = _model_select_columns(PendingIntent, "li", using=using)
    u_cols, u_names = _model_select_columns(User, "u", using=using)
    lp_cols, lp_names = _model_select_columns(LearnerProfile, "lp", using=using)

    stamped = ops.adapt_datetimefield_value(now)
    reg_cutoff = ops.adapt_datetimefield_value(
        now - timedelta(days=EMAIL_CONFIRMATION_TOKEN_TTL_DAYS)
    )
    ev_method = EmailVerification.Method.ONBOARDING_LINK
    pending_seat_status = EventRegistration.Status.PENDING_VERIFICATION
    can_activate_nl = not handler.owns_newsletter_consent
    nl_version = settings.SIGNUP_NEWSLETTER_CONSENT_VERSION

    # Older registrations in other campaigns do not prevent a new signup.
    # Use the same user-or-address ownership rule as registration_flow.
    def campaign_registration(owner: str) -> str:
        return f"""EXISTS(
            SELECT 1 FROM {cr_table} cr
            JOIN {camp_table} camp ON camp.id = cr.campaign_id
            WHERE li.action = 'course' AND camp.slug = li.context->>'campaign'
              AND (cr.user_id = {owner} OR cr.email_normalized = li.email_normalized)
        )"""

    def add_missing_address(owner: str, source: str) -> str:
        # A newly created verified row does not trigger the survey update
        # receiver. Only an existing matching row takes the UPDATE above.
        return f"""INSERT INTO {ea_table} (user_id, email, verified, "primary")
            SELECT {owner}, li.email_normalized, TRUE, NOT EXISTS (
                SELECT 1 FROM {ea_table} ea WHERE ea.user_id = {owner} AND ea."primary"
            )
            FROM {source}
            WHERE EXISTS (SELECT 1 FROM confirmed_ev)
              AND NOT EXISTS (
                  SELECT 1 FROM {ea_table} ea
                  WHERE ea.user_id = {owner} AND UPPER(ea.email) = UPPER(li.email_normalized)
              )
        """

    if intent.user_id is not None:
        sql = f"""
        WITH
        locked_intent AS (
            SELECT pi.*
            FROM {pi_table} pi
            WHERE pi.id = %s AND pi.token_hash = %s
            FOR UPDATE
        ),
        confirmed_ev AS (
            INSERT INTO {ev_table} (
                email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at
            )
            SELECT li.email_normalized, NULL, %s, %s, %s, %s
            FROM locked_intent li
            JOIN {user_table} u ON u.id = li.user_id
            WHERE li.completed_at IS NULL
              AND li.expires_at > %s
              AND LOWER(TRIM(COALESCE(u.email, ''))) = li.email_normalized
            ON CONFLICT (email_normalized) DO UPDATE SET
                confirmed_at = COALESCE({ev_table}.confirmed_at, excluded.confirmed_at),
                confirmed_by = CASE
                    WHEN {ev_table}.confirmed_at IS NULL THEN excluded.confirmed_by
                    ELSE {ev_table}.confirmed_by
                END,
                updated_at = CASE
                    WHEN {ev_table}.confirmed_at IS NULL THEN excluded.updated_at
                    ELSE {ev_table}.updated_at
                END
            RETURNING email_normalized
        ),
        verified_email AS (
            UPDATE {ea_table}
            SET verified = TRUE
            WHERE id = (
                SELECT ea.id
                FROM {ea_table} ea
                JOIN locked_intent li
                  ON ea.user_id = li.user_id AND UPPER(ea.email) = UPPER(li.email_normalized)
                WHERE EXISTS (SELECT 1 FROM confirmed_ev)
                  AND NOT EXISTS (
                      SELECT 1 FROM {ea_table} ea2
                      WHERE ea2.user_id = li.user_id
                        AND UPPER(ea2.email) = UPPER(li.email_normalized)
                        AND ea2.verified
                  )
                ORDER BY ea.id
                LIMIT 1
            )
            RETURNING id
        ),
        added_email AS ({add_missing_address("li.user_id", "locked_intent li")}),
        activated_nl AS (
            UPDATE {user_table}
            SET newsletter_subscribed = TRUE,
                newsletter_preference_changed_at = %s,
                newsletter_confirmation_sent_at = NULL,
                newsletter_consent_version = %s,
                newsletter_consented_at = %s,
                newsletter_consent_source = %s
            FROM locked_intent li
            WHERE {user_table}.id = li.user_id
              AND EXISTS (SELECT 1 FROM confirmed_ev)
              AND li.newsletter_consent = TRUE
              AND %s = TRUE
              AND NOT {user_table}.newsletter_subscribed
            RETURNING {user_table}.id
        )
        SELECT
            {pi_cols},
            {u_cols},
            {lp_cols},
            EXISTS(SELECT 1 FROM activated_nl),
            EXISTS(
                SELECT 1 FROM {cr_table} cr
                WHERE cr.email_normalized = li.email_normalized
                  AND NOT cr.email_confirmed
                  AND cr.email_confirmation_sent_at >= %s
            ),
            EXISTS(
                SELECT 1 FROM {pcr_table} pcr
                JOIN {camp_table} c ON c.id = pcr.campaign_id
                WHERE pcr.email_normalized = li.email_normalized
                  AND pcr.completed_at IS NULL
                  AND pcr.expires_at > %s
                  AND c.is_active
            ),
            EXISTS(
                SELECT 1 FROM {er_table} er
                WHERE er.normalized_email = li.email_normalized
                  AND er.status = %s
                  AND er.verification_expires_at > %s
            ),
            EXISTS(SELECT 1 FROM {enr_table} e WHERE e.student_id = li.user_id),
            EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.email_normalized = li.email_normalized),
            EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.user_id = li.user_id),
            EXISTS(SELECT 1 FROM {app_table} a WHERE a.user_id = li.user_id),
            {campaign_registration("li.user_id")}
        FROM locked_intent li
        LEFT JOIN {user_table} u ON u.id = li.user_id
        LEFT JOIN {lp_table} lp ON lp.user_id = li.user_id
        """
        params: list[Any] = [
            intent.pk,
            intent.token_hash,
            stamped,
            ev_method,
            stamped,
            stamped,
            stamped,
            stamped,
            nl_version,
            stamped,
            newsletter_source,
            can_activate_nl,
            reg_cutoff,
            stamped,
            pending_seat_status,
            stamped,
        ]
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
        if row is None:
            raise IntentError("invalid")
        n_pi = len(pi_names)
        n_u = len(u_names)
        n_lp = len(lp_names)
        locked = _hydrate_model(PendingIntent, pi_names, row[:n_pi], using=using)
        u_vals = row[n_pi : n_pi + n_u]
        lp_vals = row[n_pi + n_u : n_pi + n_u + n_lp]
        (
            nl_activated,
            has_wait_reg,
            has_wait_pcr,
            has_wait_seat,
            has_enrollments,
            has_email_regs,
            has_user_regs,
            has_slack_app,
            has_campaign_reg,
        ) = row[n_pi + n_u + n_lp :]
        user = _hydrate_model(User, u_names, u_vals, using=using) if u_vals[0] is not None else None
        if user is not None:
            if nl_activated:
                newsletter_consent._activate(user, now, newsletter_source)
                user.newsletter_preference_changed_at = now
                user._loaded_newsletter_subscribed = True
            profile = (
                _hydrate_model(LearnerProfile, lp_names, lp_vals, using=using)
                if lp_vals[0] is not None
                else None
            )
            LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
            PendingIntent.user.field.set_cached_value(locked, user)
        already_done = locked.completed_at is not None
        expired = not already_done and locked.expires_at <= now
        changed = (
            not already_done
            and not expired
            and (user is None or (user.email or "").strip().lower() != locked.email_normalized)
        )
        locked._ob_user_enrolled = bool(has_enrollments)
        locked._ob_email_reg = bool(has_email_regs)
        locked._ob_user_reg = bool(has_user_regs)
        return PgConfirmPrep(
            intent=locked,
            already_done=already_done,
            expired=expired,
            changed=changed,
            has_wait_reg=bool(has_wait_reg),
            has_wait_pcr=bool(has_wait_pcr),
            has_wait_seat=bool(has_wait_seat),
            user=user,
            ambiguous=False,
            username_taken=False,
            queue_survey_certificate=False,
            newsletter_activated_in_cte=bool(nl_activated),
            has_enrollments=bool(has_enrollments),
            has_user_registrations=bool(has_user_regs),
            has_slack_application=bool(has_slack_app),
            has_campaign_registration=bool(has_campaign_reg),
        )

    # Signed-out start (intent.user_id IS NULL): lock intent, confirm EV,
    # check cascades, and resolve matching user(s) + username availability in 1 SQL.
    norm = normalize_account_email(intent.email_normalized)
    if norm is None:
        raise IntentError("ambiguous")
    base = re.sub(r"[^a-z0-9._-]", "", norm.split("@", 1)[0].lower())[:120] or "member"
    address_source = "locked_intent li CROSS JOIN single_email_user su"

    sql = f"""
    WITH
    locked_intent AS (
        SELECT pi.*
        FROM {pi_table} pi
        WHERE pi.id = %s AND pi.token_hash = %s
        FOR UPDATE
    ),
    confirmed_ev AS (
        INSERT INTO {ev_table} (
            email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at
        )
        SELECT li.email_normalized, NULL, %s, %s, %s, %s
        FROM locked_intent li
        WHERE li.completed_at IS NULL
          AND li.expires_at > %s
        ON CONFLICT (email_normalized) DO UPDATE SET
            confirmed_at = COALESCE({ev_table}.confirmed_at, excluded.confirmed_at),
            confirmed_by = CASE
                WHEN {ev_table}.confirmed_at IS NULL THEN excluded.confirmed_by
                ELSE {ev_table}.confirmed_by
            END,
            updated_at = CASE
                WHEN {ev_table}.confirmed_at IS NULL THEN excluded.updated_at
                ELSE {ev_table}.updated_at
            END
        RETURNING email_normalized
    ),
    email_ids AS (
        SELECT ea.user_id AS uid FROM {ea_table} ea WHERE UPPER(ea.email) = UPPER(%s)
        UNION
        SELECT u.id AS uid FROM {user_table} u WHERE UPPER(u.email) = UPPER(%s)
        UNION
        SELECT idst.user_id AS uid FROM {id_table} idst WHERE idst.normalized_email = %s
    ),
    candidate_ids AS (
        SELECT uid, TRUE AS matched_email FROM email_ids
        UNION
        SELECT u.id AS uid, FALSE AS matched_email
        FROM {user_table} u
        WHERE UPPER(u.username) = UPPER(%s)
          AND u.id NOT IN (SELECT uid FROM email_ids)
    ),
    single_email_user AS (
        SELECT uid FROM email_ids
        WHERE (SELECT COUNT(*) FROM email_ids) = 1
    ),
    verified_email AS (
        UPDATE {ea_table}
        SET verified = TRUE
        WHERE id = (
            SELECT ea.id
            FROM {ea_table} ea
            JOIN single_email_user su ON ea.user_id = su.uid
            WHERE EXISTS (SELECT 1 FROM confirmed_ev)
              AND UPPER(ea.email) = UPPER(%s)
              AND NOT EXISTS (
                  SELECT 1 FROM {ea_table} ea2
                  WHERE ea2.user_id = su.uid
                    AND UPPER(ea2.email) = UPPER(%s)
                    AND ea2.verified
              )
            ORDER BY ea.id
            LIMIT 1
        )
        RETURNING id
    ),
    added_email AS ({add_missing_address("su.uid", address_source)}),
    activated_nl AS (
        UPDATE {user_table}
        SET newsletter_subscribed = TRUE,
            newsletter_preference_changed_at = %s,
            newsletter_confirmation_sent_at = NULL,
            newsletter_consent_version = %s,
            newsletter_consented_at = %s,
            newsletter_consent_source = %s
        FROM locked_intent li, single_email_user su
        WHERE {user_table}.id = su.uid
          AND EXISTS (SELECT 1 FROM confirmed_ev)
          AND li.newsletter_consent = TRUE
          AND %s = TRUE
          AND NOT {user_table}.newsletter_subscribed
        RETURNING {user_table}.id
    )
    SELECT
        {pi_cols},
        {u_cols},
        {lp_cols},
        COALESCE(c.matched_email, FALSE),
        EXISTS(SELECT 1 FROM verified_email) AND EXISTS(
            SELECT 1 FROM {sr_table} sr
            WHERE sr.user_id = u.id AND sr.certificate_requested = TRUE
        ),
        EXISTS(SELECT 1 FROM activated_nl),
        EXISTS(
            SELECT 1 FROM {cr_table} cr
            WHERE cr.email_normalized = li.email_normalized
              AND NOT cr.email_confirmed
              AND cr.email_confirmation_sent_at >= %s
        ),
        EXISTS(
            SELECT 1 FROM {pcr_table} pcr
            JOIN {camp_table} camp ON camp.id = pcr.campaign_id
            WHERE pcr.email_normalized = li.email_normalized
              AND pcr.completed_at IS NULL
              AND pcr.expires_at > %s
              AND camp.is_active
        ),
        EXISTS(
            SELECT 1 FROM {er_table} er
            WHERE er.normalized_email = li.email_normalized
              AND er.status = %s
              AND er.verification_expires_at > %s
        ),
        EXISTS(SELECT 1 FROM {enr_table} e WHERE e.student_id = u.id),
        EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.email_normalized = li.email_normalized),
        EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.user_id = u.id),
        EXISTS(SELECT 1 FROM {app_table} a WHERE a.user_id = u.id),
        {campaign_registration("CASE WHEN c.matched_email THEN u.id END")}
    FROM locked_intent li
    LEFT JOIN candidate_ids c ON TRUE
    LEFT JOIN {user_table} u ON u.id = c.uid
    LEFT JOIN {lp_table} lp ON lp.user_id = u.id
    ORDER BY u.id
    """
    params = [
        intent.pk,
        intent.token_hash,
        stamped,
        ev_method,
        stamped,
        stamped,
        stamped,
        norm,
        norm,
        norm,
        base,
        norm,
        norm,
        stamped,
        nl_version,
        stamped,
        newsletter_source,
        can_activate_nl,
        reg_cutoff,
        stamped,
        pending_seat_status,
        stamped,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        rows = cursor.fetchall()
    if not rows:
        raise IntentError("invalid")

    n_pi = len(pi_names)
    n_u = len(u_names)
    n_lp = len(lp_names)
    first = rows[0]
    locked = _hydrate_model(PendingIntent, pi_names, first[:n_pi], using=using)

    email_matches: list[tuple[Any, tuple[Any, ...]]] = []
    username_taken = False
    for r in rows:
        u_vals = r[n_pi : n_pi + n_u]
        if u_vals[0] is None:
            continue
        user_obj = _hydrate_model(User, u_names, u_vals, using=using)
        lp_vals = r[n_pi + n_u : n_pi + n_u + n_lp]
        profile = (
            _hydrate_model(LearnerProfile, lp_names, lp_vals, using=using)
            if lp_vals[0] is not None
            else None
        )
        LearnerProfile.user.field.remote_field.set_cached_value(user_obj, profile)
        tail = r[n_pi + n_u + n_lp :]
        if tail[0]:  # matched_email
            email_matches.append((user_obj, tail))
        if (user_obj.username or "").lower() == base.lower():
            username_taken = True

    user, tail = email_matches[0] if len(email_matches) == 1 else (None, first[n_pi + n_u + n_lp :])
    (
        _matched,
        survey_certificate,
        nl_activated,
        has_wait_reg,
        has_wait_pcr,
        has_wait_seat,
        has_enrollments,
        has_email_regs,
        has_user_regs,
        has_slack_app,
        has_campaign_reg,
    ) = tail
    already_done = locked.completed_at is not None
    locked._ob_email_reg = bool(has_email_regs)
    if user is not None and nl_activated:
        newsletter_consent._activate(user, now, newsletter_source)
        user.newsletter_preference_changed_at = now
        user._loaded_newsletter_subscribed = True
    return PgConfirmPrep(
        intent=locked,
        already_done=already_done,
        expired=not already_done and locked.expires_at <= now,
        changed=False,
        has_wait_reg=bool(has_wait_reg),
        has_wait_pcr=bool(has_wait_pcr),
        has_wait_seat=bool(has_wait_seat),
        user=user,
        ambiguous=len(email_matches) > 1,
        username_taken=username_taken,
        queue_survey_certificate=bool(user is not None and survey_certificate),
        newsletter_activated_in_cte=bool(user is not None and nl_activated),
        has_enrollments=bool(user is not None and has_enrollments),
        has_user_registrations=bool(user is not None and has_user_regs),
        has_slack_application=bool(user is not None and has_slack_app),
        has_campaign_registration=bool(has_campaign_reg),
    )


# ---- Phase 2: Single-CTE course completion (confirm & at_once) ------------


def try_pg_complete_course_cte(
    *,
    intent: PendingIntent,
    user: Any | None,
    create_user: bool,
    username: str,
    proven: bool,
    now: datetime,
    will_login: bool,
    newsletter_source: str,
    activate_newsletter_in_cte: bool,
    queue_newsletter_job: bool,
    lock_address_in_cte: bool,
    has_enrollments: bool,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, CompletionResult] | None:
    """Complete a clean first-time ``course`` registration + intent + jobs in 1 SQL CTE.

    Returns ``(user, CompletionResult)`` on success, or ``None`` when the
    campaign has closed. The caller handles existing registrations.
    """

    if not is_postgres(using):
        return None

    from community_base.jobs.dispatch import _best_effort_submit
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    from accounts.services.newsletter_relay import (
        CHECKED_CONSENT_HANDLER,
    )
    from accounts.services.newsletter_relay import (
        MAX_ATTEMPTS as NL_MAX_ATTEMPTS,
    )
    from accounts.services.newsletter_relay import (
        _stamp as nl_stamp,
    )
    from accounts.signals import record_user_created
    from accounts_ext.models import IdentityState
    from core.request_cache import current_memo
    from courses.models.cohort import CourseRegistration
    from courses.models.email_verification import EmailVerification
    from courses.models.learner_profile import LearnerProfile, learner_profile_for
    from courses.services import registration_flow as flow
    from courses.services import self_paced
    from courses.services.invite_links import attribute_remembered_invite
    from courses.services.learner_state import bump_learner_state
    from courses.services.member_home_cache import forget_member_home, note_user_created_in_request
    from event_registrants.signup_events import (
        HANDLER as SIGNUP_EVENTS_HANDLER,
    )
    from event_registrants.signup_events import (
        MAX_ATTEMPTS as SIGNUP_EVENTS_MAX_ATTEMPTS,
    )
    from event_registrants.signup_events import (
        cohort_has_signup_events,
    )
    from slack_access.request_details import PROFILE_FIELDS

    from .handlers.course import (
        INVITE_KEY,
        SOURCE_KEY,
        _campaign,
        _course_title,
        _registration_memo_key,
        course_page_path,
    )
    from .partners import run_partner_hooks
    from .services import _mark_new_user_skip, profile_step_values

    context = intent.context or {}
    payload = {
        key: value
        for key, value in (intent.answers or {}).items()
        if key in flow.PAYLOAD_KEYS and key != "accepted_newsletter"
    }
    try:
        campaign = _campaign(context)
    except ValidationError:
        return None

    payload["accepted_newsletter"] = intent.newsletter_consent
    raw_source = context.get(SOURCE_KEY)
    source = raw_source if isinstance(raw_source, str) else ""
    page = course_page_path(campaign)
    title = _course_title(campaign)
    if flow.campaign_requires_approval(campaign):
        message = (
            f"Thanks, your application for {title} is in. We review every application "
            "and email you once it is reviewed."
        )
    else:
        message = f"You're registered for {title}. We emailed you the details."
    result = CompletionResult(url=f"{page}#register", message=message, followup=False)

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    User = get_user_model()
    stamped = ops.adapt_datetimefield_value(now)

    ctes: list[str] = []
    params: list[Any] = []

    # 1. Optional address lock (at_once path)
    if lock_address_in_cte:
        ev_table = quote(EmailVerification._meta.db_table)
        ctes.append(
            f"locked_ev AS ("
            f"INSERT INTO {ev_table} "
            f"(email_normalized, requested_at, confirmed_at, confirmed_by, created_at, updated_at) "
            f"VALUES (%s, NULL, NULL, '', %s, %s) "
            f"ON CONFLICT (email_normalized) DO UPDATE SET "
            f"email_normalized = {ev_table}.email_normalized "
            f"RETURNING id)"
        )
        params.extend([intent.email_normalized, stamped, stamped])

    # 2. User (create new user + IdentityState + EmailAddress, OR existing user)
    if create_user:
        new_user = User(email=intent.email_normalized, username=username, first_name="")
        new_user.set_unusable_password()
        if activate_newsletter_in_cte:
            newsletter_consent._activate(new_user, now, newsletter_source)
        if will_login:
            new_user.last_login = now
        u_sql, u_params = _compile_insert(new_user, using=using, returning="id")
        ctes.append(f"u_row AS ({u_sql})")
        params.extend(u_params)

        ident = IdentityState(normalized_email=intent.email_normalized)
        id_sql, id_params = _compile_insert(
            ident, using=using, references={"user_id": "id"}, source="u_row"
        )
        ctes.append(f"new_ident AS ({id_sql})")
        params.extend(id_params)

        ea = EmailAddress(email=intent.email_normalized, verified=True, primary=True)
        ea_sql, ea_params = _compile_insert(
            ea, using=using, references={"user_id": "id"}, source="u_row"
        )
        ctes.append(f"new_ea AS ({ea_sql})")
        params.extend(ea_params)

        user_obj: Any = new_user
        existing_profile = None
    else:
        assert user is not None
        user_obj = user
        if activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
            newsletter_consent._activate(user_obj, now, newsletter_source)
            user_obj.newsletter_preference_changed_at = now
            user_obj._loaded_newsletter_subscribed = True
            u_table = quote(User._meta.db_table)
            ctes.append(
                f"upd_nl AS ("
                f"UPDATE {u_table} SET "
                f"newsletter_subscribed = TRUE, "
                f"newsletter_preference_changed_at = %s, "
                f"newsletter_confirmation_sent_at = NULL, "
                f"newsletter_consent_version = %s, "
                f"newsletter_consented_at = %s, "
                f"newsletter_consent_source = %s "
                f"WHERE id = %s RETURNING id)"
            )
            params.extend(
                [
                    stamped,
                    settings.SIGNUP_NEWSLETTER_CONSENT_VERSION,
                    stamped,
                    newsletter_source,
                    user_obj.pk,
                ]
            )
        existing_profile = learner_profile_for(user_obj)

    # 3. LearnerProfile (insert if absent, update if changed, skip if unchanged)
    profile_step = profile_step_values(intent)
    no_profile = existing_profile is None
    overwrite_profile = intent.user_id is not None or no_profile
    profile_values: dict[str, Any] = {
        "certificate_name": (payload.get("name") or "").strip(),
        "country": payload.get("country") or "",
        "region": flow.region_for_country(payload.get("country") or ""),
        "registration_role": payload.get("role") or "",
        "company_name": (payload.get("company_name") or "").strip(),
    }
    for name in PROFILE_FIELDS:
        step_val = str(profile_step.get(name) or "").strip()
        if step_val:
            profile_values[name] = step_val
    # Also fold any extra entrance fields _save_profile_step would apply
    entrance = intent.entrance or {}
    entrance_has_bio = bool(str(entrance.get("about_me") or "").strip())

    profile_written = False
    if no_profile:
        lp_fields = {k: v for k, v in profile_values.items() if v}
        if overwrite_profile:
            lp_fields["profile_confirmed_at"] = now
        new_profile = LearnerProfile(**lp_fields)
        if create_user:
            lp_sql, lp_params = _compile_insert(
                new_profile,
                using=using,
                references={"user_id": "id"},
                source="u_row",
                returning="id",
            )
        else:
            new_profile.user_id = user_obj.pk
            lp_sql, lp_params = _compile_insert(new_profile, using=using, returning="id")
        ctes.append(f"lp_row AS ({lp_sql})")
        params.extend(lp_params)
        effective_profile: LearnerProfile = new_profile
        profile_written = True
    else:
        assert existing_profile is not None
        changed_fields: list[str] = []
        for field_name, val in profile_values.items():
            if not val:
                continue
            if overwrite_profile or not (getattr(existing_profile, field_name) or "").strip():
                if getattr(existing_profile, field_name) != val:
                    setattr(existing_profile, field_name, val)
                    changed_fields.append(field_name)
        if overwrite_profile:
            existing_profile.profile_confirmed_at = now
            changed_fields.append("profile_confirmed_at")
        if entrance_has_bio:
            fill_only = intent.user_id is None
            for name in PROFILE_FIELDS:
                if name not in entrance:
                    continue
                new_val = str(entrance[name] or "").strip()
                cur_val = str(getattr(existing_profile, name, "") or "")
                if fill_only and (cur_val.strip() or not new_val):
                    continue
                if new_val != cur_val:
                    setattr(existing_profile, name, new_val)
                    changed_fields.append(name)
        changed_unique = list(dict.fromkeys(changed_fields))
        if changed_unique:
            lp_table = quote(LearnerProfile._meta.db_table)
            set_clauses: list[str] = []
            upd_params: list[Any] = []
            for fname in changed_unique:
                field: Any = LearnerProfile._meta.get_field(fname)
                set_clauses.append(f"{quote(field.column)} = %s")
                upd_params.append(
                    field.get_db_prep_save(getattr(existing_profile, fname), connection)
                )
            ctes.append(
                f"lp_row AS (UPDATE {lp_table} SET {', '.join(set_clauses)} "
                f"WHERE id = %s RETURNING id)"
            )
            params.extend(upd_params)
            params.append(existing_profile.pk)
            profile_written = True
        effective_profile = existing_profile

    # Cache effective_profile in memory before _build_registration so it reads profile columns
    LearnerProfile.user.field.remote_field.set_cached_value(user_obj, effective_profile)

    # 4. CourseRegistration INSERT
    registration = flow._build_registration(
        campaign, user_obj, intent.email, payload, False, source=source
    )
    registration.email_normalized = (registration.email or "").strip().lower()
    if registration.course_id is None:
        registration.course = campaign.current_course
    registration.email_confirmed = True
    registration.email_confirmation_confirmed_at = now
    if create_user:
        reg_sql, reg_params = _compile_insert(
            registration, using=using, references={"user_id": "id"}, source="u_row", returning="id"
        )
    else:
        registration.user = user_obj
        reg_sql, reg_params = _compile_insert(registration, using=using, returning="id")
    ctes.append(f"reg_row AS ({reg_sql})")
    params.extend(reg_params)

    # 5. PendingIntent UPDATE (confirm) or INSERT (at_once)
    intent.completed_at = now
    intent.verified_at = now if proven else None
    intent.result_url = result.url[:500]
    intent.result_message = result.message[:500]
    intent.entrance = {}
    intent.answers = {}
    pi_table = quote(PendingIntent._meta.db_table)
    if intent.pk is None:
        intent.user = user_obj
        pi_sql, pi_params = _compile_insert(intent, using=using, returning="id")
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    else:
        if create_user:
            ctes.append(
                f"pi_row AS ("
                f"UPDATE {pi_table} SET "
                f"user_id = u_row.id, completed_at = %s, verified_at = %s, "
                f"result_url = %s, result_message = %s, "
                f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
                f"FROM u_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
            )
            params.extend(
                [
                    stamped,
                    stamped if proven else None,
                    intent.result_url,
                    intent.result_message,
                    intent.pk,
                ]
            )
        else:
            intent.user = user_obj
            ctes.append(
                f"pi_row AS ("
                f"UPDATE {pi_table} SET "
                f"user_id = %s, completed_at = %s, verified_at = %s, "
                f"result_url = %s, result_message = %s, "
                f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
                f"WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
            )
            params.extend(
                [
                    user_obj.pk,
                    stamped,
                    stamped if proven else None,
                    intent.result_url,
                    intent.result_message,
                    intent.pk,
                ]
            )

    # 6. JobIntent INSERT (all 1-3 jobs in one UNION ALL INSERT ... ON CONFLICT DO NOTHING)
    corr_id = current_context().correlation_id or ""
    job_now_dt = timezone.now()
    job_selects: list[str] = []
    job_params: list[Any] = []
    job_ids: list[uuid.UUID] = []

    def _job_select(
        *,
        job_id: uuid.UUID,
        handler_name: str,
        max_attempts: int,
        key_expr: str,
        payload_expr: str,
        payload_text_expr: str,
        source_sql: str | None,
    ) -> tuple[str, str, list[Any]]:
        ji = JobIntent(
            id=job_id,
            handler=handler_name,
            key_hash="__placeholder__",
            payload={},
            payload_hash="__placeholder__",
            max_attempts=max_attempts,
            available_at=job_now_dt,
            correlation_id=corr_id,
        )
        refs = {
            "key_hash": _pg_job_key_hash_sql(key_expr),
            "payload": payload_expr,
            "payload_hash": _pg_sha256_text_sql(payload_text_expr),
            "lease_token": "NULL::uuid",
            "lease_expires_at": "NULL::timestamptz",
        }
        ins_sql, ins_params = _compile_insert(
            ji,
            using=using,
            include_pk=True,
            references=refs,
            source=source_sql,
        )
        # Extract the SELECT (or VALUES) part so multiple jobs can be UNION ALL'd
        prefix, body = ins_sql.split(") ", 1)
        if body.startswith("VALUES ("):
            body = "SELECT " + body.removeprefix("VALUES (").removesuffix(")")
        return f"{prefix})", body, ins_params

    # 6a. courses.registration_created
    get_job_handler(flow.REGISTRATION_CREATED_HANDLER)
    reg_job_id = uuid.uuid4()
    job_ids.append(reg_job_id)
    reg_key_expr = "'registration-created:' || reg_row.id::text"
    reg_payload_text = '\'{"kind":"registered","registration_id":\' || reg_row.id::text || \'}\''
    job_ins_head, sel_sql, sel_params = _job_select(
        job_id=reg_job_id,
        handler_name=flow.REGISTRATION_CREATED_HANDLER,
        max_attempts=flow.REGISTRATION_CREATED_MAX_ATTEMPTS,
        key_expr=reg_key_expr,
        payload_expr=(
            f"jsonb_build_object('kind', '{flow.REGISTERED_KIND}', 'registration_id', reg_row.id)"
        ),
        payload_text_expr=reg_payload_text,
        source_sql="reg_row",
    )
    job_selects.append(sel_sql)
    job_params.extend(sel_params)

    # 6b. event_registrants.cohort_signup_events (when confirmed signup & cohort has signup events)
    is_confirmed_signup = bool(
        (create_user or registration.user_id)
        and registration.course_id
        and registration.email_confirmed
        and registration.status == CourseRegistration.Status.APPROVED
    )
    if is_confirmed_signup and cohort_has_signup_events(registration.course_id):
        get_job_handler(SIGNUP_EVENTS_HANDLER)
        ev_job_id = uuid.uuid4()
        job_ids.append(ev_job_id)
        ev_key_expr = "'cohort-signup-events:' || reg_row.id::text || ':confirmed'"
        ev_payload_text = "'{\"registration_id\":' || reg_row.id::text || '}'"
        _, sel_sql, sel_params = _job_select(
            job_id=ev_job_id,
            handler_name=SIGNUP_EVENTS_HANDLER,
            max_attempts=SIGNUP_EVENTS_MAX_ATTEMPTS,
            key_expr=ev_key_expr,
            payload_expr="jsonb_build_object('registration_id', reg_row.id)",
            payload_text_expr=ev_payload_text,
            source_sql="reg_row",
        )
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    # 6c. accounts.newsletter_consent_checked (when newsletter consent was activated)
    if queue_newsletter_job and user_obj.newsletter_subscribed and user_obj.newsletter_consented_at:
        get_job_handler(CHECKED_CONSENT_HANDLER)
        nl_job_id = uuid.uuid4()
        job_ids.append(nl_job_id)
        stamp_str = str(nl_stamp(user_obj.newsletter_consented_at))
        if create_user:
            nl_key_expr = f"'newsletter-consent-checked:' || u_row.id::text || ':{stamp_str}'"
            nl_payload_text = "'{\"user_id\":' || u_row.id::text || '}'"
            _, sel_sql, sel_params = _job_select(
                job_id=nl_job_id,
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                key_expr=nl_key_expr,
                payload_expr="jsonb_build_object('user_id', u_row.id)",
                payload_text_expr=nl_payload_text,
                source_sql="u_row",
            )
        else:
            uid_int = int(user_obj.pk)
            nl_key_expr = f"'newsletter-consent-checked:{uid_int}:{stamp_str}'"
            nl_payload_text = f"'{{\"user_id\":{uid_int}}}'"
            _, sel_sql, sel_params = _job_select(
                job_id=nl_job_id,
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                key_expr=nl_key_expr,
                payload_expr=f"jsonb_build_object('user_id', {uid_int}::bigint)",
                payload_text_expr=nl_payload_text,
                source_sql=None,
            )
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    ctes.append(
        f"new_jobs AS ({job_ins_head} {' UNION ALL '.join(job_selects)} "
        f"ON CONFLICT DO NOTHING RETURNING id)"
    )
    params.extend(job_params)

    u_sel = "(SELECT id FROM u_row)" if create_user else "%s::bigint"
    lp_sel = "(SELECT id FROM lp_row)" if profile_written else "NULL::bigint"
    final_sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT {u_sel}, {lp_sel}, (SELECT id FROM reg_row), "
        f"(SELECT id FROM pi_row), ARRAY(SELECT id FROM new_jobs)"
    )
    if not create_user:
        params.append(user_obj.pk)

    with connection.cursor() as cursor:
        cursor.execute(final_sql, params)
        u_id, lp_id, reg_id, pi_id, inserted_job_ids = cursor.fetchone()

    # Hydrate Python instances to match ORM state
    if create_user:
        user_obj.pk = u_id
        user_obj._state.adding = False
        user_obj._state.db = using
        if will_login:
            user_obj._dtc_last_login_written = True
        _mark_new_user_skip(user_obj.pk)
        note_user_created_in_request(user_obj.pk)
        record_user_created(sender=User, instance=user_obj, created=True)
    if no_profile:
        effective_profile.pk = lp_id
        effective_profile.user_id = user_obj.pk
        effective_profile._state.adding = False
        effective_profile._state.db = using
    registration.pk = reg_id
    registration.user = user_obj
    registration._state.adding = False
    registration._state.db = using
    intent.pk = pi_id
    intent.user = user_obj
    intent._state.adding = False
    intent._state.db = using

    # Cache / memo / observability side effects matching ORM path
    memo = current_memo()
    if memo is not None:
        memo[_registration_memo_key(campaign, user_obj.pk)] = registration
    self_paced.apply_intent(registration, str(payload.get("intent") or ""))
    attribute_remembered_invite(registration, context.get(INVITE_KEY))
    if not create_user:
        forget_member_home(user_obj.pk)
        bump_learner_state(user_ids=[user_obj.pk], emails=[registration.email_normalized])
        if profile_written and has_enrollments:
            from django.db.models.signals import post_save

            post_save.send(
                sender=LearnerProfile,
                instance=effective_profile,
                created=no_profile,
                raw=False,
                using=using,
            )
    flow.record_submitted(registration, user=user_obj)
    run_partner_hooks(user_obj, intent)

    created_uuids = [
        jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
        for jid in (inserted_job_ids or ())
    ]
    if created_uuids:

        def _submit_all() -> None:
            for jid in created_uuids:
                _best_effort_submit(jid)

        transaction.on_commit(_submit_all, using=using, robust=True)

    return user_obj, result


# ---- Single-CTE new account creation (non-course handlers) ----------------


def pg_create_confirmed_account(
    *,
    email_normalized: str,
    username: str,
    fold_newsletter: bool,
    now: datetime,
    will_login: bool,
    newsletter_source: str,
    using: str = DEFAULT_DB_ALIAS,
) -> Any:
    """Create ``User`` + ``IdentityState`` + verified ``EmailAddress`` in 1 PostgreSQL CTE."""

    from django.contrib.auth import get_user_model

    from accounts.signals import record_user_created
    from accounts_ext.models import IdentityState
    from courses.services.member_home_cache import note_user_created_in_request

    User = get_user_model()
    new_user = User(email=email_normalized, username=username, first_name="")
    new_user.set_unusable_password()
    if fold_newsletter:
        newsletter_consent._activate(new_user, now, newsletter_source)
    if will_login:
        new_user.last_login = now

    u_sql, u_params = _compile_insert(new_user, using=using, returning="id")
    ident = IdentityState(normalized_email=email_normalized)
    id_sql, id_params = _compile_insert(
        ident, using=using, references={"user_id": "id"}, source="u_row"
    )
    ea = EmailAddress(email=email_normalized, verified=True, primary=True)
    ea_sql, ea_params = _compile_insert(
        ea, using=using, references={"user_id": "id"}, source="u_row"
    )
    sql = (
        f"WITH u_row AS ({u_sql}), new_ident AS ({id_sql}), new_ea AS ({ea_sql}) "
        f"SELECT id FROM u_row"
    )
    with connections[using].cursor() as cursor:
        cursor.execute(sql, [*u_params, *id_params, *ea_params])
        (u_id,) = cursor.fetchone()

    new_user.pk = u_id
    new_user._state.adding = False
    new_user._state.db = using
    if will_login:
        new_user._dtc_last_login_written = True  # type: ignore[attr-defined]
    note_user_created_in_request(new_user.pk)
    record_user_created(sender=User, instance=new_user, created=True)
    return new_user


# ---- Generic Phase 2: PendingIntent save + batched JobIntents -------------


def pg_finish_intent_and_jobs(
    intent: PendingIntent,
    *,
    followup: bool,
    using: str = DEFAULT_DB_ALIAS,
) -> bool:
    """Save ``intent`` and flush batched ``JobIntent``s (+ optional followup) in 1 PostgreSQL CTE.

    Returns ``True`` if executed via CTE, ``False`` to fall back to ORM.
    """

    if not is_postgres(using):
        return False

    from community_base.jobs.dispatch import DispatchConflict, _best_effort_submit
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context

    from courses.services.registration_flow import _job_intent_batch

    from .jobs import FOLLOWUP_HANDLER, FOLLOWUP_MAX_ATTEMPTS

    batch = _job_intent_batch.get()
    pending_items = list(batch) if batch else []
    if not pending_items and not followup:
        return False

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    pi_table = quote(PendingIntent._meta.db_table)
    ctes: list[str] = []
    params: list[Any] = []

    if intent.pk is None:
        pi_sql, pi_params = _compile_insert(intent, using=using, returning="id")
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    else:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = %s, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"WHERE id = %s RETURNING id)"
        )
        params.extend(
            [
                intent.user_id,
                ops.adapt_datetimefield_value(intent.completed_at),
                ops.adapt_datetimefield_value(intent.verified_at),
                intent.result_url,
                intent.result_message,
                intent.pk,
            ]
        )

    followup_job_id: uuid.UUID | None = None

    if pending_items:
        intents = [item.intent for item in pending_items]
        query = InsertQuery(JobIntent, on_conflict=OnConflict.IGNORE)
        query.insert_values(JobIntent._meta.concrete_fields, intents)
        ((raw_sql, raw_params),) = query.get_compiler(using=using).as_sql()
        ctes.append(f"batch_jobs AS ({raw_sql} RETURNING id, key_hash)")
        params.extend(raw_params)

    if followup:
        get_job_handler(FOLLOWUP_HANDLER)
        followup_job_id = uuid.uuid4()
        fu_ji = JobIntent(
            id=followup_job_id,
            handler=FOLLOWUP_HANDLER,
            key_hash="__placeholder__",
            payload={},
            payload_hash="__placeholder__",
            max_attempts=FOLLOWUP_MAX_ATTEMPTS,
            available_at=timezone.now(),
            correlation_id=current_context().correlation_id or "",
        )
        fu_key_expr = "'onboarding-followup:' || pi_row.id::text"
        fu_payload_text = "'{\"intent_id\":' || pi_row.id::text || '}'"
        fu_sql, fu_params = _compile_insert(
            fu_ji,
            using=using,
            include_pk=True,
            references={
                "key_hash": _pg_job_key_hash_sql(fu_key_expr),
                "payload": "jsonb_build_object('intent_id', pi_row.id)",
                "payload_hash": _pg_sha256_text_sql(fu_payload_text),
            },
            source="pi_row",
            on_conflict="ON CONFLICT DO NOTHING",
            returning="id",
        )
        ctes.append(f"fu_job AS ({fu_sql})")
        params.extend(fu_params)

    batch_sel = "ARRAY(SELECT key_hash FROM batch_jobs)" if pending_items else "ARRAY[]::text[]"
    fu_sel = "(SELECT id FROM fu_job)" if followup else "NULL::uuid"
    sql = f"WITH {', '.join(ctes)} SELECT (SELECT id FROM pi_row), {batch_sel}, {fu_sel}"

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        pi_id, returned_keys_list, created_fu_id = cursor.fetchone()

    intent.pk = pi_id
    intent._state.adding = False
    intent._state.db = using

    if batch is not None:
        batch.clear()

    returned_keys = set(returned_keys_list or ())
    created_ids: list[Any] = []
    after_submits: list[Any] = []
    missing_items = []
    for item in pending_items:
        if item.intent.key_hash in returned_keys:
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
            existing = existing_by_key.get(item.intent.key_hash)
            if existing is None:
                continue
            if (existing.handler, existing.payload_hash, existing.max_attempts) != (
                item.intent.handler,
                item.intent.payload_hash,
                item.intent.max_attempts,
            ):
                raise DispatchConflict("deduplication key conflicts with an existing durable job")

    if created_fu_id is not None and followup_job_id is not None:
        created_ids.append(followup_job_id)

    if created_ids or after_submits:

        def _submit_all() -> None:
            for jid in created_ids:
                _best_effort_submit(jid)
            for callback in after_submits:
                callback()

        transaction.on_commit(_submit_all, using=using, robust=True)

    return True


# ---- Start flow: PendingIntent save + EmailDelivery + cb_mail.deliver -----


def pg_save_intent_and_queue_verify_mail(
    intent: PendingIntent,
    *,
    token_hash_prefix: str,
    action_title: str,
    confirm_url: str,
    purpose: str,
    policy: MailPolicy,
    using: str = DEFAULT_DB_ALIAS,
) -> bool | None:
    """Save ``intent`` and queue its verification email + job in 1 PostgreSQL CTE.

    Returns ``confirmation_queued`` (``bool``) if executed via CTE, or ``None``
    to fall back to the standard path on a non-PostgreSQL backend.
    """

    if not is_postgres(using):
        return None

    from community_base.jobs.dispatch import _best_effort_submit, hash_payload
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.jobs.registry import validate_payload
    from community_base.kernel.context import current_context
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import (
        _context_hash,
        _related_reference,
        _transport_options,
        _validate_identifier,
    )

    from .jobs import DELIVER_HANDLER, DELIVER_MAX_ATTEMPTS

    to = intent.email_normalized
    context = {"action_title": action_title, "confirm_url": confirm_url}
    extra = {"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None

    _validate_identifier("purpose", purpose, 128)
    if not isinstance(to, str) or not to or len(to) > 254 or "@" not in to:
        return None

    category_value = "account"
    transport_options = _transport_options(extra)
    context_hash = _context_hash(context)
    related_type, related_id = _related_reference(None)
    delivery_id = uuid.uuid4()

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    pi_table = quote(PendingIntent._meta.db_table)

    ctes: list[str] = []
    params: list[Any] = []

    if intent.pk is None:
        pi_sql, pi_params = _compile_insert(intent, using=using, returning="id")
        ctes.append(f"saved_intent AS ({pi_sql})")
        params.extend(pi_params)
    else:
        upd_fields = [
            "answers",
            "entrance",
            "newsletter_consent",
            "consented_at",
            "token_hash",
            "expires_at",
            "send_count",
            "last_sent_at",
        ]
        set_clauses: list[str] = []
        upd_params: list[Any] = []
        for fname in upd_fields:
            field: Any = PendingIntent._meta.get_field(fname)
            set_clauses.append(f"{quote(field.column)} = %s")
            upd_params.append(field.get_db_prep_save(getattr(intent, fname), connection))
        ctes.append(
            f"saved_intent AS (UPDATE {pi_table} SET {', '.join(set_clauses)} "
            f"WHERE id = %s RETURNING id)"
        )
        params.extend(upd_params)
        params.append(intent.pk)

    # Compile EmailDelivery INSERT selecting idempotency_key from saved_intent.id
    delivery = EmailDelivery(
        id=delivery_id,
        idempotency_key="__placeholder__",
        state=EmailDelivery.State.PENDING if policy.allowed else EmailDelivery.State.SUPPRESSED,
        reason_code=policy.reason,
        context_data=dict(context),
        job=None,
        template_version=policy.template_version,
        purpose=purpose,
        category=category_value,
        template_key=purpose,
        recipient_email=to,
        recipient_user_id=intent.user_id,
        context_hash=context_hash,
        transport_options=transport_options,
        sender_id="",
        related_object_type=related_type,
        related_object_id=related_id,
    )
    idemp_expr = f"'{purpose}:' || saved_intent.id::text || ':{token_hash_prefix}'"
    del_sql, del_params = _compile_insert(
        delivery,
        using=using,
        include_pk=True,
        references={"idempotency_key": idemp_expr},
        source="saved_intent",
        on_conflict="ON CONFLICT DO NOTHING",
        returning="id, idempotency_key",
    )
    ctes.append(f"delivery AS ({del_sql})")
    params.extend(del_params)

    if policy.allowed:
        get_job_handler(DELIVER_HANDLER)
        job_payload = validate_payload({"delivery_id": str(delivery_id)})
        job_intent = JobIntent(
            id=uuid.uuid4(),
            handler=DELIVER_HANDLER,
            key_hash="__placeholder__",
            payload=job_payload,
            payload_hash=hash_payload(job_payload),
            max_attempts=DELIVER_MAX_ATTEMPTS,
            available_at=timezone.now(),
            correlation_id=current_context().correlation_id or "",
        )
        job_key_expr = _pg_job_key_hash_sql("'mail:' || delivery.idempotency_key")
        job_sql, job_params = _compile_insert(
            job_intent,
            using=using,
            include_pk=True,
            references={"key_hash": job_key_expr},
            source="delivery",
            on_conflict="ON CONFLICT DO NOTHING",
            returning="id",
        )
        ctes.append(f"job AS ({job_sql})")
        params.extend(job_params)

    job_result = "(SELECT id FROM job)" if policy.allowed else "NULL::uuid"
    sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT (SELECT id FROM saved_intent), "
        f"(SELECT id FROM delivery), "
        f"{job_result}"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        pi_id, created_del_id, created_job_id = cursor.fetchone()

    intent.pk = pi_id
    intent._state.adding = False
    intent._state.db = using

    if created_del_id is not None and created_job_id is not None:
        transaction.on_commit(lambda: _best_effort_submit(created_job_id), using=using, robust=True)
    return policy.allowed and created_del_id is not None
