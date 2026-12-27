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
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

from allauth.account.models import EmailAddress
from django.conf import settings
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.db.models.constants import OnConflict
from django.db.models.sql import InsertQuery
from django.utils import timezone

from accounts.services import newsletter_consent
from core.mail_required import checked_context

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
    typed_nulls: bool = False,
) -> tuple[str, list[Any]]:
    """Compile a model instance's ``INSERT`` using Django's ``InsertQuery``.

    Automatically preserves every field default, ``auto_now`` / ``auto_now_add``
    value, and field database adapter without hardcoding column lists.
    """

    connection = connections[using]
    quote = connection.ops.quote_name
    cls = type(instance)
    refs = dict(references or {})
    fields = [field for field in cls._meta.concrete_fields if include_pk or not field.primary_key]
    if typed_nulls:
        for field in fields:
            if field.attname not in refs and getattr(instance, field.attname) is None:
                db_type = field.db_type(connection)
                if db_type:
                    refs[field.attname] = f"NULL::{db_type}"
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


@lru_cache(maxsize=64)
def _model_select_columns(
    model: Any,
    alias: str,
    *,
    using: str = DEFAULT_DB_ALIAS,
    selected: tuple[str, ...] | None = None,
) -> tuple[str, tuple[str, ...]]:
    """Reuse only the immutable SQL projection and model field order."""
    quote = connections[using].ops.quote_name
    fields = (
        [model._meta.get_field(name) for name in selected]
        if selected is not None
        else list(model._meta.concrete_fields)
    )
    cols = ", ".join(f"{alias}.{quote(f.column)}" for f in fields)
    names = tuple(f.attname for f in fields)
    return cols, names


def _hydrate_model(
    model: Any,
    names: Sequence[str],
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


@dataclass(frozen=True)
class PgSessionFold:
    """Pre-serialized ``django_session`` row update to fold into a single write CTE."""

    session_key: str
    session_data: str
    expire_date: datetime
    expected_public_id: uuid.UUID | None = None


@dataclass(frozen=True)
class PgTokenLookup:
    intent: PendingIntent | None
    course: tuple[Any, Any, bool] | None = None
    event: Any | None = None
    event_loaded: bool = False
    series: Any | None = None
    series_loaded: bool = False


def _pg_url_host_lateral_sql(
    *,
    campaign_alias: str,
    cohort_alias: str,
    campaign_table: str,
    cohort_table: str,
    family_table: str,
) -> str:
    """Resolve ``hosting_family`` via ``Cohort.registration_url`` when ``current_course`` is nil."""

    url_pattern = "^https?://[^/]+/register/([a-z0-9](?:[a-z0-9-]*[a-z0-9])?)/?$"
    return f"""LEFT JOIN LATERAL (
        SELECT uf.id, uf.slug, uf.title, uf.visible
        FROM {cohort_table} uc
        JOIN {family_table} uf ON uf.id = uc.course_id
        WHERE {campaign_alias}.id IS NOT NULL
          AND uc.visible AND uf.visible
          AND (
              {campaign_alias}.current_course_id IS NULL
              OR uc.id <> {campaign_alias}.current_course_id
          )
          AND substring(TRIM(uc.registration_url) FROM '{url_pattern}') = {campaign_alias}.slug
          AND NOT EXISTS (
              SELECT 1 FROM {campaign_table} rc
              JOIN {cohort_table} ec ON ec.id = rc.current_course_id
              WHERE rc.is_active AND ec.visible AND ec.course_id = uf.id
          )
          AND NOT EXISTS (
              SELECT 1 FROM {cohort_table} nc
              JOIN {campaign_table} orc
                ON orc.slug = substring(TRIM(nc.registration_url) FROM '{url_pattern}')
              WHERE nc.course_id = uf.id AND nc.visible
                AND (nc.year, nc.id) > (uc.year, uc.id)
                AND orc.is_active
                AND orc.slug <> {campaign_alias}.slug
                AND (orc.current_course_id IS NULL OR orc.current_course_id <> nc.id)
          )
        ORDER BY (uf.id = {cohort_alias}.course_id) DESC NULLS LAST, uc.id
        LIMIT 1
    ) url_host ON TRUE"""


def pg_load_course_context(
    slug: str, *, using: str = DEFAULT_DB_ALIAS
) -> tuple[Any, Any, bool] | None:
    """Resolve active ``RegistrationCampaign``, ``hosting_family``, and signup-events in 1 SQL."""

    if not is_postgres(using):
        return None

    sql, projections = _course_context_query(using)
    with connections[using].cursor() as cursor:
        cursor.execute(sql, [slug])
        row = cursor.fetchone()
    if row is None:
        return None
    return _course_context_from_row(row, projections, using)


def member_course_context(slug: str, using: str) -> Any:
    """Embed the same campaign read in the session user's SELECT."""
    from django.db.models import JSONField
    from django.db.models.expressions import RawSQL

    sql, _ = _course_context_query(using, packed=True)
    return RawSQL(sql, [slug], output_field=JSONField())


def unpack_course_context(row: list[Any], using: str) -> tuple[Any, Any, bool]:
    _, projections = _course_context_query(using, packed=True)
    return _course_context_from_row(row, projections, using, packed=True)


@lru_cache(maxsize=8)
def _course_context_query(using: str, *, packed: bool = False) -> tuple[str, tuple[Any, ...]]:
    """Cache only SQL and field order. The slug is always a bound parameter."""
    from courses.models.cohort import Cohort, Course, RegistrationCampaign
    from event_registrants.models import CohortSignupEvents

    connection = connections[using]
    quote = connection.ops.quote_name
    campaign_t = quote(RegistrationCampaign._meta.db_table)
    cohort_t = quote(Cohort._meta.db_table)
    family_t = quote(Course._meta.db_table)
    events_t = quote(CohortSignupEvents._meta.db_table)
    models = (
        (RegistrationCampaign, "campaign", None),
        (Cohort, "cohort", ("id", "course", "slug", "title", "year", "visible")),
        (Course, "family", ("id", "slug", "title", "visible")),
        (Course, "url_host", ("id", "slug", "title", "visible")),
    )
    selections = [
        _model_select_columns(model, alias, using=using, selected=fields)
        for model, alias, fields in models
    ]
    cols = ", ".join(column_list for column_list, _ in selections)
    lateral = _pg_url_host_lateral_sql(
        campaign_alias="campaign",
        cohort_alias="cohort",
        campaign_table=campaign_t,
        cohort_table=cohort_t,
        family_table=family_t,
    )
    fields_sql = f"""{cols},
                   EXISTS (SELECT 1 FROM {events_t} WHERE cohort_id = cohort.id),
                   EXISTS (
                       SELECT 1 FROM {campaign_t} rival
                       JOIN {cohort_t} edition ON edition.id = rival.current_course_id
                       WHERE rival.is_active AND edition.visible
                         AND edition.course_id = family.id
                         AND (edition.year, edition.id, -rival.id)
                             > (cohort.year, cohort.id, -campaign.id)
                   )"""
    if packed:
        fields_sql = f"jsonb_build_array({fields_sql})"
    sql = f"""
            SELECT {fields_sql}
            FROM {campaign_t} campaign
            LEFT JOIN {cohort_t} cohort ON cohort.id = campaign.current_course_id
            LEFT JOIN {family_t} family ON family.id = cohort.course_id
            {lateral}
            WHERE campaign.slug = %s AND campaign.is_active
            LIMIT 1
            """
    return sql, tuple(
        (model, names) for (model, _, _), (_, names) in zip(models, selections, strict=True)
    )


def _course_context_from_row(
    row: Sequence[Any], projections: tuple[Any, ...], using: str, *, packed: bool = False
) -> tuple[Any, Any, bool]:
    objects: list[Any] = []
    start = 0
    for model, names in projections:
        end = start + len(names)
        obj = None
        if row[start] is not None:
            values = tuple(row[start:end])
            if packed:
                # JSON already decoded nested JSON fields, but timestamps
                # still need the model field's Python conversion.
                obj = model.from_db(
                    using,
                    names,
                    tuple(
                        model._meta.get_field(name).to_python(value)
                        for name, value in zip(names, values, strict=True)
                    ),
                )
            else:
                obj = _hydrate_model(model, names, values, using=using)
        objects.append(obj)
        start = end
    offer, edition, promoted_host, url_host = objects
    offer.current_course = edition
    if edition is not None:
        edition.course = promoted_host
    if not getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
        host = None
    elif (
        edition is not None
        and edition.visible
        and promoted_host is not None
        and promoted_host.visible
        and not row[start + 1]
    ):
        host = promoted_host
    else:
        host = url_host
    return offer, host, bool(row[start])


def pg_token_lookup(token_hash: str, *, using: str) -> PgTokenLookup:
    """Fetch the link and its target course, event or series context in one standby read."""

    from community_base.events.models import Event, EventSeries
    from django.contrib.auth import get_user_model

    from courses.models.cohort import Cohort, Course, RegistrationCampaign
    from courses.models.learner_profile import LearnerProfile
    from event_registrants.models import CohortSignupEvents, EventOperatorConfig
    from events.lifecycle import PUBLISHED_STATUSES

    connection = connections[using]
    quote = connection.ops.quote_name
    pi = quote(PendingIntent._meta.db_table)
    campaign = quote(RegistrationCampaign._meta.db_table)
    cohort = quote(Cohort._meta.db_table)
    family = quote(Course._meta.db_table)
    events = quote(CohortSignupEvents._meta.db_table)
    ev_table = quote(Event._meta.db_table)
    eoc_table = quote(EventOperatorConfig._meta.db_table)
    es_table = quote(EventSeries._meta.db_table)
    User = get_user_model()
    models = (
        (PendingIntent, pi, None),
        (RegistrationCampaign, "campaign", None),
        (Cohort, "cohort", ("id", "course", "slug", "title", "year", "visible")),
        (Course, "family", ("id", "slug", "title", "visible")),
        (Course, "url_host", ("id", "slug", "title", "visible")),
        (Event, "ev", None),
        (EventOperatorConfig, "eoc", None),
        (EventSeries, "es", None),
        (User, "member_row", None),
        (LearnerProfile, "profile_row", None),
    )
    selections = [
        _model_select_columns(model, alias, using=using, selected=fields)
        for model, alias, fields in models
    ]
    cols = ", ".join(column_list for column_list, _ in selections)
    lateral = _pg_url_host_lateral_sql(
        campaign_alias="campaign",
        cohort_alias="cohort",
        campaign_table=campaign,
        cohort_table=cohort,
        family_table=family,
    )
    pub_in_sql = ", ".join(
        f"'{status}'" for status in PUBLISHED_STATUSES if re.fullmatch(r"[a-z0-9_-]+", status)
    )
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
                   ),
                   CASE
                       WHEN es.id IS NOT NULL THEN (
                           es.visibility <> 'hidden'
                           OR EXISTS (
                               SELECT 1 FROM {ev_table} se
                               WHERE se.event_series_id = es.id
                                 AND se.status IN ({pub_in_sql})
                           )
                       )
                       ELSE FALSE
                   END,
                   {pi}.xmin::text || ':' || {pi}.ctid::text,
                   member_row.xmin::text || ':' || member_row.ctid::text,
                   profile_row.xmin::text || ':' || profile_row.ctid::text
            FROM {pi}
            LEFT JOIN {quote(User._meta.db_table)} member_row ON {pi}.action = 'course'
                AND {pi}.completed_at IS NULL AND member_row.id = {pi}.user_id
            LEFT JOIN {quote(LearnerProfile._meta.db_table)} profile_row
                ON profile_row.user_id = member_row.id
            LEFT JOIN {campaign} campaign ON {pi}.action = 'course'
                AND {pi}.completed_at IS NULL
                AND campaign.slug = {pi}.context->>'campaign' AND campaign.is_active
            LEFT JOIN {cohort} cohort ON cohort.id = campaign.current_course_id
            LEFT JOIN {family} family ON family.id = cohort.course_id
            {lateral}
            LEFT JOIN {ev_table} ev ON {pi}.action = 'event'
                AND {pi}.completed_at IS NULL
                AND ({pi}.context->>'event') ~ '^[0-9]+$'
                AND ev.id = ({pi}.context->>'event')::bigint
            LEFT JOIN {eoc_table} eoc ON ev.id IS NOT NULL AND eoc.event_id = ev.id
            LEFT JOIN {es_table} es ON {pi}.action = 'series'
                AND {pi}.completed_at IS NULL
                AND ({pi}.context->>'series') ~ '^[0-9]+$'
                AND es.id = ({pi}.context->>'series')::bigint
                AND es.is_active
            WHERE {pi}."token_hash" = %s
            """,
            [token_hash],
        )
        row = cursor.fetchone()
    if row is None:
        return PgTokenLookup(intent=None)

    objects: list[Any] = []
    start = 0
    for (model, _, _), (_, names) in zip(models, selections, strict=True):
        end = start + len(names)
        obj = (
            _hydrate_model(model, names, row[start:end], using=using)
            if row[start] is not None
            else None
        )
        objects.append(obj)
        start = end
    intent, offer, edition, promoted_host, url_host, ev_obj, eoc_obj, es_obj, member, profile = (
        objects
    )
    if member is not None:
        LearnerProfile.user.field.remote_field.set_cached_value(member, profile)
        intent._ob_member_snapshot = (member, row[start + 3 : start + 6])
    has_events, competing_offer, series_available = (
        bool(row[start]),
        bool(row[start + 1]),
        bool(row[start + 2]),
    )

    course_tuple: tuple[Any, Any, bool] | None = None
    if offer is not None:
        offer.current_course = edition
        if edition is not None:
            edition.course = promoted_host
        if not getattr(settings, "REGISTRATION_ON_COURSE_PAGE", True):
            host = None
        elif (
            edition is not None
            and edition.visible
            and promoted_host is not None
            and promoted_host.visible
            and not competing_offer
        ):
            host = promoted_host
        else:
            host = url_host
        course_tuple = (offer, host, has_events)

    event_loaded = bool(
        intent is not None
        and intent.completed_at is None
        and intent.action == "event"
        and isinstance((intent.context or {}).get("event"), str)
        and str((intent.context or {}).get("event")).isdigit()
    )
    if ev_obj is not None:
        if eoc_obj is not None:
            eoc_obj.event = ev_obj
        EventOperatorConfig.event.field.remote_field.set_cached_value(ev_obj, eoc_obj)

    series_loaded = bool(
        intent is not None
        and intent.completed_at is None
        and intent.action == "series"
        and isinstance((intent.context or {}).get("series"), str)
        and str((intent.context or {}).get("series")).isdigit()
    )
    active_series = es_obj if (es_obj is not None and series_available) else None

    return PgTokenLookup(
        intent=intent,
        course=course_tuple,
        event=ev_obj,
        event_loaded=event_loaded,
        series=active_series,
        series_loaded=series_loaded,
    )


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
    has_public_enrollments: bool = False
    has_event_registration: bool = False


class ConcurrentMemberConfirmation(Exception):
    """A competing transaction created a row absent from the statement snapshot."""


@dataclass(frozen=True)
class PgMemberCompleted:
    intent: PendingIntent
    user: Any


def pg_lock_and_prepare_confirm(
    intent: PendingIntent,
    *,
    handler: ActionHandler,
    now: datetime,
    newsletter_source: str,
    using: str = DEFAULT_DB_ALIAS,
) -> PgConfirmPrep | PgMemberCompleted | None:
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

    def event_registration_exists() -> str:
        return f"""EXISTS(
            SELECT 1 FROM {er_table} er
            WHERE li.action = 'event'
              AND (li.context->>'event') ~ '^[0-9]+$'
              AND er.event_id = (li.context->>'event')::bigint
              AND er.normalized_email = li.email_normalized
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
        verification = f"""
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
        """
        verification_args = [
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
        ]
        from .partners import PARTNER_CODE_KEY, clean_partner_code

        snapshot = getattr(intent, "_ob_member_snapshot", None)
        if (
            snapshot is not None
            and (snapshot[0].email or "").strip().lower() == intent.email_normalized
            and handler.kind == "course"
            and not clean_partner_code((intent.context or {}).get(PARTNER_CODE_KEY))
        ):
            # Compilation fills profile and consent fields in memory. Keep the
            # standby snapshot pristine if the locked gate declines this attempt.
            member = deepcopy(snapshot[0])
            intent_version, member_version, profile_version = snapshot[1]
            # The standby snapshot only prepares values. Check every source row on
            # the primary and lock the current link before authorizing any write.
            # A stale snapshot, cascade or duplicate leaves all CTEs empty and
            # falls through to the ordinary locked path, including its replay rules.
            gate = f"""
            locked_member AS MATERIALIZED (
                SELECT li.* FROM {pi_table} li
                JOIN {user_table} u ON u.id = li.user_id
                WHERE li.id = %s AND li.token_hash = %s AND li.user_id = %s
                  AND li.xmin::text || ':' || li.ctid::text = %s
                  AND u.xmin::text || ':' || u.ctid::text = %s
                  AND li.completed_at IS NULL AND li.expires_at > %s
                  AND LOWER(TRIM(COALESCE(u.email, ''))) = li.email_normalized
                  AND NOT {campaign_registration("li.user_id")}
                  AND NOT EXISTS (
                      SELECT 1 FROM {cr_table} cr WHERE cr.email_normalized = li.email_normalized
                      AND NOT cr.email_confirmed AND cr.email_confirmation_sent_at >= %s
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM {pcr_table} pcr JOIN {camp_table} c ON c.id = pcr.campaign_id
                      WHERE pcr.email_normalized = li.email_normalized AND pcr.completed_at IS NULL
                      AND pcr.expires_at > %s AND c.is_active
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM {er_table} er WHERE er.normalized_email = li.email_normalized
                      AND er.status = %s AND er.verification_expires_at > %s
                  )
                FOR UPDATE OF li, u
            ),
            locked_profile AS MATERIALIZED (
                SELECT lp.xmin::text || ':' || lp.ctid::text AS version
                FROM {lp_table} lp JOIN locked_member m ON lp.user_id = m.user_id
                FOR UPDATE OF lp
            ),
            locked_intent AS (
                SELECT * FROM locked_member
                WHERE (SELECT version FROM locked_profile) IS NOT DISTINCT FROM %s
            ), {verification}"""
            gate_args = [
                intent.pk,
                intent.token_hash,
                member.pk,
                intent_version,
                member_version,
                stamped,
                reg_cutoff,
                stamped,
                pending_seat_status,
                stamped,
                profile_version,
                *verification_args,
            ]
            candidate = copy(intent)
            activate = (
                can_activate_nl and intent.newsletter_consent and not member.newsletter_subscribed
            )
            if activate:
                newsletter_consent._activate(member, now, newsletter_source)
                member.newsletter_preference_changed_at = now
                member._loaded_newsletter_subscribed = True
            done = try_pg_complete_course_cte(
                intent=candidate,
                user=member,
                create_user=False,
                username="",
                proven=True,
                now=now,
                will_login=False,
                newsletter_source=newsletter_source,
                activate_newsletter_in_cte=False,
                queue_newsletter_job=activate,
                lock_address_in_cte=False,
                has_enrollments=False,
                using=using,
                member_confirmation=(gate, gate_args),
            )
            if done is not None:
                return PgMemberCompleted(candidate, member)

        sql = f"""
        WITH
        locked_intent AS (
            SELECT pi.*
            FROM {pi_table} pi
            WHERE pi.id = %s AND pi.token_hash = %s
            FOR UPDATE
        ),
        {verification}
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
            {campaign_registration("li.user_id")},
            {event_registration_exists()}
        FROM locked_intent li
        LEFT JOIN {user_table} u ON u.id = li.user_id
        LEFT JOIN {lp_table} lp ON lp.user_id = li.user_id
        """
        params: list[Any] = [
            intent.pk,
            intent.token_hash,
            *verification_args,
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
            has_event_reg,
        ) = row[n_pi + n_u + n_lp :]
        has_public_enrollments = has_enrollments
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
            has_public_enrollments=bool(has_public_enrollments),
            has_event_registration=bool(has_event_reg),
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
        {campaign_registration("CASE WHEN c.matched_email THEN u.id END")},
        {event_registration_exists()}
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
        has_event_reg,
    ) = tail
    has_public_enrollments = has_enrollments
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
        has_public_enrollments=bool(user is not None and has_public_enrollments),
        has_event_registration=bool(has_event_reg),
    )


# ---- Phase 2: Single-CTE course completion (confirm & at_once) ------------


def _emit_learner_profile_signals(
    *,
    user_obj: Any,
    effective_profile: Any,
    create_user: bool,
    no_profile: bool,
    profile_written: bool,
    changed_fields: list[str],
    has_enrollments: bool,
    has_public_enrollments: bool,
    using: str,
) -> None:
    if create_user or not profile_written or effective_profile is None:
        return
    from courses.models.learner_profile import LearnerProfile
    from courses.services.member_home_cache import forget_member_home

    forget_member_home(user_obj.pk)
    if not has_enrollments:
        return
    cert_changed = (
        bool((effective_profile.certificate_name or "").strip())
        if no_profile
        else "certificate_name" in changed_fields
    )
    if not has_public_enrollments or not cert_changed:
        from courses.views.course_leaderboard_breakdown import (
            invalidate_learner_profile_breakdown_cache,
        )

        invalidate_learner_profile_breakdown_cache(user_obj.pk)
        return
    from django.db.models.signals import post_save

    post_save.send(
        sender=LearnerProfile,
        instance=effective_profile,
        created=no_profile,
        update_fields=None if no_profile else frozenset(changed_fields),
        raw=False,
        using=using,
    )


def _append_session_fold_cte(
    ctes: list[str],
    params: list[Any],
    session_fold: PgSessionFold | None,
    *,
    using: str,
    condition_sql: str = "",
) -> str:
    if session_fold is None:
        return "FALSE"
    from django.contrib.sessions.models import Session

    connection = connections[using]
    ops = connection.ops
    sess_table = ops.quote_name(Session._meta.db_table)
    where = '"session_key" = %s'
    if condition_sql:
        where = f"{where} AND ({condition_sql})"
    ctes.append(
        f'session_upd AS (UPDATE {sess_table} SET "session_data" = %s, "expire_date" = %s '
        f'WHERE {where} RETURNING "session_key")'
    )
    params.extend(
        [
            session_fold.session_data,
            ops.adapt_datetimefield_value(session_fold.expire_date),
            session_fold.session_key,
        ]
    )
    return "EXISTS(SELECT 1 FROM session_upd)"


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
    has_public_enrollments: bool = False,
    member_confirmation: tuple[str, list[Any]] | None = None,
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

    gate_source = None
    gate_where = ""
    if member_confirmation is not None:
        prefix, prefix_args = member_confirmation
        ctes.append(prefix)
        params.extend(prefix_args)
        gate_source = "confirmed_ev"
        gate_where = " AND EXISTS (SELECT 1 FROM confirmed_ev)"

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
    changed_unique: list[str] = []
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
            lp_sql, lp_params = _compile_insert(
                new_profile, using=using, returning="id", source=gate_source
            )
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
                f"WHERE id = %s{gate_where} RETURNING id)"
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
        reg_sql, reg_params = _compile_insert(
            registration, using=using, returning="id", source=gate_source
        )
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
                f"WHERE {pi_table}.id = %s{gate_where} RETURNING {pi_table}.id)"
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
                source_sql="activated_nl" if member_confirmation is not None else None,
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
    if member_confirmation is not None:
        from courses.models.cohort import Enrollment

        final_sql += (
            f", EXISTS(SELECT 1 FROM {quote(Enrollment._meta.db_table)} WHERE student_id = %s)"
        )
        params.append(user_obj.pk)

    with connection.cursor() as cursor:
        try:
            cursor.execute(final_sql, params)
        except IntegrityError as exc:
            # FOR UPDATE can lock an existing row, but a missing profile or
            # registration can appear while we wait on the member lock.
            cause = exc.__cause__
            if (
                member_confirmation is not None
                and getattr(cause, "sqlstate", None) == "23505"
                and getattr(getattr(cause, "diag", None), "constraint_name", None)
                in {
                    "courses_learnerprofile_user_id_key",
                    "courses_courseregistrati_campaign_id_email_normal_4e5107ea_uniq",
                }
            ):
                raise ConcurrentMemberConfirmation from exc
            raise
        u_id, lp_id, reg_id, pi_id, inserted_job_ids, *extra = cursor.fetchone()

    if member_confirmation is not None:
        if pi_id is None:
            return None
        has_enrollments = has_public_enrollments = bool(extra[0])
        user_obj._state.db = using
        intent._state.db = using
        effective_profile._state.db = using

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
        _emit_learner_profile_signals(
            user_obj=user_obj,
            effective_profile=effective_profile,
            create_user=create_user,
            no_profile=no_profile,
            profile_written=profile_written,
            changed_fields=changed_unique,
            has_enrollments=has_enrollments,
            has_public_enrollments=has_public_enrollments,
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


def _job_select_clause(
    *,
    job_id: uuid.UUID,
    handler_name: str,
    max_attempts: int,
    available_at: datetime,
    corr_id: str,
    key_expr: str,
    payload_expr: str,
    payload_text_expr: str,
    source_sql: str | None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[str, str, list[Any]]:
    from community_base.jobs.models import JobIntent

    ji = JobIntent(
        id=job_id,
        handler=handler_name,
        key_hash="__placeholder__",
        payload={},
        payload_hash="__placeholder__",
        max_attempts=max_attempts,
        available_at=available_at,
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
    prefix, body = ins_sql.split(") ", 1)
    if body.startswith("VALUES ("):
        body = "SELECT " + body.removeprefix("VALUES (").removesuffix(")")
    return f"{prefix})", body, ins_params


def _build_entrance_profile_cte(
    *,
    intent: PendingIntent,
    user_obj: Any,
    create_user: bool,
    existing_profile: Any,
    ctes: list[str],
    params: list[Any],
    using: str,
    gate_source: str | None = None,
) -> tuple[Any, bool, bool, list[str]]:
    """Append ``lp_row`` CTE for ``_save_profile_step`` semantics on non-course actions."""

    from courses.models.learner_profile import LearnerProfile
    from slack_access.request_details import PROFILE_FIELDS

    connection = connections[using]
    quote = connection.ops.quote_name
    entrance = intent.entrance or {}
    values = {
        name: str(entrance[name] or "").strip() for name in PROFILE_FIELDS if name in entrance
    }
    if not values.get("about_me"):
        return existing_profile, existing_profile is None, False, []

    no_profile = existing_profile is None
    if no_profile:
        non_empty = {k: v for k, v in values.items() if v}
        new_profile = LearnerProfile(**non_empty)
        if create_user:
            src = f"u_row CROSS JOIN {gate_source}" if gate_source else "u_row"
            lp_sql, lp_params = _compile_insert(
                new_profile,
                using=using,
                references={"user_id": "u_row.id"} if gate_source else {"user_id": "id"},
                source=src,
                returning="id",
            )
        elif gate_source:
            new_profile.user_id = user_obj.pk
            lp_sql, lp_params = _compile_insert(
                new_profile,
                using=using,
                source=gate_source,
                returning="id",
            )
        else:
            new_profile.user_id = user_obj.pk
            lp_sql, lp_params = _compile_insert(new_profile, using=using, returning="id")
        ctes.append(f"lp_row AS ({lp_sql})")
        params.extend(lp_params)
        LearnerProfile.user.field.remote_field.set_cached_value(user_obj, new_profile)
        return new_profile, True, True, sorted(non_empty)

    fill_only = intent.user_id is None
    changed: list[str] = []
    for name in PROFILE_FIELDS:
        if name not in values:
            continue
        new_val = values[name]
        cur_val = str(getattr(existing_profile, name, "") or "")
        if fill_only and (cur_val.strip() or not new_val):
            continue
        if new_val != cur_val:
            setattr(existing_profile, name, new_val)
            changed.append(name)
    if not changed:
        return existing_profile, False, False, []

    lp_table = quote(LearnerProfile._meta.db_table)
    set_clauses: list[str] = []
    upd_params: list[Any] = []
    for fname in changed:
        field: Any = LearnerProfile._meta.get_field(fname)
        set_clauses.append(f"{quote(field.column)} = %s")
        upd_params.append(field.get_db_prep_save(getattr(existing_profile, fname), connection))
    if gate_source:
        ctes.append(
            f"lp_row AS (UPDATE {lp_table} SET {', '.join(set_clauses)} "
            f"FROM {gate_source} WHERE {lp_table}.id = %s RETURNING {lp_table}.id)"
        )
    else:
        ctes.append(
            f"lp_row AS (UPDATE {lp_table} SET {', '.join(set_clauses)} WHERE id = %s RETURNING id)"
        )
    params.extend(upd_params)
    params.append(existing_profile.pk)
    return existing_profile, False, True, changed


# ---- Single-CTE Phase 1 + Phase 2 confirm for new-visitor course ----------


def try_pg_confirm_course_single_cte(
    intent: PendingIntent,
    *,
    handler: ActionHandler,
    now: datetime,
    will_login: bool,
    newsletter_source: str,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[PgConfirmPrep | None, tuple[PendingIntent, Any, CompletionResult] | None]:
    """Execute Phase 1 + Phase 2 in 1 SQL CTE for a signed-out new-visitor ``course`` confirm.

    When the address is brand-new, base username is free, and no cascade rows wait,
    all writes (``EmailVerification``, ``User``, ``IdentityState``, ``EmailAddress``,
    ``LearnerProfile``, ``CourseRegistration``, ``PendingIntent``, ``JobIntent``s)
    complete in **one** primary statement. Otherwise zero Phase 2 rows are written
    and the hydrated ``PgConfirmPrep`` from that same statement is returned.
    """

    if not is_postgres(using) or intent.user_id is not None:
        return None, None

    from community_base.events.models import EventRegistration
    from community_base.jobs.dispatch import _best_effort_submit
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError

    from accounts.identity_values import normalize_account_email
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
    from courses.models.cohort import CourseRegistration, Enrollment, RegistrationCampaign
    from courses.models.email_verification import EmailVerification
    from courses.models.learner_profile import LearnerProfile
    from courses.models.pending_registration import PendingCourseRegistration
    from courses.registration_confirmation import EMAIL_CONFIRMATION_TOKEN_TTL_DAYS
    from courses.services import registration_flow as flow
    from courses.services import self_paced
    from courses.services.invite_links import attribute_remembered_invite
    from courses.services.member_home_cache import note_user_created_in_request
    from event_registrants.signup_events import (
        HANDLER as SIGNUP_EVENTS_HANDLER,
    )
    from event_registrants.signup_events import (
        MAX_ATTEMPTS as SIGNUP_EVENTS_MAX_ATTEMPTS,
    )
    from event_registrants.signup_events import (
        cohort_has_signup_events,
    )
    from slack_access.models import Application
    from slack_access.request_details import PROFILE_FIELDS
    from surveys.models import SurveyResponse

    from .handlers.course import (
        INVITE_KEY,
        SOURCE_KEY,
        _campaign,
        _course_title,
        _registration_memo_key,
        course_page_path,
    )
    from .partners import PARTNER_CODE_KEY, clean_partner_code
    from .services import (
        IntentError,
        _mark_new_user_skip,
        _seed_new_user_member_state,
        profile_step_values,
    )

    context = intent.context or {}
    if clean_partner_code(context.get(PARTNER_CODE_KEY)):
        return None, None
    try:
        campaign = _campaign(context)
    except ValidationError:
        return None, None

    norm = normalize_account_email(intent.email_normalized)
    if norm is None:
        raise IntentError("ambiguous")
    base = re.sub(r"[^a-z0-9._-]", "", norm.split("@", 1)[0].lower())[:120] or "member"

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
    fold_newsletter = bool(intent.newsletter_consent and can_activate_nl)

    # Pre-compile new-user + profile + registration + intent + job INSERTs
    payload = {
        key: value
        for key, value in (intent.answers or {}).items()
        if key in flow.PAYLOAD_KEYS and key != "accepted_newsletter"
    }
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

    new_user = User(email=norm, username=base, first_name="")
    new_user.set_unusable_password()
    if fold_newsletter:
        newsletter_consent._activate(new_user, now, newsletter_source)
    if will_login:
        new_user.last_login = now

    u_ins_sql, u_ins_params = _compile_insert(
        new_user, using=using, source="fast_gate WHERE ok", returning="id"
    )
    ident = IdentityState(normalized_email=norm)
    id_ins_sql, id_ins_params = _compile_insert(
        ident, using=using, references={"user_id": "id"}, source="u_row"
    )
    ea = EmailAddress(email=norm, verified=True, primary=True)
    ea_ins_sql, ea_ins_params = _compile_insert(
        ea, using=using, references={"user_id": "id"}, source="u_row"
    )

    profile_step = profile_step_values(intent)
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
    lp_fields = {k: v for k, v in profile_values.items() if v}
    lp_fields["profile_confirmed_at"] = now
    new_profile = LearnerProfile(**lp_fields)
    lp_ins_sql, lp_ins_params = _compile_insert(
        new_profile, using=using, references={"user_id": "id"}, source="u_row", returning="id"
    )
    LearnerProfile.user.field.remote_field.set_cached_value(new_user, new_profile)

    registration = flow._build_registration(
        campaign, new_user, intent.email, payload, False, source=source
    )
    registration.email_normalized = (registration.email or "").strip().lower()
    if registration.course_id is None:
        registration.course = campaign.current_course
    registration.email_confirmed = True
    registration.email_confirmation_confirmed_at = now
    reg_ins_sql, reg_ins_params = _compile_insert(
        registration, using=using, references={"user_id": "id"}, source="u_row", returning="id"
    )

    corr_id = current_context().correlation_id or ""
    job_now_dt = timezone.now()
    job_selects: list[str] = []
    job_params: list[Any] = []

    get_job_handler(flow.REGISTRATION_CREATED_HANDLER)
    job_ins_head, sel_sql, sel_params = _job_select_clause(
        job_id=uuid.uuid4(),
        handler_name=flow.REGISTRATION_CREATED_HANDLER,
        max_attempts=flow.REGISTRATION_CREATED_MAX_ATTEMPTS,
        available_at=job_now_dt,
        corr_id=corr_id,
        key_expr="'registration-created:' || reg_row.id::text",
        payload_expr=(
            f"jsonb_build_object('kind', '{flow.REGISTERED_KIND}', 'registration_id', reg_row.id)"
        ),
        payload_text_expr=(
            '\'{"kind":"registered","registration_id":\' || reg_row.id::text || \'}\''
        ),
        source_sql="reg_row",
        using=using,
    )
    job_selects.append(sel_sql)
    job_params.extend(sel_params)

    is_confirmed_signup = bool(
        registration.course_id
        and registration.email_confirmed
        and registration.status == CourseRegistration.Status.APPROVED
    )
    if is_confirmed_signup and cohort_has_signup_events(registration.course_id):
        get_job_handler(SIGNUP_EVENTS_HANDLER)
        _, sel_sql, sel_params = _job_select_clause(
            job_id=uuid.uuid4(),
            handler_name=SIGNUP_EVENTS_HANDLER,
            max_attempts=SIGNUP_EVENTS_MAX_ATTEMPTS,
            available_at=job_now_dt,
            corr_id=corr_id,
            key_expr="'cohort-signup-events:' || reg_row.id::text || ':confirmed'",
            payload_expr="jsonb_build_object('registration_id', reg_row.id)",
            payload_text_expr="'{\"registration_id\":' || reg_row.id::text || '}'",
            source_sql="reg_row",
            using=using,
        )
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    if fold_newsletter and new_user.newsletter_subscribed and new_user.newsletter_consented_at:
        get_job_handler(CHECKED_CONSENT_HANDLER)
        stamp_str = str(nl_stamp(new_user.newsletter_consented_at))
        _, sel_sql, sel_params = _job_select_clause(
            job_id=uuid.uuid4(),
            handler_name=CHECKED_CONSENT_HANDLER,
            max_attempts=NL_MAX_ATTEMPTS,
            available_at=job_now_dt,
            corr_id=corr_id,
            key_expr=f"'newsletter-consent-checked:' || u_row.id::text || ':{stamp_str}'",
            payload_expr="jsonb_build_object('user_id', u_row.id)",
            payload_text_expr="'{\"user_id\":' || u_row.id::text || '}'",
            source_sql="u_row",
            using=using,
        )
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    address_source = "locked_intent li CROSS JOIN single_email_user su"
    add_missing_sql = f"""INSERT INTO {ea_table} (user_id, email, verified, "primary")
        SELECT su.uid, li.email_normalized, TRUE, NOT EXISTS (
            SELECT 1 FROM {ea_table} ea WHERE ea.user_id = su.uid AND ea."primary"
        )
        FROM {address_source}
        WHERE EXISTS (SELECT 1 FROM confirmed_ev)
          AND NOT EXISTS (
              SELECT 1 FROM {ea_table} ea
              WHERE ea.user_id = su.uid AND UPPER(ea.email) = UPPER(li.email_normalized)
          )
    """
    res_url = result.url[:500]
    res_msg = result.message[:500]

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
    added_email AS ({add_missing_sql}),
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
    ),
    checks AS (
        SELECT
            EXISTS(
                SELECT 1 FROM {cr_table} cr
                WHERE cr.email_normalized = li.email_normalized
                  AND NOT cr.email_confirmed
                  AND cr.email_confirmation_sent_at >= %s
            ) AS wait_reg,
            EXISTS(
                SELECT 1 FROM {pcr_table} pcr
                JOIN {camp_table} camp ON camp.id = pcr.campaign_id
                WHERE pcr.email_normalized = li.email_normalized
                  AND pcr.completed_at IS NULL
                  AND pcr.expires_at > %s
                  AND camp.is_active
            ) AS wait_pcr,
            EXISTS(
                SELECT 1 FROM {er_table} er
                WHERE er.normalized_email = li.email_normalized
                  AND er.status = %s
                  AND er.verification_expires_at > %s
            ) AS wait_seat,
            EXISTS(
                SELECT 1 FROM {cr_table} cr
                WHERE cr.campaign_id = %s
                  AND cr.email_normalized = li.email_normalized
            ) AS camp_reg_by_email
        FROM locked_intent li
    ),
    fast_gate AS (
        SELECT (
            EXISTS(SELECT 1 FROM confirmed_ev)
            AND NOT EXISTS(SELECT 1 FROM candidate_ids)
            AND NOT ck.wait_reg
            AND NOT ck.wait_pcr
            AND NOT ck.wait_seat
            AND NOT ck.camp_reg_by_email
        ) AS ok
        FROM checks ck
    ),
    u_row AS ({u_ins_sql}),
    new_ident AS ({id_ins_sql}),
    new_ea AS ({ea_ins_sql}),
    lp_row AS ({lp_ins_sql}),
    reg_row AS ({reg_ins_sql}),
    pi_row AS (
        UPDATE {pi_table} SET
            user_id = u_row.id,
            completed_at = %s,
            verified_at = %s,
            result_url = %s,
            result_message = %s,
            entrance = '{{}}'::jsonb,
            answers = '{{}}'::jsonb
        FROM u_row
        WHERE {pi_table}.id = %s
        RETURNING {pi_table}.id
    ),
    new_jobs AS (
        {job_ins_head} {" UNION ALL ".join(job_selects)}
        ON CONFLICT DO NOTHING RETURNING id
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
        (SELECT wait_reg FROM checks),
        (SELECT wait_pcr FROM checks),
        (SELECT wait_seat FROM checks),
        EXISTS(SELECT 1 FROM {enr_table} e WHERE e.student_id = u.id),
        EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.email_normalized = li.email_normalized),
        EXISTS(SELECT 1 FROM {cr_table} cr WHERE cr.user_id = u.id),
        EXISTS(SELECT 1 FROM {app_table} a WHERE a.user_id = u.id),
        EXISTS(
            SELECT 1 FROM {cr_table} cr
            WHERE cr.campaign_id = %s
              AND (
                  cr.user_id = CASE WHEN c.matched_email THEN u.id END
                  OR cr.email_normalized = li.email_normalized
              )
        ),
        (SELECT id FROM u_row),
        (SELECT id FROM lp_row),
        (SELECT id FROM reg_row),
        (SELECT id FROM pi_row),
        ARRAY(SELECT id FROM new_jobs)
    FROM locked_intent li
    LEFT JOIN candidate_ids c ON TRUE
    LEFT JOIN {user_table} u ON u.id = c.uid
    LEFT JOIN {lp_table} lp ON lp.user_id = u.id
    ORDER BY u.id
    """
    all_params: list[Any] = [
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
        campaign.pk,
        *u_ins_params,
        *id_ins_params,
        *ea_ins_params,
        *lp_ins_params,
        *reg_ins_params,
        stamped,
        stamped,
        res_url,
        res_msg,
        intent.pk,
        *job_params,
        campaign.pk,
    ]
    with connection.cursor() as cursor:
        cursor.execute(sql, all_params)
        rows = cursor.fetchall()
    if not rows:
        raise IntentError("invalid")

    n_pi = len(pi_names)
    n_u = len(u_names)
    n_lp = len(lp_names)
    first = rows[0]
    fast_u_id, fast_lp_id, fast_reg_id, fast_pi_id, fast_job_ids = first[-5:]
    if fast_u_id is not None:
        new_user.pk = fast_u_id
        new_user._state.adding = False
        new_user._state.db = using
        if will_login:
            new_user._dtc_last_login_written = True  # type: ignore[attr-defined]
        _mark_new_user_skip(new_user.pk)
        note_user_created_in_request(new_user.pk)
        _seed_new_user_member_state(new_user, profile=new_profile)
        record_user_created(sender=User, instance=new_user, created=True)

        new_profile.pk = fast_lp_id
        new_profile.user_id = new_user.pk
        new_profile._state.adding = False
        new_profile._state.db = using

        registration.pk = fast_reg_id
        registration.user = new_user
        registration._state.adding = False
        registration._state.db = using

        locked = _hydrate_model(PendingIntent, pi_names, first[:n_pi], using=using)
        locked.pk = fast_pi_id
        locked.user = new_user
        locked.completed_at = now
        locked.verified_at = now
        locked.result_url = res_url
        locked.result_message = res_msg
        locked.entrance = {}
        locked.answers = {}
        locked._state.adding = False
        locked._state.db = using

        memo = current_memo()
        if memo is not None:
            memo[_registration_memo_key(campaign, new_user.pk)] = registration
        self_paced.apply_intent(registration, str(payload.get("intent") or ""))
        attribute_remembered_invite(registration, context.get(INVITE_KEY))
        flow.record_submitted(registration, user=new_user)

        created_uuids = [
            jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
            for jid in (fast_job_ids or ())
        ]
        if created_uuids:

            def _submit_all() -> None:
                for jid in created_uuids:
                    _best_effort_submit(jid)

            transaction.on_commit(_submit_all, using=using, robust=True)

        return None, (locked, new_user, result)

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
        tail = r[n_pi + n_u + n_lp : -5]
        if tail[0]:
            email_matches.append((user_obj, tail))
        if (user_obj.username or "").lower() == base.lower():
            username_taken = True

    user, tail = (
        email_matches[0] if len(email_matches) == 1 else (None, first[n_pi + n_u + n_lp : -5])
    )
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
    has_public_enrollments = has_enrollments
    already_done = locked.completed_at is not None
    locked._ob_email_reg = bool(has_email_regs)
    if user is not None and nl_activated:
        newsletter_consent._activate(user, now, newsletter_source)
        user.newsletter_preference_changed_at = now
        user._loaded_newsletter_subscribed = True
    prep = PgConfirmPrep(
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
        has_public_enrollments=bool(user is not None and has_public_enrollments),
        has_event_registration=False,
    )
    return prep, None


# ---- Phase 2: Single-CTE event completion (confirm & at_once) -------------


def try_pg_complete_event_cte(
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
    has_public_enrollments: bool = False,
    session_fold: PgSessionFold | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, CompletionResult, bool] | None:
    """Complete a clean first-time ``event`` seat + profile + intent + jobs in 1 SQL CTE."""

    if not is_postgres(using) or settings.COMMUNITY_BASE.get("JOBS_BACKEND") != "relay":
        return None

    from community_base.events.models import EventRegistration
    from community_base.jobs.dispatch import _best_effort_submit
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
    from courses.models.email_verification import EmailVerification
    from courses.models.learner_profile import learner_profile_for
    from courses.services.member_home_cache import note_user_created_in_request
    from event_registrants.models import EventOperatorConfig, EventRegistrationMeta
    from event_registrants.registrant_mail import CONFIRMED_HANDLER
    from events.identity import canonical_detail_path
    from events.lifecycle import accepts_registrations
    from events.queries import invalidate_event_record_caches_on_commit
    from events.registration import NEWSLETTER_SOURCE as EVENT_NL_SOURCE
    from events.registration_rules import is_gated

    from .handlers.event import EVENT_KEY
    from .services import _mark_new_user_skip, _seed_new_user_member_state

    raw_id = (intent.context or {}).get(EVENT_KEY)
    if not isinstance(raw_id, str) or not raw_id.isdigit():
        return None
    event_id = int(raw_id)
    memo = current_memo()
    fresh_key = ("onboarding.event.fresh", event_id)
    if memo is not None and fresh_key in memo:
        event = memo[fresh_key]
    else:
        from .handlers.event import _event

        try:
            event = _event(intent.context or {}, fresh=False)
        except ValidationError:
            return None
    if event is None or not accepts_registrations(event) or is_gated(event):
        return None

    try:
        config: EventOperatorConfig | None = event.operator_config
    except EventOperatorConfig.DoesNotExist:
        config = None

    page = canonical_detail_path(event)
    result = CompletionResult(
        url=f"{page}?registered=ok",
        message=f"You're registered for {event.title}. We emailed you the details.",
        followup=False,
    )

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    User = get_user_model()
    stamped = ops.adapt_datetimefield_value(now)

    ctes: list[str] = []
    params: list[Any] = []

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

    # Check that no EventRegistration exists yet for (event_id, normalized_email);
    # if one exists (cancelled, pending, or confirmed), write 0 rows and fall back.
    er_table = quote(EventRegistration._meta.db_table)
    ctes.append(
        f"seat_free AS ("
        f"SELECT 1 AS ok WHERE NOT EXISTS ("
        f"SELECT 1 FROM {er_table} er WHERE er.event_id = %s AND er.normalized_email = %s))"
    )
    params.extend([event.pk, intent.email_normalized])

    if create_user:
        new_user = User(email=intent.email_normalized, username=username, first_name="")
        new_user.set_unusable_password()
        if activate_newsletter_in_cte:
            newsletter_consent._activate(new_user, now, newsletter_source)
        if will_login:
            new_user.last_login = now
        u_sql, u_params = _compile_insert(new_user, using=using, source="seat_free", returning="id")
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
                f"FROM seat_free WHERE {u_table}.id = %s RETURNING {u_table}.id)"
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

    answers = intent.answers or {}
    display_name = str(
        answers.get("display_name") or user_obj.get_full_name() or user_obj.username or ""
    ).strip()[:200]
    consent_val: bool | None = True if intent.newsletter_consent else None
    consent_ver = settings.EVENT_NEWSLETTER_CONSENT_VERSION if intent.newsletter_consent else ""
    seat_id = uuid.uuid4()
    registration = EventRegistration(
        id=seat_id,
        event=event,
        normalized_email=intent.email_normalized,
        original_email=(intent.email or intent.email_normalized).strip(),
        display_name=display_name,
        status=EventRegistration.Status.CONFIRMED,
        verified_at=now,
        verification_expires_at=None,
        newsletter_consent=consent_val,
        newsletter_consent_version=consent_ver,
        newsletter_consent_source=EVENT_NL_SOURCE if consent_val else "",
        newsletter_consented_at=now if consent_val else None,
        abuse_metadata={},
        created_at=now,
        updated_at=now,
    )
    if create_user:
        seat_sql, seat_params = _compile_insert(
            registration,
            using=using,
            include_pk=True,
            references={"user_id": "id"},
            source="u_row",
            on_conflict='ON CONFLICT ("event_id", "normalized_email") DO NOTHING',
            returning="id",
        )
    else:
        registration.user = user_obj
        seat_sql, seat_params = _compile_insert(
            registration,
            using=using,
            include_pk=True,
            source="seat_free",
            on_conflict='ON CONFLICT ("event_id", "normalized_email") DO NOTHING',
            returning="id",
        )
    ctes.append(f"seat_row AS ({seat_sql})")
    params.extend(seat_params)

    collect_company = config is not None and config.collect_company
    raw_sponsor = answers.get("sponsor_sharing_consent")
    sponsor_bool = raw_sponsor if isinstance(raw_sponsor, bool) else None
    sharing = sponsor_bool if (config is not None and config.sponsor_sharing_enabled) else None
    meta_obj = EventRegistrationMeta(
        company=str(answers.get("company") or "").strip()[:200] if collect_company else "",
        sponsor_sharing_consent=sharing,
        sponsor_sharing_consented_at=now if sharing is not None else None,
        created_at=now,
        updated_at=now,
    )
    meta_sql, meta_params = _compile_insert(
        meta_obj,
        using=using,
        references={"registration_id": "id"},
        source="seat_row",
        returning="id",
    )
    ctes.append(f"meta_row AS ({meta_sql})")
    params.extend(meta_params)

    effective_profile, no_profile, profile_written, changed_fields = _build_entrance_profile_cte(
        intent=intent,
        user_obj=user_obj,
        create_user=create_user,
        existing_profile=existing_profile,
        ctes=ctes,
        params=params,
        using=using,
        gate_source=None if create_user else "seat_row",
    )

    res_url = result.url[:500]
    res_msg = result.message[:500]
    pi_table = quote(PendingIntent._meta.db_table)
    if intent.pk is None:
        intent_copy = PendingIntent(
            public_id=intent.public_id,
            action=intent.action,
            context=intent.context,
            email=intent.email,
            email_normalized=intent.email_normalized,
            user=user_obj,
            token_hash=intent.token_hash,
            expires_at=intent.expires_at,
            newsletter_consent=intent.newsletter_consent,
            consented_at=intent.consented_at,
            completed_at=now,
            verified_at=now if proven else None,
            result_url=res_url,
            result_message=res_msg,
            entrance={},
            answers={},
        )
        pi_sql, pi_params = _compile_insert(
            intent_copy, using=using, source="seat_row", returning="id"
        )
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    elif create_user:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = u_row.id, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM u_row CROSS JOIN seat_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend([stamped, stamped if proven else None, res_url, res_msg, intent.pk])
    else:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = %s, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM seat_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend(
            [user_obj.pk, stamped, stamped if proven else None, res_url, res_msg, intent.pk]
        )

    corr_id = current_context().correlation_id or ""
    job_now_dt = timezone.now()
    job_selects: list[str] = []
    job_params: list[Any] = []

    get_job_handler(CONFIRMED_HANDLER)
    seat_id_str = str(seat_id)
    job_ins_head, sel_sql, sel_params = _job_select_clause(
        job_id=uuid.uuid4(),
        handler_name=CONFIRMED_HANDLER,
        max_attempts=5,
        available_at=job_now_dt,
        corr_id=corr_id,
        key_expr=f"'{CONFIRMED_HANDLER}:{seat_id_str}:1'",
        payload_expr=(
            f"jsonb_build_object('registration_id', '{seat_id_str}', 'registration_version', 1)"
        ),
        payload_text_expr=f'\'{{"registration_id":"{seat_id_str}","registration_version":1}}\'',
        source_sql="seat_row",
        using=using,
    )
    job_selects.append(sel_sql)
    job_params.extend(sel_params)

    nl_consented_at = (
        now
        if (not create_user and activate_newsletter_in_cte and not user_obj.newsletter_subscribed)
        else user_obj.newsletter_consented_at
    )
    nl_active = bool(
        (not create_user and activate_newsletter_in_cte) or user_obj.newsletter_subscribed
    )
    if queue_newsletter_job and nl_active and nl_consented_at:
        get_job_handler(CHECKED_CONSENT_HANDLER)
        stamp_str = str(nl_stamp(nl_consented_at))
        if create_user:
            _, sel_sql, sel_params = _job_select_clause(
                job_id=uuid.uuid4(),
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                available_at=job_now_dt,
                corr_id=corr_id,
                key_expr=f"'newsletter-consent-checked:' || u_row.id::text || ':{stamp_str}'",
                payload_expr="jsonb_build_object('user_id', u_row.id)",
                payload_text_expr="'{\"user_id\":' || u_row.id::text || '}'",
                source_sql="u_row CROSS JOIN seat_row",
                using=using,
            )
        else:
            uid_int = int(user_obj.pk)
            _, sel_sql, sel_params = _job_select_clause(
                job_id=uuid.uuid4(),
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                available_at=job_now_dt,
                corr_id=corr_id,
                key_expr=f"'newsletter-consent-checked:{uid_int}:{stamp_str}'",
                payload_expr=f"jsonb_build_object('user_id', {uid_int}::bigint)",
                payload_text_expr=f"'{{\"user_id\":{uid_int}}}'",
                source_sql="seat_row",
                using=using,
            )
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    ctes.append(
        f"new_jobs AS ({job_ins_head} {' UNION ALL '.join(job_selects)} "
        f"ON CONFLICT DO NOTHING RETURNING id)"
    )
    params.extend(job_params)

    sess_sel = _append_session_fold_cte(
        ctes,
        params,
        session_fold,
        using=using,
        condition_sql="EXISTS(SELECT 1 FROM seat_row)",
    )

    u_sel = "(SELECT id FROM u_row)" if create_user else "%s::bigint"
    lp_sel = "(SELECT id FROM lp_row)" if profile_written else "NULL::bigint"
    final_sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT (SELECT id FROM seat_row), {u_sel}, {lp_sel}, "
        f"(SELECT id FROM pi_row), ARRAY(SELECT id FROM new_jobs), {sess_sel}"
    )
    if not create_user:
        params.append(user_obj.pk)

    with connection.cursor() as cursor:
        cursor.execute(final_sql, params)
        inserted_seat_id, u_id, lp_id, pi_id, inserted_job_ids, session_folded = cursor.fetchone()

    if inserted_seat_id is None:
        return None

    if memo is not None:
        memo.pop(fresh_key, None)

    if create_user:
        user_obj.pk = u_id
        user_obj._state.adding = False
        user_obj._state.db = using
        if will_login:
            user_obj._dtc_last_login_written = True
        _mark_new_user_skip(user_obj.pk)
        note_user_created_in_request(user_obj.pk)
        _seed_new_user_member_state(
            user_obj, profile=effective_profile if profile_written else None
        )
        record_user_created(sender=User, instance=user_obj, created=True)
    elif activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
        newsletter_consent._activate(user_obj, now, newsletter_source)
        user_obj.newsletter_preference_changed_at = now
        user_obj._loaded_newsletter_subscribed = True

    if no_profile and profile_written and effective_profile is not None:
        effective_profile.pk = lp_id
        effective_profile.user_id = user_obj.pk
        effective_profile._state.adding = False
        effective_profile._state.db = using

    intent.pk = pi_id
    intent.user = user_obj
    intent.completed_at = now
    intent.verified_at = now if proven else None
    intent.result_url = res_url
    intent.result_message = res_msg
    intent.entrance = {}
    intent.answers = {}
    intent._state.adding = False
    intent._state.db = using

    invalidate_event_record_caches_on_commit()
    _emit_learner_profile_signals(
        user_obj=user_obj,
        effective_profile=effective_profile,
        create_user=create_user,
        no_profile=no_profile,
        profile_written=profile_written,
        changed_fields=changed_fields,
        has_enrollments=has_enrollments,
        has_public_enrollments=has_public_enrollments,
        using=using,
    )

    created_uuids = [
        jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
        for jid in (inserted_job_ids or ())
    ]
    if created_uuids:

        def _submit_all() -> None:
            for jid in created_uuids:
                _best_effort_submit(jid)

        transaction.on_commit(_submit_all, using=using, robust=True)

    return user_obj, result, bool(session_folded)


# ---- Phase 2: Single-CTE series completion (confirm & at_once) ------------


def try_pg_complete_series_cte(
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
    has_enrollments: bool,
    has_public_enrollments: bool = False,
    session_fold: PgSessionFold | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, CompletionResult, bool] | None:
    """Complete a clean first-time ``series`` standing signup + seats + mail in 1 SQL CTE."""

    if not is_postgres(using):
        return None

    from community_base.events.models import (
        Event,
        EventRegistration,
        EventSeries,
        SeriesOccurrenceOptOut,
        SeriesRegistration,
    )
    from community_base.events.registration import (
        SERIES_ENROLLMENT_REGISTRATION,
        SERIES_SEAT_SOURCE,
    )
    from community_base.events.signals import series_registered
    from community_base.jobs.dispatch import _best_effort_submit, hash_payload
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.jobs.registry import validate_payload
    from community_base.kernel.access import can_access
    from community_base.kernel.context import current_context
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import (
        _context_hash,
        _related_reference,
        _transport_options,
    )
    from django.contrib.auth import get_user_model
    from django.urls import reverse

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
    from core.mail_context import site_url as mail_site_url
    from core.page_cache import note_model_write
    from core.request_cache import current_memo
    from core.ttl_cache import invalidate_ttl_caches_for_model
    from courses.models.learner_profile import learner_profile_for
    from courses.services.member_home_cache import note_user_created_in_request
    from event_registrants.models import EventRegistrationMeta
    from events.lifecycle import PUBLISHED_STATUS, PUBLISHED_STATUSES
    from events.queries import invalidate_event_record_caches
    from events.registration_rules import is_gated
    from events.series_mail import SERIES_REGISTERED

    from .handlers.series import SERIES_KEY
    from .jobs import DELIVER_HANDLER, DELIVER_MAX_ATTEMPTS, mail_policy
    from .services import _mark_new_user_skip, _seed_new_user_member_state

    # Fall back when a test attaches an extra series_registered receiver.
    if len(series_registered.receivers) != 1:
        return None

    raw_id = (intent.context or {}).get(SERIES_KEY)
    if not isinstance(raw_id, str) or not raw_id.isdigit():
        return None
    series_id = int(raw_id)
    memo = current_memo()
    fresh_key = ("onboarding.series.fresh", series_id)
    occ_key = ("onboarding.series.occurrences", series_id)
    if memo is None or fresh_key not in memo or occ_key not in memo:
        return None
    series = memo[fresh_key]
    occurrences: list[Any] = list(memo[occ_key] or ())

    User = get_user_model()
    if create_user:
        user_obj: Any = User(email=intent.email_normalized, username=username, first_name="")
        user_obj.set_unusable_password()
        if activate_newsletter_in_cte:
            newsletter_consent._activate(user_obj, now, newsletter_source)
        if will_login:
            user_obj.last_login = now
    else:
        assert user is not None
        user_obj = user
        if not user_obj.is_active:
            return None

    if series is None or not series.is_active or not can_access(user_obj, series):
        return None
    for ev in occurrences:
        if (
            ev.status != PUBLISHED_STATUS
            or ev.start_datetime <= now
            or is_gated(ev)
            or ev.max_participants
            or not can_access(user_obj, ev)
        ):
            return None

    policy_key = ("onboarding.series.mail_policy", intent.email_normalized)
    if policy_key in memo:
        policy = memo.pop(policy_key)
    else:
        policy = mail_policy(
            SERIES_REGISTERED,
            category="events",
            to=intent.email_normalized,
            user=None if create_user else user_obj,
        )

    result = CompletionResult(
        url=reverse("event-series-detail", kwargs={"slug": series.slug}),
        message=f"You're registered for {series.name}.",
        followup=False,
    )

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    stamped = ops.adapt_datetimefield_value(now)

    es_table = quote(EventSeries._meta.db_table)
    ev_table = quote(Event._meta.db_table)
    sr_table = quote(SeriesRegistration._meta.db_table)
    er_table = quote(EventRegistration._meta.db_table)
    opt_table = quote(SeriesOccurrenceOptOut._meta.db_table)
    pi_table = quote(PendingIntent._meta.db_table)

    occ_ids = [int(ev.pk) for ev in occurrences]
    legacy_statuses = [s for s in PUBLISHED_STATUSES if s != PUBLISHED_STATUS]

    ctes: list[str] = []
    params: list[Any] = []

    ctes.append(
        f"locked_series AS ("
        f"SELECT id FROM {es_table} WHERE id = %s AND is_active FOR NO KEY UPDATE)"
    )
    params.append(series.pk)

    ctes.append(
        f"locked_events AS ("
        f"SELECT id FROM {ev_table} "
        f"WHERE event_series_id = %s AND status = %s AND start_datetime > %s "
        f"ORDER BY start_datetime, id FOR UPDATE)"
    )
    params.extend([series.pk, PUBLISHED_STATUS, stamped])

    # Clean fast-path check under locks: series still active, exact occurrence set
    # matches, no legacy-status future occurrences, no existing SeriesRegistration
    # or EventRegistration on these occurrences.
    clean_conds = [
        "EXISTS(SELECT 1 FROM locked_series)",
        "ARRAY(SELECT id FROM locked_events) = %s::bigint[]",
        (
            f"NOT EXISTS(SELECT 1 FROM {ev_table} le "
            f"WHERE le.event_series_id = %s AND le.start_datetime > %s AND le.status = ANY(%s))"
        ),
    ]
    params.extend([occ_ids, series.pk, stamped, legacy_statuses])
    if not create_user:
        clean_conds.append(
            f"NOT EXISTS(SELECT 1 FROM {sr_table} sr WHERE sr.series_id = %s AND sr.user_id = %s)"
        )
        params.extend([series.pk, user_obj.pk])
    if occ_ids:
        if create_user:
            clean_conds.append(
                f"NOT EXISTS(SELECT 1 FROM {er_table} er "
                f"WHERE er.event_id = ANY(%s::bigint[]) AND er.normalized_email = %s)"
            )
            params.extend([occ_ids, intent.email_normalized])
        else:
            clean_conds.append(
                f"NOT EXISTS(SELECT 1 FROM {er_table} er "
                f"WHERE er.event_id = ANY(%s::bigint[]) "
                f"AND (er.normalized_email = %s OR er.user_id = %s))"
            )
            params.extend([occ_ids, intent.email_normalized, user_obj.pk])

    ctes.append(f"series_clean AS (SELECT 1 AS ok WHERE {' AND '.join(clean_conds)})")

    if create_user:
        u_sql, u_params = _compile_insert(
            user_obj, using=using, source="series_clean", returning="id"
        )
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
        existing_profile = None
    else:
        if activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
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
                f"FROM series_clean WHERE {u_table}.id = %s RETURNING {u_table}.id)"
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

    effective_profile, no_profile, profile_written, changed_fields = _build_entrance_profile_cte(
        intent=intent,
        user_obj=user_obj,
        create_user=create_user,
        existing_profile=existing_profile,
        ctes=ctes,
        params=params,
        using=using,
        gate_source=None if create_user else "series_clean",
    )

    standing_proto = SeriesRegistration(series=series, registered_at=now)
    if create_user:
        sr_sql, sr_params = _compile_insert(
            standing_proto,
            using=using,
            references={"user_id": "id"},
            source="u_row",
            returning="id",
        )
    else:
        standing_proto.user = user_obj
        sr_sql, sr_params = _compile_insert(
            standing_proto,
            using=using,
            source="series_clean",
            returning="id",
        )
    ctes.append(f"standing_row AS ({sr_sql})")
    params.extend(sr_params)

    if not create_user:
        ctes.append(
            f"del_optouts AS ("
            f"DELETE FROM {opt_table} USING standing_row "
            f"WHERE {opt_table}.series_id = %s AND {opt_table}.user_id = %s)"
        )
        params.extend([series.pk, user_obj.pk])

    if occurrences:
        display_name = ((user_obj.get_full_name() or "") or (user_obj.username or ""))[:200]
        seat_selects: list[str] = []
        seat_params: list[Any] = []
        seat_head = ""
        for ev in occurrences:
            seat_obj = EventRegistration(
                id=uuid.uuid4(),
                event=ev,
                original_email=user_obj.email,
                normalized_email=intent.email_normalized,
                display_name=display_name,
                status=EventRegistration.Status.CONFIRMED,
                verified_at=now,
                acquisition_metadata={
                    "source": SERIES_SEAT_SOURCE,
                    "series_enrollment": SERIES_ENROLLMENT_REGISTRATION,
                    "series_id": series.pk,
                },
                created_at=now,
                updated_at=now,
            )
            if create_user:
                ins_s, ins_p = _compile_insert(
                    seat_obj,
                    using=using,
                    include_pk=True,
                    references={"user_id": "id"},
                    source="u_row",
                    typed_nulls=True,
                )
            else:
                seat_obj.user = user_obj
                ins_s, ins_p = _compile_insert(
                    seat_obj,
                    using=using,
                    include_pk=True,
                    source="standing_row",
                    typed_nulls=True,
                )
            head, body = ins_s.split(") ", 1)
            seat_head = f"{head})"
            seat_selects.append(body)
            seat_params.extend(ins_p)

        ctes.append(
            f"seat_rows AS ({seat_head} {' UNION ALL '.join(seat_selects)} "
            f'ON CONFLICT ("event_id", "normalized_email") DO NOTHING RETURNING id)'
        )
        params.extend(seat_params)

        meta_proto = EventRegistrationMeta(
            company="",
            sponsor_sharing_consent=None,
            sponsor_sharing_consented_at=None,
            created_at=now,
            updated_at=now,
        )
        m_sql, m_params = _compile_insert(
            meta_proto,
            using=using,
            references={"registration_id": "id"},
            source="seat_rows",
            on_conflict="ON CONFLICT DO NOTHING",
        )
        ctes.append(f"meta_rows AS ({m_sql})")
        params.extend(m_params)

    # Series standing confirmation email delivery (replaces post-commit 9-query send_package_mail)
    mail_ctx = {
        "series_name": series.name,
        "series_url": f"{mail_site_url()}/events/series/{series.slug}",
    }
    extra = {"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None
    delivery_id = uuid.uuid4()
    related_type, related_id = _related_reference(None)
    delivery = EmailDelivery(
        id=delivery_id,
        idempotency_key="__placeholder__",
        state=EmailDelivery.State.PENDING if policy.allowed else EmailDelivery.State.SUPPRESSED,
        reason_code="" if policy.allowed else policy.reason,
        context_data=mail_ctx,
        job=None,
        template_version=policy.template_version,
        purpose=SERIES_REGISTERED,
        category="events",
        template_key=SERIES_REGISTERED,
        recipient_email=intent.email_normalized,
        recipient_user_id=None if create_user else user_obj.pk,
        context_hash=_context_hash(checked_context(SERIES_REGISTERED, mail_ctx)),
        transport_options=_transport_options(extra),
        sender_id="",
        related_object_type=related_type,
        related_object_id=related_id,
    )
    del_refs: dict[str, str] = {
        "idempotency_key": f"'{SERIES_REGISTERED}:' || standing_row.id::text",
    }
    if create_user:
        del_refs["recipient_user_id"] = "u_row.id"
        del_source = "standing_row CROSS JOIN u_row"
    else:
        del_source = "standing_row"
    del_sql, del_params = _compile_insert(
        delivery,
        using=using,
        include_pk=True,
        references=del_refs,
        source=del_source,
        on_conflict="ON CONFLICT DO NOTHING",
        returning="id, idempotency_key",
    )
    ctes.append(f"delivery AS ({del_sql})")
    params.extend(del_params)

    res_url = result.url[:500]
    res_msg = result.message[:500]
    if intent.pk is None:
        intent_copy = PendingIntent(
            public_id=intent.public_id,
            action=intent.action,
            context=intent.context,
            email=intent.email,
            email_normalized=intent.email_normalized,
            user=user_obj,
            token_hash=intent.token_hash,
            expires_at=intent.expires_at,
            newsletter_consent=intent.newsletter_consent,
            consented_at=intent.consented_at,
            completed_at=now,
            verified_at=now if proven else None,
            result_url=res_url,
            result_message=res_msg,
            entrance={},
            answers={},
        )
        pi_sql, pi_params = _compile_insert(
            intent_copy, using=using, source="standing_row", returning="id"
        )
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    elif create_user:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = u_row.id, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM u_row CROSS JOIN standing_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend([stamped, stamped if proven else None, res_url, res_msg, intent.pk])
    else:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = %s, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM standing_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend(
            [user_obj.pk, stamped, stamped if proven else None, res_url, res_msg, intent.pk]
        )

    corr_id = current_context().correlation_id or ""
    job_now_dt = timezone.now()
    job_selects: list[str] = []
    job_params: list[Any] = []
    job_ins_head = ""

    if policy.allowed:
        get_job_handler(DELIVER_HANDLER)
        del_payload = validate_payload({"delivery_id": str(delivery_id)})
        del_payload_json = f'{{"delivery_id":"{delivery_id}"}}'
        job_ins_head, sel_sql, sel_params = _job_select_clause(
            job_id=uuid.uuid4(),
            handler_name=DELIVER_HANDLER,
            max_attempts=DELIVER_MAX_ATTEMPTS,
            available_at=job_now_dt,
            corr_id=corr_id,
            key_expr="'mail:' || delivery.idempotency_key",
            payload_expr=f"'{del_payload_json}'::jsonb",
            payload_text_expr=f"'{del_payload_json}'",
            source_sql="delivery",
            using=using,
        )
        _ = hash_payload(del_payload)
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    nl_consented_at = (
        now
        if (not create_user and activate_newsletter_in_cte and not user_obj.newsletter_subscribed)
        else user_obj.newsletter_consented_at
    )
    nl_active = bool(
        (not create_user and activate_newsletter_in_cte) or user_obj.newsletter_subscribed
    )
    if queue_newsletter_job and nl_active and nl_consented_at:
        get_job_handler(CHECKED_CONSENT_HANDLER)
        stamp_str = str(nl_stamp(nl_consented_at))
        if create_user:
            head, sel_sql, sel_params = _job_select_clause(
                job_id=uuid.uuid4(),
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                available_at=job_now_dt,
                corr_id=corr_id,
                key_expr=f"'newsletter-consent-checked:' || u_row.id::text || ':{stamp_str}'",
                payload_expr="jsonb_build_object('user_id', u_row.id)",
                payload_text_expr="'{\"user_id\":' || u_row.id::text || '}'",
                source_sql="u_row CROSS JOIN standing_row",
                using=using,
            )
        else:
            uid_int = int(user_obj.pk)
            head, sel_sql, sel_params = _job_select_clause(
                job_id=uuid.uuid4(),
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                available_at=job_now_dt,
                corr_id=corr_id,
                key_expr=f"'newsletter-consent-checked:{uid_int}:{stamp_str}'",
                payload_expr=f"jsonb_build_object('user_id', {uid_int}::bigint)",
                payload_text_expr=f"'{{\"user_id\":{uid_int}}}'",
                source_sql="standing_row",
                using=using,
            )
        if not job_ins_head:
            job_ins_head = head
        job_selects.append(sel_sql)
        job_params.extend(sel_params)

    if job_selects:
        ctes.append(
            f"new_jobs AS ({job_ins_head} {' UNION ALL '.join(job_selects)} "
            f"ON CONFLICT DO NOTHING RETURNING id)"
        )
        params.extend(job_params)

    sess_sel = _append_session_fold_cte(
        ctes,
        params,
        session_fold,
        using=using,
        condition_sql="EXISTS(SELECT 1 FROM standing_row)",
    )

    u_sel = "(SELECT id FROM u_row)" if create_user else "%s::bigint"
    lp_sel = "(SELECT id FROM lp_row)" if profile_written else "NULL::bigint"
    jobs_sel = "ARRAY(SELECT id FROM new_jobs)" if job_selects else "ARRAY[]::uuid[]"
    final_sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT (SELECT id FROM standing_row), {u_sel}, {lp_sel}, "
        f"(SELECT id FROM pi_row), {jobs_sel}, {sess_sel}"
    )
    if not create_user:
        params.append(user_obj.pk)

    with connection.cursor() as cursor:
        cursor.execute(final_sql, params)
        standing_id, u_id, lp_id, pi_id, inserted_job_ids, session_folded = cursor.fetchone()

    if standing_id is None:
        return None

    memo.pop(fresh_key, None)

    if create_user:
        user_obj.pk = u_id
        user_obj._state.adding = False
        user_obj._state.db = using
        if will_login:
            user_obj._dtc_last_login_written = True
        _mark_new_user_skip(user_obj.pk)
        note_user_created_in_request(user_obj.pk)
        _seed_new_user_member_state(
            user_obj, profile=effective_profile if profile_written else None
        )
        record_user_created(sender=User, instance=user_obj, created=True)
    elif activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
        newsletter_consent._activate(user_obj, now, newsletter_source)
        user_obj.newsletter_preference_changed_at = now
        user_obj._loaded_newsletter_subscribed = True

    if no_profile and profile_written and effective_profile is not None:
        effective_profile.pk = lp_id
        effective_profile.user_id = user_obj.pk
        effective_profile._state.adding = False
        effective_profile._state.db = using

    intent.pk = pi_id
    intent.user = user_obj
    intent.completed_at = now
    intent.verified_at = now if proven else None
    intent.result_url = res_url
    intent.result_message = res_msg
    intent.entrance = {}
    intent.answers = {}
    intent._state.adding = False
    intent._state.db = using

    note_model_write(SeriesRegistration)
    invalidate_ttl_caches_for_model(SeriesRegistration)
    invalidate_ttl_caches_for_model(SeriesOccurrenceOptOut)
    if occurrences:
        note_model_write(EventRegistration)
        invalidate_ttl_caches_for_model(EventRegistration)
        invalidate_ttl_caches_for_model(EventRegistrationMeta)
        invalidate_event_record_caches()

    _emit_learner_profile_signals(
        user_obj=user_obj,
        effective_profile=effective_profile,
        create_user=create_user,
        no_profile=no_profile,
        profile_written=profile_written,
        changed_fields=changed_fields,
        has_enrollments=has_enrollments,
        has_public_enrollments=has_public_enrollments,
        using=using,
    )

    created_uuids = [
        jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
        for jid in (inserted_job_ids or ())
    ]
    if created_uuids:

        def _submit_all() -> None:
            for jid in created_uuids:
                _best_effort_submit(jid)

        transaction.on_commit(_submit_all, using=using, robust=True)

    return user_obj, result, bool(session_folded)


# ---- Phase 2: Single-CTE newsletter completion (confirm & at_once) --------


def try_pg_complete_newsletter_cte(
    *,
    intent: PendingIntent,
    user: Any | None,
    create_user: bool,
    username: str,
    proven: bool,
    now: datetime,
    will_login: bool,
    has_enrollments: bool,
    has_public_enrollments: bool = False,
    session_fold: PgSessionFold | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, CompletionResult, bool] | None:
    """Complete a ``newsletter`` signup + account list consent + job in 1 SQL CTE."""

    if not is_postgres(using):
        return None

    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context
    from django.contrib.auth import get_user_model
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    from django.urls import reverse

    from accounts.signals import record_user_created
    from accounts_ext.models import IdentityState
    from core.models import PendingNewsletterSignup
    from core.newsletter import (
        MESSAGES as NL_MESSAGES,
    )
    from core.newsletter import (
        NEWSLETTER_JOB_DELAY,
        NEWSLETTER_REQUEUE_AFTER,
        NEWSLETTER_SUBSCRIBE_HANDLER,
        _relay_base_url,
    )
    from courses.models.learner_profile import learner_profile_for
    from courses.services.member_home_cache import note_user_created_in_request

    from .handlers.newsletter import (
        MAX_PAGE_LENGTH,
        PAGE_KEY,
    )
    from .handlers.newsletter import (
        NEWSLETTER_SOURCE as NL_FORM_SOURCE,
    )
    from .services import _mark_new_user_skip, _seed_new_user_member_state

    email_norm = intent.email_normalized
    if not email_norm or not _relay_base_url():
        return None
    try:
        validate_email(email_norm)
    except ValidationError:
        return None

    page = str((intent.answers or {}).get(PAGE_KEY) or "").strip()[:MAX_PAGE_LENGTH]
    result = CompletionResult(
        url=reverse("newsletter"),
        message=NL_MESSAGES["subscribed"],
        followup=False,
    )

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    User = get_user_model()
    stamped = ops.adapt_datetimefield_value(now)
    requeue_cutoff = ops.adapt_datetimefield_value(now - NEWSLETTER_REQUEUE_AFTER)

    ctes: list[str] = []
    params: list[Any] = []

    if create_user:
        new_user = User(email=email_norm, username=username, first_name="")
        new_user.set_unusable_password()
        newsletter_consent._activate(new_user, now, NL_FORM_SOURCE)
        new_user.newsletter_preference_changed_at = now
        if will_login:
            new_user.last_login = now
        u_sql, u_params = _compile_insert(new_user, using=using, returning="id")
        ctes.append(f"u_row AS ({u_sql})")
        params.extend(u_params)

        ident = IdentityState(normalized_email=email_norm)
        id_sql, id_params = _compile_insert(
            ident, using=using, references={"user_id": "id"}, source="u_row"
        )
        ctes.append(f"new_ident AS ({id_sql})")
        params.extend(id_params)

        ea = EmailAddress(email=email_norm, verified=True, primary=True)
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
        if not user_obj.newsletter_subscribed:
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
                    NL_FORM_SOURCE,
                    user_obj.pk,
                ]
            )
        existing_profile = learner_profile_for(user_obj)

    effective_profile, no_profile, profile_written, changed_fields = _build_entrance_profile_cte(
        intent=intent,
        user_obj=user_obj,
        create_user=create_user,
        existing_profile=existing_profile,
        ctes=ctes,
        params=params,
        using=using,
    )

    pns_table = quote(PendingNewsletterSignup._meta.db_table)
    ctes.append(
        f"existing_pns AS ("
        f"SELECT id, queued_at, dispatches FROM {pns_table} "
        f"WHERE normalized_email = %s FOR UPDATE)"
    )
    params.append(email_norm)

    pns_new = PendingNewsletterSignup(
        normalized_email=email_norm, page=page, queued_at=now, dispatches=1
    )
    pns_ins_sql, pns_ins_params = _compile_insert(
        pns_new,
        using=using,
        source="(SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM existing_pns)) AS _no_pns",
        on_conflict="ON CONFLICT (normalized_email) DO NOTHING",
        returning="id, dispatches",
    )
    ctes.append(f"ins_pns AS ({pns_ins_sql})")
    params.extend(pns_ins_params)

    ctes.append(
        f"req_pns AS ("
        f"UPDATE {pns_table} SET dispatches = existing_pns.dispatches + 1, queued_at = %s "
        f"FROM existing_pns "
        f"WHERE {pns_table}.id = existing_pns.id AND existing_pns.queued_at <= %s "
        f"RETURNING {pns_table}.id, {pns_table}.dispatches)"
    )
    params.extend([stamped, requeue_cutoff])

    ctes.append(
        "active_pns AS ("
        "SELECT id, dispatches FROM ins_pns "
        "UNION ALL "
        "SELECT id, dispatches FROM req_pns)"
    )

    get_job_handler(NEWSLETTER_SUBSCRIBE_HANDLER)
    corr_id = current_context().correlation_id or ""
    nl_avail = timezone.now() + NEWSLETTER_JOB_DELAY
    job_ins_head, sel_sql, sel_params = _job_select_clause(
        job_id=uuid.uuid4(),
        handler_name=NEWSLETTER_SUBSCRIBE_HANDLER,
        max_attempts=5,
        available_at=nl_avail,
        corr_id=corr_id,
        key_expr=(
            "'newsletter-signup:' || active_pns.id::text || ':' || active_pns.dispatches::text"
        ),
        payload_expr=(
            "jsonb_build_object('signup_id', active_pns.id, 'dispatch', active_pns.dispatches)"
        ),
        payload_text_expr=(
            "'{\"dispatch\":' || active_pns.dispatches::text || "
            "',\"signup_id\":' || active_pns.id::text || '}'"
        ),
        source_sql="active_pns",
        using=using,
    )
    ctes.append(f"nl_job AS ({job_ins_head} {sel_sql} ON CONFLICT DO NOTHING RETURNING id)")
    params.extend(sel_params)

    res_url = result.url[:500]
    res_msg = result.message[:500]
    pi_table = quote(PendingIntent._meta.db_table)
    if intent.pk is None:
        intent.user = user_obj
        intent.completed_at = now
        intent.verified_at = now if proven else None
        intent.result_url = res_url
        intent.result_message = res_msg
        intent.entrance = {}
        intent.answers = {}
        pi_sql, pi_params = _compile_insert(intent, using=using, returning="id")
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    elif create_user:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = u_row.id, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM u_row WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend([stamped, stamped if proven else None, res_url, res_msg, intent.pk])
    else:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = %s, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend(
            [user_obj.pk, stamped, stamped if proven else None, res_url, res_msg, intent.pk]
        )

    sess_sel = _append_session_fold_cte(ctes, params, session_fold, using=using)

    u_sel = "(SELECT id FROM u_row)" if create_user else "%s::bigint"
    lp_sel = "(SELECT id FROM lp_row)" if profile_written else "NULL::bigint"
    final_sql = (
        f"WITH {', '.join(ctes)} SELECT {u_sel}, {lp_sel}, (SELECT id FROM pi_row), {sess_sel}"
    )
    if not create_user:
        params.append(user_obj.pk)

    with connection.cursor() as cursor:
        cursor.execute(final_sql, params)
        u_id, lp_id, pi_id, session_folded = cursor.fetchone()

    if create_user:
        user_obj.pk = u_id
        user_obj._state.adding = False
        user_obj._state.db = using
        if will_login:
            user_obj._dtc_last_login_written = True
        _mark_new_user_skip(user_obj.pk)
        note_user_created_in_request(user_obj.pk)
        _seed_new_user_member_state(
            user_obj, profile=effective_profile if profile_written else None
        )
        record_user_created(sender=User, instance=user_obj, created=True)
    elif not user_obj.newsletter_subscribed:
        newsletter_consent._activate(user_obj, now, NL_FORM_SOURCE)
        user_obj.newsletter_preference_changed_at = now
        user_obj._loaded_newsletter_subscribed = True
        from courses.services.member_home_cache import forget_member_home

        forget_member_home(user_obj.pk)

    if no_profile and profile_written and effective_profile is not None:
        effective_profile.pk = lp_id
        effective_profile.user_id = user_obj.pk
        effective_profile._state.adding = False
        effective_profile._state.db = using

    intent.pk = pi_id
    intent.user = user_obj
    intent.completed_at = now
    intent.verified_at = now if proven else None
    intent.result_url = res_url
    intent.result_message = res_msg
    intent.entrance = {}
    intent.answers = {}
    intent._state.adding = False
    intent._state.db = using

    _emit_learner_profile_signals(
        user_obj=user_obj,
        effective_profile=effective_profile,
        create_user=create_user,
        no_profile=no_profile,
        profile_written=profile_written,
        changed_fields=changed_fields,
        has_enrollments=has_enrollments,
        has_public_enrollments=has_public_enrollments,
        using=using,
    )

    return user_obj, result, bool(session_folded)


# ---- Phase 2: Single-CTE Slack completion after graph lock ----------------


#: The Slack graph lock row (``slack_access.services._lock``).
_GRAPH_LOCK_KEY = "graph"


@dataclass
class SlackBatchPrelude:
    """Write-only statements that ride the Slack completion batch after the lock.

    The Join Slack submit's rules-acknowledgement ``INSERT`` was its own
    autocommitted primary round trip ahead of the completion (intake
    9d9d2331).  Offered here, it goes out in the completion's one
    ``execute`` instead -- in the same transaction, so it commits or rolls
    back with the request.  ``sent`` tells the caller whether it did; when it
    did not (no at-once Slack completion, a fallback path, a rollback), the
    caller writes it on its own as before.
    """

    statements: list[tuple[str, list[Any]]]
    sent: bool = False


_slack_batch_prelude: ContextVar[SlackBatchPrelude | None] = ContextVar(
    "onboarding_slack_batch_prelude", default=None
)


@contextmanager
def slack_batch_prelude(prelude: SlackBatchPrelude | None) -> Iterator[None]:
    """Offer ``prelude`` to a Slack completion batch run inside this block."""

    token = _slack_batch_prelude.set(prelude)
    try:
        yield
    finally:
        _slack_batch_prelude.reset(token)


@dataclass(frozen=True)
class _GraphLockBatch:
    sql: str
    params: list[Any]
    #: Result sets before the completion's own: row INSERT, lock, prelude writes.
    skipped: int
    prelude: SlackBatchPrelude | None


def _graph_lock_batch(using: str) -> _GraphLockBatch | None:
    """The Slack graph lock as statements to send ahead of the write CTE.

    ``slack_services._lock()`` is its own primary round trip; the completion
    CTE follows it as a second (intake 9d9d2331: POST ``/slack?join=1`` paid
    the rules acknowledgement, lock, CTE and the WAL position read, four
    primary round trips over WireGuard).  Sent in one ``execute`` as separate
    statements -- create the lock row if it is missing, lock it, any offered
    ``SlackBatchPrelude`` writes, then the CTE -- the lock is still taken
    before the CTE starts, and under READ COMMITTED each statement of a
    multi-statement query takes its own snapshot, so the CTE's eligibility
    checks see everything a concurrent graph decision committed while this one
    waited for the lock.  (Folding the lock *into* the CTE would not: one
    statement keeps the snapshot it took before the wait.)

    ``None`` when that batch cannot be sent: outside a transaction (the lock
    would end with its statement) or on a server-side binding cursor (psycopg
    sends several statements in one query only with client-side binding).
    The caller then takes the lock on its own, as before.
    """

    import psycopg

    from slack_access.models import MonitorState

    connection = connections[using]
    if not connection.in_atomic_block:
        return None
    connection.ensure_connection()
    factory = getattr(connection.connection, "cursor_factory", None)
    if not (isinstance(factory, type) and issubclass(factory, psycopg.ClientCursor)):
        return None
    quote = connection.ops.quote_name
    table = quote(MonitorState._meta.db_table)
    key = quote(MonitorState._meta.pk.column)
    sql = (
        f"INSERT INTO {table} ({key}) SELECT %s "
        f"WHERE NOT EXISTS (SELECT 1 FROM {table} WHERE {key} = %s) "
        f"ON CONFLICT ({key}) DO NOTHING; "
        f"SELECT {key} FROM {table} WHERE {key} = %s FOR UPDATE; "
    )
    params: list[Any] = [_GRAPH_LOCK_KEY, _GRAPH_LOCK_KEY, _GRAPH_LOCK_KEY]
    prelude = _slack_batch_prelude.get()
    if prelude is not None and (prelude.sent or using != DEFAULT_DB_ALIAS):
        prelude = None
    for statement, statement_params in prelude.statements if prelude is not None else ():
        sql += f"{statement}; "
        params.extend(statement_params)
    skipped = 2 + (len(prelude.statements) if prelude is not None else 0)
    return _GraphLockBatch(sql=sql, params=params, skipped=skipped, prelude=prelude)


def _fetch_under_graph_lock(
    cursor: Any, graph_lock: _GraphLockBatch | None, sql: str, params: list[Any]
) -> Any:
    """Run ``sql`` (after the batched graph lock, when given) and return its one row."""

    if graph_lock is None:
        cursor.execute(sql, params)
        return cursor.fetchone()
    cursor.execute(graph_lock.sql + sql, [*graph_lock.params, *params])
    if graph_lock.prelude is not None:
        graph_lock.prelude.sent = True
    # Results: the row-ensuring INSERT, the locked row, the prelude writes,
    # then the CTE's row.
    cursor.nextset()
    if cursor.fetchone() is None:  # pragma: no cover - the INSERT just ensured it
        raise RuntimeError("the Slack graph lock row is missing")
    for _ in range(graph_lock.skipped - 1):
        cursor.nextset()
    return cursor.fetchone()


def try_pg_complete_slack_cte(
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
    has_enrollments: bool,
    has_public_enrollments: bool = False,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[Any, CompletionResult] | None:
    """Under ``slack_services._lock()``, write Slack request + profile + intent + jobs in 1 CTE."""

    if not is_postgres(using):
        return None

    from community_base.jobs.dispatch import _best_effort_submit
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context
    from django.contrib.auth import get_user_model
    from django.db.models import Exists, Q
    from django.db.models.signals import post_save
    from django.urls import reverse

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
    from courses.models.learner_profile import LearnerProfile
    from courses.services.member_home_cache import forget_member_home, note_user_created_in_request
    from slack_access import request_details, shared_links
    from slack_access import services as slack_services
    from slack_access.application_writes import eligible_applicant
    from slack_access.attribution import attribution_fields
    from slack_access.models import Application, Decision, LinkedInEvidence, SharedLink

    from .handlers.slack import MESSAGES as SLACK_MESSAGES
    from .handlers.slack import _legacy_bio, _sponsor
    from .jobs import FOLLOWUP_HANDLER, FOLLOWUP_MAX_ATTEMPTS
    from .services import _mark_new_user_skip, _seed_new_user_member_state

    if not create_user and getattr(intent, "_ob_has_slack_app", False):
        return None

    profile_dict = {
        name: value
        for name, value in (intent.answers or {}).items()
        if name in request_details.SLACK_PROFILE_FIELDS
    }
    if not str(profile_dict.get("about_me") or "").strip():
        legacy = _legacy_bio(intent)
        if legacy:
            profile_dict = {"about_me": legacy}
        elif create_user or intent.user_id is None:
            return None
        else:
            # Dedicated method pages do not edit the community profile.
            profile_dict = {}

    signed_in = intent.user_id is not None
    vouch_answers = intent.answers if signed_in else None

    invite_token = (intent.context or {}).get("invite")
    if create_user:
        if invite_token:
            return None
        sponsor = None
    else:
        assert user is not None
        sponsor = getattr(intent, "_slack_sponsor", None) or _sponsor(invite_token, user)
    intent._slack_sponsor = sponsor  # type: ignore[attr-defined]

    if not profile_dict and (vouch_answers or {}).get(shared_links.CONSENT_FIELD) is True:
        vouch_answers = shared_links.canonical_values(user)
        vouch_fields = shared_links.creation_consent(user)
    else:
        vouch_fields = (
            shared_links.submitted_profile_fields(vouch_answers)
            if vouch_answers is not None and sponsor is None
            else {}
        )
    links = (
        shared_links.submitted_links(vouch_answers)
        if vouch_answers is not None and vouch_fields
        else []
    )

    url = reverse("slack-access:application")
    result = CompletionResult(url=url, message=SLACK_MESSAGES["pending"], followup=True)
    res_url = result.url[:500]
    res_msg = result.message[:500]

    # The Slack graph lock comes first: batched ahead of the CTE in its one
    # round trip where it can be, otherwise taken on its own right here.
    graph_lock = _graph_lock_batch(using)
    if graph_lock is None:
        slack_services._lock()
    intent._slack_graph_locked = True  # type: ignore[attr-defined]

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    User = get_user_model()
    stamped = ops.adapt_datetimefield_value(now)
    lp_table = quote(LearnerProfile._meta.db_table)
    pi_table = quote(PendingIntent._meta.db_table)

    ctes: list[str] = []
    params: list[Any] = []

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

        application = Application(sponsor=None, **attribution_fields(intent.answers or {}))
        app_sql, app_params = _compile_insert(
            application,
            using=using,
            references={"user_id": "id"},
            source="u_row",
            on_conflict="ON CONFLICT (user_id) DO NOTHING",
            returning="id, user_id",
        )
        ctes.append(f"applied AS ({app_sql})")
        params.extend(app_params)

        decision = Decision(action="apply")
        dec_sql, dec_params = _compile_insert(
            decision,
            using=using,
            references={"application_id": "id", "actor_id": "user_id"},
            source="applied",
        )
        ctes.append(f"recorded AS ({dec_sql})")
        params.extend(dec_params)

        ev_code = slack_services._draw_code()
        ev_obj = LinkedInEvidence(code=ev_code)
        ev_sql, ev_params = _compile_insert(
            ev_obj,
            using=using,
            references={"application_id": "id"},
            source="applied",
            on_conflict="ON CONFLICT (code) DO NOTHING",
            returning="id",
        )
        ctes.append(f"evidence AS ({ev_sql})")
        params.extend(ev_params)

        clean_lp = {
            name: str(profile_dict[name] or "").strip()
            for name in request_details.SLACK_PROFILE_FIELDS
            if name in profile_dict and str(profile_dict[name] or "").strip()
        }
        new_lp = LearnerProfile(**clean_lp)
        lp_sql, lp_params = _compile_insert(
            new_lp, using=using, references={"user_id": "user_id"}, source="applied", returning="id"
        )
        ctes.append(f"lp_row AS ({lp_sql})")
        params.extend(lp_params)

        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = applied.user_id, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM applied WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend([stamped, stamped if proven else None, res_url, res_msg, intent.pk])

        corr_id = current_context().correlation_id or ""
        job_now_dt = timezone.now()
        get_job_handler(FOLLOWUP_HANDLER)
        job_ins_head, fu_sel, fu_params = _job_select_clause(
            job_id=uuid.uuid4(),
            handler_name=FOLLOWUP_HANDLER,
            max_attempts=FOLLOWUP_MAX_ATTEMPTS,
            available_at=job_now_dt,
            corr_id=corr_id,
            key_expr="'onboarding-followup:' || pi_row.id::text",
            payload_expr="jsonb_build_object('intent_id', pi_row.id)",
            payload_text_expr="'{\"intent_id\":' || pi_row.id::text || '}'",
            source_sql="pi_row",
            using=using,
        )
        job_selects = [fu_sel]
        job_params = list(fu_params)

        if (
            queue_newsletter_job
            and new_user.newsletter_subscribed
            and new_user.newsletter_consented_at
        ):
            get_job_handler(CHECKED_CONSENT_HANDLER)
            stamp_str = str(nl_stamp(new_user.newsletter_consented_at))
            _, nl_sel, nl_params = _job_select_clause(
                job_id=uuid.uuid4(),
                handler_name=CHECKED_CONSENT_HANDLER,
                max_attempts=NL_MAX_ATTEMPTS,
                available_at=job_now_dt,
                corr_id=corr_id,
                key_expr=f"'newsletter-consent-checked:' || u_row.id::text || ':{stamp_str}'",
                payload_expr="jsonb_build_object('user_id', u_row.id)",
                payload_text_expr="'{\"user_id\":' || u_row.id::text || '}'",
                source_sql="u_row",
                using=using,
            )
            job_selects.append(nl_sel)
            job_params.extend(nl_params)

        ctes.append(
            f"new_jobs AS ({job_ins_head} {' UNION ALL '.join(job_selects)} "
            f"ON CONFLICT DO NOTHING RETURNING id)"
        )
        params.extend(job_params)

        final_sql = (
            f"WITH {', '.join(ctes)} "
            f"SELECT (SELECT id FROM u_row), (SELECT id FROM applied), "
            f"EXISTS(SELECT 1 FROM evidence), (SELECT id FROM lp_row), "
            f"(SELECT id FROM pi_row), ARRAY(SELECT id FROM new_jobs)"
        )
        with connection.cursor() as cursor:
            u_id, app_id, has_ev, lp_id, pi_id, inserted_job_ids = _fetch_under_graph_lock(
                cursor, graph_lock, final_sql, params
            )

        new_user.pk = u_id
        new_user._state.adding = False
        new_user._state.db = using
        if will_login:
            new_user._dtc_last_login_written = True  # type: ignore[attr-defined]
        _mark_new_user_skip(new_user.pk)
        note_user_created_in_request(new_user.pk)
        new_lp.pk = lp_id
        new_lp.user_id = u_id
        new_lp._state.adding = False
        new_lp._state.db = using
        _seed_new_user_member_state(new_user, profile=new_lp)
        record_user_created(sender=User, instance=new_user, created=True)

        application.pk = app_id
        application.user = new_user
        application._state.adding = False
        application._state.db = using
        if not has_ev:
            slack_services._evidence(application, new=True)

        intent.pk = pi_id
        intent.user = new_user
        intent.completed_at = now
        intent.verified_at = now if proven else None
        intent.result_url = res_url
        intent.result_message = res_msg
        intent.entrance = {}
        intent.answers = {}
        intent._state.adding = False
        intent._state.db = using

        created_uuids = [
            jid if isinstance(jid, uuid.UUID) else uuid.UUID(str(jid))
            for jid in (inserted_job_ids or ())
        ]
        if created_uuids:

            def _submit_all() -> None:
                for jid in created_uuids:
                    _best_effort_submit(jid)

            transaction.on_commit(_submit_all, using=using, robust=True)

        return new_user, result

    # Existing user (at_once or confirm): verify primary standing under _lock()
    assert user is not None
    user_obj: Any = user
    eligible_qs = eligible_applicant(user_obj, sponsor)
    _ = Exists
    _ = Q
    eligible_sql, eligibility_params = eligible_qs.query.get_compiler(using=using).as_sql()
    ctes.append(
        f"eligible AS ("
        f"SELECT EXISTS(SELECT 1 FROM {lp_table} WHERE user_id = account.id) AS prior_profile "
        f"FROM ({eligible_sql}) AS account(id))"
    )
    params.extend(eligibility_params)

    application = Application(
        user_id=user_obj.pk,
        sponsor=sponsor,
        **vouch_fields,
        **attribution_fields(intent.answers or {}),
    )
    app_sql, app_params = _compile_insert(
        application,
        using=using,
        source="eligible",
        on_conflict="ON CONFLICT (user_id) DO NOTHING",
        returning="id, user_id",
    )
    ctes.append(f"applied AS ({app_sql})")
    params.extend(app_params)
    ctes.append(
        "opened AS (SELECT applied.*, eligible.prior_profile FROM applied CROSS JOIN eligible)"
    )

    dec_sql, dec_params = _compile_insert(
        Decision(actor=user_obj, action="apply"),
        using=using,
        references={"application_id": "id"},
        source="opened",
    )
    ctes.append(f"recorded AS ({dec_sql})")
    params.extend(dec_params)

    ev_sql, ev_params = _compile_insert(
        LinkedInEvidence(code=slack_services._draw_code()),
        using=using,
        references={"application_id": "id"},
        source="opened",
        on_conflict="ON CONFLICT (code) DO NOTHING",
        returning="id",
    )
    ctes.append(f"evidence AS ({ev_sql})")
    params.extend(ev_params)

    if links:
        sl_table = quote(SharedLink._meta.db_table)
        rows_sql = ", ".join(["(%s, %s)"] * len(links))
        ctes.append(
            f"shared_links AS ("
            f"INSERT INTO {sl_table} (application_id, kind, url) "
            f"SELECT opened.id, link.kind, link.url "
            f"FROM opened CROSS JOIN (VALUES {rows_sql}) AS link(kind, url))"
        )
        params.extend(val for link in links for val in link)

    # Profile upsert respecting fill_only = not signed_in
    fill_only = not signed_in
    fields_clean = {
        name: str(profile_dict[name] or "").strip()
        for name in request_details.SLACK_PROFILE_FIELDS
        if name in profile_dict
    }
    ins_lp = LearnerProfile(
        user_id=user_obj.pk, **{name: val for name, val in fields_clean.items() if val}
    )
    lp_ins_sql, lp_ins_params = _compile_insert(
        ins_lp,
        using=using,
        source="opened WHERE NOT prior_profile" if profile_dict else "opened WHERE FALSE",
        on_conflict="ON CONFLICT (user_id) DO NOTHING",
        returning="*",
    )
    assignments: list[str] = []
    changes: list[str] = []
    upd_lp_params: list[Any] = []
    chg_lp_params: list[Any] = []
    for name, val in fields_clean.items():
        col = quote(name)
        if fill_only:
            if not val:
                continue
            assignments.append(
                f"{col} = CASE WHEN TRIM(COALESCE(p.{col}, '')) = '' THEN %s ELSE p.{col} END"
            )
            upd_lp_params.append(val)
            changes.append(f"TRIM(COALESCE(p.{col}, '')) = ''")
        else:
            assignments.append(
                f"{col} = CASE WHEN COALESCE(p.{col}, '') = %s THEN p.{col} ELSE %s END"
            )
            upd_lp_params.extend([val, val])
            changes.append(f"COALESCE(p.{col}, '') <> %s")
            chg_lp_params.append(val)

    if assignments:
        ctes.append(
            f"updated_profile AS ("
            f"UPDATE {lp_table} AS p SET {', '.join(assignments)} FROM opened "
            f"WHERE p.user_id = opened.user_id AND ({' OR '.join(changes)}) RETURNING p.*)"
        )
        params.extend([*upd_lp_params, *chg_lp_params])
    else:
        ctes.append(f"updated_profile AS (SELECT * FROM {lp_table} WHERE FALSE)")
    ctes.append(f"inserted_profile AS ({lp_ins_sql})")
    params.extend(lp_ins_params)
    ctes.append(
        "saved_profile AS ("
        "SELECT FALSE AS created, updated_profile.* FROM updated_profile "
        "UNION ALL "
        "SELECT TRUE, inserted_profile.* FROM inserted_profile)"
    )

    if activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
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
            f"FROM opened WHERE {u_table}.id = opened.user_id RETURNING {u_table}.id)"
        )
        params.extend(
            [
                stamped,
                settings.SIGNUP_NEWSLETTER_CONSENT_VERSION,
                stamped,
                newsletter_source,
            ]
        )

    if intent.pk is None:
        intent_copy = PendingIntent(
            public_id=intent.public_id,
            action=intent.action,
            context=intent.context,
            email=intent.email,
            email_normalized=intent.email_normalized,
            user=user_obj,
            token_hash=intent.token_hash,
            expires_at=intent.expires_at,
            newsletter_consent=intent.newsletter_consent,
            consented_at=intent.consented_at,
            completed_at=now,
            verified_at=now if proven else None,
            result_url=res_url,
            result_message=res_msg,
            entrance={},
            answers={},
        )
        pi_sql, pi_params = _compile_insert(
            intent_copy, using=using, source="opened", returning="id"
        )
        ctes.append(f"pi_row AS ({pi_sql})")
        params.extend(pi_params)
    else:
        ctes.append(
            f"pi_row AS ("
            f"UPDATE {pi_table} SET "
            f"user_id = opened.user_id, completed_at = %s, verified_at = %s, "
            f"result_url = %s, result_message = %s, "
            f"entrance = '{{}}'::jsonb, answers = '{{}}'::jsonb "
            f"FROM opened WHERE {pi_table}.id = %s RETURNING {pi_table}.id)"
        )
        params.extend([stamped, stamped if proven else None, res_url, res_msg, intent.pk])

    corr_id = current_context().correlation_id or ""
    job_now_dt = timezone.now()
    get_job_handler(FOLLOWUP_HANDLER)
    job_ins_head, fu_sel, fu_params = _job_select_clause(
        job_id=uuid.uuid4(),
        handler_name=FOLLOWUP_HANDLER,
        max_attempts=FOLLOWUP_MAX_ATTEMPTS,
        available_at=job_now_dt,
        corr_id=corr_id,
        key_expr="'onboarding-followup:' || pi_row.id::text",
        payload_expr="jsonb_build_object('intent_id', pi_row.id)",
        payload_text_expr="'{\"intent_id\":' || pi_row.id::text || ''",
        source_sql="pi_row",
        using=using,
    )
    job_selects = [fu_sel]
    job_params = list(fu_params)

    nl_consented_at = (
        now
        if (activate_newsletter_in_cte and not user_obj.newsletter_subscribed)
        else user_obj.newsletter_consented_at
    )
    nl_active = bool(activate_newsletter_in_cte or user_obj.newsletter_subscribed)
    if queue_newsletter_job and nl_active and nl_consented_at:
        get_job_handler(CHECKED_CONSENT_HANDLER)
        stamp_str = str(nl_stamp(nl_consented_at))
        uid_int = int(user_obj.pk)
        _, nl_sel, nl_params = _job_select_clause(
            job_id=uuid.uuid4(),
            handler_name=CHECKED_CONSENT_HANDLER,
            max_attempts=NL_MAX_ATTEMPTS,
            available_at=job_now_dt,
            corr_id=corr_id,
            key_expr=f"'newsletter-consent-checked:{uid_int}:{stamp_str}'",
            payload_expr=f"jsonb_build_object('user_id', {uid_int}::bigint)",
            payload_text_expr=f"'{{\"user_id\":{uid_int}}}'",
            source_sql="opened",
            using=using,
        )
        job_selects.append(nl_sel)
        job_params.extend(nl_params)

    ctes.append(
        f"new_jobs AS ({job_ins_head} {' UNION ALL '.join(job_selects)} "
        f"ON CONFLICT DO NOTHING RETURNING id)"
    )
    params.extend(job_params)

    lp_concrete = LearnerProfile._meta.concrete_fields
    lp_cols_sql = ", ".join(f"saved_profile.{quote(f.column)}" for f in lp_concrete)
    final_sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT opened.id, EXISTS(SELECT 1 FROM evidence), opened.prior_profile, "
        f"(SELECT id FROM pi_row), ARRAY(SELECT id FROM new_jobs), "
        f"saved_profile.created, {lp_cols_sql} "
        f"FROM opened LEFT JOIN saved_profile ON TRUE"
    )
    with connection.cursor() as cursor:
        row = _fetch_under_graph_lock(cursor, graph_lock, final_sql, params)
    if row is None:
        return None

    app_id, has_ev, prior_profile, pi_id, inserted_job_ids, lp_created, *lp_values = row
    if activate_newsletter_in_cte and not user_obj.newsletter_subscribed:
        newsletter_consent._activate(user_obj, now, newsletter_source)
        user_obj.newsletter_preference_changed_at = now
        user_obj._loaded_newsletter_subscribed = True

    application.pk = app_id
    application.user = user_obj
    application._state.adding = False
    application._state.db = using
    post_save.send(
        sender=Application,
        instance=application,
        created=True,
        raw=False,
        using=using,
        update_fields=None,
    )
    if not has_ev:
        slack_services._evidence(application, new=True)

    lp_names = [f.attname for f in lp_concrete]
    if lp_created is None:
        if not prior_profile and profile_dict:
            relation = LearnerProfile.user.field.remote_field
            if relation.is_cached(user_obj):
                relation.delete_cached_value(user_obj)
            request_details.save_profile(user_obj, fields_clean, fill_only=fill_only)
    else:
        hydrated_lp = _hydrate_model(LearnerProfile, lp_names, tuple(lp_values), using=using)
        LearnerProfile.user.field.remote_field.set_cached_value(user_obj, hydrated_lp)
        forget_member_home(user_obj.pk)
        _emit_learner_profile_signals(
            user_obj=user_obj,
            effective_profile=hydrated_lp,
            create_user=False,
            no_profile=bool(lp_created),
            profile_written=True,
            changed_fields=list(fields_clean),
            has_enrollments=has_enrollments,
            has_public_enrollments=has_public_enrollments,
            using=using,
        )

    intent.pk = pi_id
    intent.user = user_obj
    intent.completed_at = now
    intent.verified_at = now if proven else None
    intent.result_url = res_url
    intent.result_message = res_msg
    intent.entrance = {}
    intent.answers = {}
    intent._state.adding = False
    intent._state.db = using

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


# ---- Generic Phase 2: PendingIntent save + batched JobIntents -------------


def pg_finish_intent_and_jobs(
    intent: PendingIntent,
    *,
    followup: bool,
    session_fold: PgSessionFold | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[bool, bool]:
    """Save ``intent``, flush batched ``JobIntent``s (+ followup) and optional session in 1 CTE.

    Returns ``(executed, session_folded)``.
    """

    if not is_postgres(using):
        return False, False

    from community_base.jobs.dispatch import DispatchConflict, _best_effort_submit
    from community_base.jobs.models import JobIntent
    from community_base.jobs.registry import get_handler as get_job_handler
    from community_base.kernel.context import current_context

    from courses.services.registration_flow import _job_intent_batch

    from .jobs import FOLLOWUP_HANDLER, FOLLOWUP_MAX_ATTEMPTS

    batch = _job_intent_batch.get()
    pending_items = list(batch) if batch else []
    if not pending_items and not followup and session_fold is None:
        return False, False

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

    sess_sel = _append_session_fold_cte(ctes, params, session_fold, using=using)
    batch_sel = "ARRAY(SELECT key_hash FROM batch_jobs)" if pending_items else "ARRAY[]::text[]"
    fu_sel = "(SELECT id FROM fu_job)" if followup else "NULL::uuid"
    sql = (
        f"WITH {', '.join(ctes)} SELECT (SELECT id FROM pi_row), {batch_sel}, {fu_sel}, {sess_sel}"
    )

    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        pi_id, returned_keys_list, created_fu_id, session_folded = cursor.fetchone()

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

    return True, bool(session_folded)


# ---- Start flow: Single-CTE locked lookup + PendingIntent + mail + session -


def pg_start_intent_and_mail_cte(
    *,
    action: str,
    raw_email: str,
    email_normalized: str,
    user: Any | None,
    cleaned_context: dict[str, Any],
    fields: dict[str, Any],
    now: datetime,
    new_public_id: uuid.UUID,
    token_hash: str,
    action_title: str,
    confirm_url: str,
    purpose: str,
    policy: MailPolicy,
    max_sends: int,
    daily_limit: int,
    intent_ttl: timedelta,
    check_verified_address: bool = False,
    session_fold: PgSessionFold | None = None,
    using: str = DEFAULT_DB_ALIAS,
) -> tuple[PendingIntent, bool, bool] | None:
    """Lock open/recent intents, enforce budgets, save intent, queue mail, and fold session."""

    if not is_postgres(using):
        return None

    import json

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
    from .services import IntentError

    _validate_identifier("purpose", purpose, 128)
    if (
        not isinstance(email_normalized, str)
        or not email_normalized
        or len(email_normalized) > 254
        or "@" not in email_normalized
    ):
        return None

    connection = connections[using]
    ops = connection.ops
    quote = ops.quote_name
    pi_table = quote(PendingIntent._meta.db_table)
    address_table = quote(EmailAddress._meta.db_table)

    user_id = user.pk if user is not None else None
    since = ops.adapt_datetimefield_value(now - timedelta(days=1))
    stamped_now = ops.adapt_datetimefield_value(now)
    expires_at = now + intent_ttl
    stamped_exp = ops.adapt_datetimefield_value(expires_at)
    consented_at = fields.get("consented_at")
    stamped_consent = ops.adapt_datetimefield_value(consented_at) if consented_at else None
    nl_consent = bool(fields.get("newsletter_consent"))
    answers_json = json.dumps(fields.get("answers") or {})
    entrance_json = json.dumps(fields.get("entrance") or {})
    context_json = json.dumps(cleaned_context)
    token_hash_prefix = token_hash[:24]

    new_intent = PendingIntent(
        public_id=new_public_id,
        action=action,
        context=cleaned_context,
        email=(user.email if user is not None else raw_email).strip(),
        email_normalized=email_normalized,
        user=user,
        entrance=fields.get("entrance") or {},
        answers=fields.get("answers") or {},
        newsletter_consent=nl_consent,
        consented_at=consented_at,
        token_hash=token_hash,
        expires_at=expires_at,
        send_count=0,
        last_sent_at=None,
    )
    ins_pi_sql, ins_pi_params = _compile_insert(
        new_intent,
        using=using,
        references={
            "send_count": "CASE WHEN b.can_mail THEN 1 ELSE 0 END",
            "last_sent_at": "CASE WHEN b.can_mail THEN %s::timestamptz ELSE NULL END",
        },
        source="budget b WHERE NOT EXISTS (SELECT 1 FROM reusable)",
        returning="id, public_id, send_count, last_sent_at, expires_at, token_hash, created_at",
    )

    mail_ctx = {"action_title": action_title, "confirm_url": confirm_url}
    extra = {"reply_to": settings.SITE_CONTACT_EMAIL} if settings.SITE_CONTACT_EMAIL else None
    delivery_id = uuid.uuid4()
    related_type, related_id = _related_reference(None)
    delivery = EmailDelivery(
        id=delivery_id,
        idempotency_key="__placeholder__",
        state=EmailDelivery.State.PENDING if policy.allowed else EmailDelivery.State.SUPPRESSED,
        reason_code=policy.reason,
        context_data=mail_ctx,
        job=None,
        template_version=policy.template_version,
        purpose=purpose,
        category="account",
        template_key=purpose,
        recipient_email=email_normalized,
        recipient_user_id=user_id,
        context_hash=_context_hash(checked_context(purpose, mail_ctx)),
        transport_options=_transport_options(extra),
        sender_id="",
        related_object_type=related_type,
        related_object_id=related_id,
    )
    idemp_expr = f"'{purpose}:' || ti.id::text || ':{token_hash_prefix}'"
    del_sql, del_params = _compile_insert(
        delivery,
        using=using,
        include_pk=True,
        references={"idempotency_key": idemp_expr},
        source="target_intent ti CROSS JOIN budget b WHERE b.can_mail",
        on_conflict="ON CONFLICT DO NOTHING",
        returning="id, idempotency_key",
    )

    ctes: list[str] = [
        f"""ownership AS (
            SELECT %s AND EXISTS (
                SELECT 1 FROM {address_table}
                WHERE UPPER(email) = UPPER(%s) AND verified
            ) AS already_verified
        )""",
        f"""locked_rows AS (
            SELECT id, public_id, action, user_id, completed_at, expires_at,
                   context, send_count, last_sent_at, token_hash, created_at, email
            FROM {pi_table}
            WHERE email_normalized = %s
              AND NOT (SELECT already_verified FROM ownership)
              AND (
                  last_sent_at >= %s
                  OR (
                      action = %s
                      AND user_id IS NOT DISTINCT FROM %s::bigint
                      AND completed_at IS NULL
                      AND expires_at > %s
                  )
              )
            ORDER BY id
            FOR UPDATE
        )""",
        """reusable AS (
            SELECT id, public_id, send_count, last_sent_at, expires_at,
                   token_hash, created_at, email
            FROM locked_rows
            WHERE action = %s
              AND user_id IS NOT DISTINCT FROM %s::bigint
              AND completed_at IS NULL
              AND expires_at > %s
              AND context = %s::jsonb
            ORDER BY id
            LIMIT 1
        )""",
        """budget AS (
            SELECT (
                (
                    SELECT COUNT(*) FROM locked_rows lr
                    WHERE lr.last_sent_at IS NOT NULL
                      AND lr.last_sent_at >= %s
                      AND lr.id IS DISTINCT FROM (SELECT id FROM reusable)
                ) < %s
                AND COALESCE((SELECT send_count FROM reusable), 0) < %s
            ) AS can_mail
            FROM ownership WHERE NOT already_verified
        )""",
        f"""updated_intent AS (
            UPDATE {pi_table} SET
                answers = %s::jsonb,
                entrance = %s::jsonb,
                newsletter_consent = %s,
                consented_at = %s,
                token_hash = CASE WHEN b.can_mail THEN %s ELSE {pi_table}.token_hash END,
                expires_at = CASE WHEN b.can_mail THEN %s ELSE {pi_table}.expires_at END,
                send_count = CASE
                    WHEN b.can_mail THEN COALESCE({pi_table}.send_count, 0) + 1
                    ELSE {pi_table}.send_count
                END,
                last_sent_at = CASE WHEN b.can_mail THEN %s ELSE {pi_table}.last_sent_at END
            FROM reusable r, budget b
            WHERE {pi_table}.id = r.id
            RETURNING {pi_table}.id, {pi_table}.public_id, {pi_table}.send_count,
                      {pi_table}.last_sent_at, {pi_table}.expires_at,
                      {pi_table}.token_hash, {pi_table}.created_at
        )""",
        f"saved_intent AS ({ins_pi_sql})",
        """target_intent AS (
            SELECT id, public_id, send_count, last_sent_at, expires_at, token_hash, created_at
            FROM saved_intent
            UNION ALL
            SELECT id, public_id, send_count, last_sent_at, expires_at, token_hash, created_at
            FROM updated_intent
        )""",
        f"delivery AS ({del_sql})",
    ]
    params: list[Any] = [
        check_verified_address,
        email_normalized,
        email_normalized,
        since,
        action,
        user_id,
        stamped_now,
        action,
        user_id,
        stamped_now,
        context_json,
        since,
        daily_limit,
        max_sends,
        answers_json,
        entrance_json,
        nl_consent,
        stamped_consent,
        token_hash,
        stamped_exp,
        stamped_now,
        *ins_pi_params,
        stamped_now,
        *del_params,
    ]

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

    sess_cond = "NOT (SELECT already_verified FROM ownership)"
    if session_fold is not None and session_fold.expected_public_id is not None:
        sess_cond += (
            " AND (SELECT public_id FROM target_intent) "
            f"= '{session_fold.expected_public_id}'::uuid"
        )
    sess_sel = _append_session_fold_cte(
        ctes, params, session_fold, using=using, condition_sql=sess_cond
    )

    job_result = "(SELECT id FROM job)" if policy.allowed else "NULL::uuid"
    sql = (
        f"WITH {', '.join(ctes)} "
        f"SELECT ti.id, ti.public_id, ti.send_count, ti.last_sent_at, ti.expires_at, "
        f"ti.token_hash, ti.created_at, (SELECT email FROM reusable), "
        f"(SELECT id FROM delivery), {job_result}, {sess_sel}, o.already_verified "
        f"FROM ownership o LEFT JOIN target_intent ti ON TRUE"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        (
            pi_id,
            actual_pub_id,
            actual_sends,
            actual_last_sent,
            actual_expires,
            actual_token_hash,
            actual_created_at,
            reused_email,
            created_del_id,
            created_job_id,
            session_folded,
            already_verified,
        ) = cursor.fetchone()
    if already_verified:
        raise IntentError("sign_in")

    new_intent.pk = pi_id
    new_intent.public_id = (
        actual_pub_id if isinstance(actual_pub_id, uuid.UUID) else uuid.UUID(str(actual_pub_id))
    )
    if reused_email is not None:
        new_intent.email = reused_email
    new_intent.send_count = actual_sends
    new_intent.last_sent_at = actual_last_sent
    new_intent.expires_at = actual_expires
    new_intent.token_hash = actual_token_hash
    new_intent.created_at = actual_created_at
    new_intent._state.adding = False
    new_intent._state.db = using

    if created_del_id is not None and created_job_id is not None:
        transaction.on_commit(lambda: _best_effort_submit(created_job_id), using=using, robust=True)
    return new_intent, bool(policy.allowed and created_del_id is not None), bool(session_folded)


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
    context_hash = _context_hash(checked_context(purpose, context))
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
