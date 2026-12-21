"""The Academy forms: store a request, confirm the address, then send.

Three forms on the Academy pages post here from ``academy/static/academy/
academy.js`` (``academy.api``) with the request bodies the retired signup
backend (an AWS Lambda) took, so the field keys, values and validation are
the same:

waitlist   ``{email, track, name, payment_plan, ...}`` from the home and
           program pages; a later ``{email, track, answers}`` post adds the
           optional quick-question answers to that row.
syllabus   ``{source: "syllabus-<program>", email, lang, name, answers}``: the
           full syllabus PDF, mailed once the address is confirmed.  When the
           synced form carries its questionnaire, the name and one offered
           answer per question are required and stored with the request.
recording  ``{source: "layoff_proof", form: "qr", session, email, name,
           status, academy_optin}``: the QR form on the session materials
           page, asking for that session's recording.

Every request is a double opt-in.  The confirmation email is the only mail an
unconfirmed address ever gets; the syllabus goes out when its link is
clicked, and the recording mail (``send_academy_recording``) reaches only
confirmed rows.  The confirmation link opens ``/academy/confirm/?token=``,
whose script posts the token back here.

Validation reads the synced Academy copy (``content.catalogue``): the programs
are the published program pages, the sessions the sessions page's list, and
the payment and status choices the forms' own options, so a value the page
never offered is refused or dropped.  Logs carry a short digest of the
address, never the address.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections, transaction
from django.utils import timezone

from content import catalogue
from core.mail_required import checked_context

from . import presentation
from .models import AcademySignup

logger = logging.getLogger(__name__)

LAYOFF_PROOF_SOURCE = "layoff_proof"
SYLLABUS_SOURCE_PREFIX = "syllabus-"
SYLLABUS_LANGS = ("en", "de")
CONFIRMATION_TTL = timedelta(days=7)
#: A repeat submission inside this window stores the request but sends no
#: second confirmation email.
CONFIRMATION_COOLDOWN = timedelta(seconds=60)
SYLLABUS_LINK_TTL = timedelta(days=7)
SYLLABUS_LINK_SALT = "academy.syllabus-link"
MAX_BODY_BYTES = 8192
MAX_STR = 200
MAX_ANSWERS = 6
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
AI_REFERRERS = (
    "chatgpt.com",
    "perplexity.ai",
    "gemini.google.com",
    "claude.ai",
    "copilot.microsoft.com",
)

CONFIRM_PURPOSE = "academy-signup-confirm"
SYLLABUS_PURPOSE = "academy-syllabus"
RECORDING_PURPOSE = "academy-recording"
#: Waitlist and syllabus mail is course mail (``courses@``); the free sessions
#: are Alexey's, so their mail comes from and replies go to him -- the same
#: split the sessions' event mail has (``event_registrants.sender``).
COURSES_SENDER = "courses"
SESSIONS_SENDER = "alexey"
SESSIONS_REPLY_TO = "alexey@datatalks.club"


class SignupRefused(ValueError):
    """A request the form never sends; ``str()`` is the error code the page sees."""


@dataclass(frozen=True)
class Outcome:
    """What ``confirm`` found: ``state`` is the confirmation page's copy key."""

    ok: bool
    state: str
    kind: str = ""
    program: str = ""


# --- the synced choices -----------------------------------------------------


def _programs() -> dict[str, str]:
    return {
        str(item["slug"]): str(item["name"])
        for item in presentation.programs(catalogue.academy_pages())
    }


def _sessions_data() -> dict[str, Any]:
    page = presentation.sessions_page_of(catalogue.academy_pages())
    return page["data"] if page is not None else {}


def _sessions() -> dict[str, dict[str, Any]]:
    return {str(item["id"]): item for item in _sessions_data().get("sessions", [])}


def _payment_plans() -> set[str]:
    shared = catalogue.academy_shared().get("data") or {}
    return {str(option) for option in (shared.get("signup") or {}).get("payment_options", [])}


def _syllabus_questions() -> dict[str, set[str]]:
    """The syllabus form's questionnaire: each question's key and offered values.

    The keys and values are the same in every language, so the English form is
    the reference.  Empty while the synced copy carries no questionnaire.
    """

    shared = catalogue.academy_shared().get("data") or {}
    form = ((shared.get("downloads") or {}).get("syllabus_form") or {}).get("en") or {}
    return {
        str(question["key"]): {str(option["value"]) for option in question["options"]}
        for question in form.get("questions") or []
    }


def _statuses() -> set[str]:
    form = _sessions_data().get("form") or {}
    return {str(option.get("value")) for option in form.get("statuses", []) if option}


# --- small helpers ------------------------------------------------------------


def clean(value: object, limit: int = MAX_STR) -> str:
    """An optional string field, trimmed and cut; anything else becomes ``""``."""

    return value.strip()[:limit] if isinstance(value, str) else ""


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def email_ref(normalized_email: str) -> str:
    """The short address digest logs carry instead of the address."""

    return digest(normalized_email)[:12]


def is_test_address(normalized_email: str) -> bool:
    local, _, domain = normalized_email.rpartition("@")
    return (
        domain == "example.com"
        or "+academytest" in local
        or (domain == "dtcdev.click" and local.startswith("dev+"))
    )


def attribution_source(data: dict[str, Any]) -> str:
    """A bounded source label derived here; a caller never supplies it."""

    host = (urlsplit(clean(data.get("referrer"))).hostname or "").lower()
    if any(host == domain or host.endswith("." + domain) for domain in AI_REFERRERS):
        return "ai"
    return clean(data.get("utm_source"), 80) or host[:80] or "direct"


def _site_url() -> str:
    return str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")


def academy_url(path: str = "") -> str:
    return f"{_site_url()}{presentation.ACADEMY_ROOT}{path}"


# --- the submission ------------------------------------------------------------


@dataclass(frozen=True)
class Request:
    kind: str
    program: str = ""
    session: str = ""
    title: str = ""


@dataclass(frozen=True)
class _PreparedSubmission:
    original_email: str
    normalized_email: str
    request: Request
    name: str
    payment_plan: str
    status: str
    academy_optin: bool
    pdf_lang: str
    answers: dict[str, str]
    browser_lang: str
    consent_version: str
    utm_snapshot: dict[str, str]
    referrer: str
    page: str
    source_tag: str
    is_test: bool
    candidate_token: str
    candidate_digest: str


def _request_of(data: dict[str, Any]) -> Request:
    source = clean(data.get("source"))
    if source == LAYOFF_PROOF_SOURCE:
        # Registering for a session is the event page's form now; only the QR
        # recording form still posts this source.
        session = clean(data.get("session"))
        sessions = _sessions()
        if clean(data.get("form")) != "qr" or session not in sessions:
            raise SignupRefused("invalid_session")
        session_title = (sessions[session] or {}).get("title") or "the session"
        return Request(
            AcademySignup.Kind.RECORDING,
            session=session,
            title=f"the recording of {session_title}",
        )
    if source.startswith(SYLLABUS_SOURCE_PREFIX):
        program = source[len(SYLLABUS_SOURCE_PREFIX) :]
        programs = _programs()
        if program not in programs:
            raise SignupRefused("invalid_track")
        if clean(data.get("lang")).lower() not in SYLLABUS_LANGS:
            raise SignupRefused("invalid_lang")
        return Request(
            AcademySignup.Kind.SYLLABUS,
            program=program,
            title=f"the {programs[program]} syllabus",
        )
    track = clean(data.get("track"))
    programs = _programs()
    if track not in programs:
        raise SignupRefused("invalid_track")
    return Request(
        AcademySignup.Kind.WAITLIST,
        program=track,
        title=f"the {programs[track]} waitlist",
    )


def _normalized_email(data: dict[str, Any]) -> tuple[str, str]:
    original = clean(data.get("email"), 254)
    normalized = original.lower()
    if not EMAIL_RE.match(normalized):
        raise SignupRefused("invalid_email")
    try:
        validate_email(normalized)
    except ValidationError as error:
        raise SignupRefused("invalid_email") from error
    return original, normalized


def _answers(data: dict[str, Any]) -> dict[str, str]:
    raw = data.get("answers")
    if not isinstance(raw, dict):
        return {}
    answers = {}
    for key, value in list(raw.items())[:MAX_ANSWERS]:
        key = clean(key, 50)
        if key and isinstance(value, str):
            answers[key] = clean(value)
    return answers


def _questionnaire(data: dict[str, Any]) -> dict[str, str]:
    """The syllabus questionnaire's answers, every one required and offered."""

    questions = _syllabus_questions()
    if not questions:
        return {}
    if not clean(data.get("name"), 60):
        raise SignupRefused("missing_name")
    raw = data.get("answers")
    if not isinstance(raw, dict):
        raise SignupRefused("invalid_answers")
    answers = {}
    for key, offered in questions.items():
        value = raw.get(key)
        if not isinstance(value, str) or value not in offered:
            raise SignupRefused("invalid_answers")
        answers[key] = value
    return answers


def _attribution(existing: dict[str, Any] | None, prepared: _PreparedSubmission) -> dict[str, Any]:
    held = dict(existing or {})
    held.setdefault("first_utm", prepared.utm_snapshot)
    held["last_utm"] = prepared.utm_snapshot
    if prepared.referrer and not held.get("referrer"):
        held["referrer"] = prepared.referrer
    if prepared.page and not held.get("page"):
        held["page"] = prepared.page
    held.setdefault("source_tag", prepared.source_tag)
    return held


def _prepare_submission(
    original: str,
    normalized: str,
    data: dict[str, Any],
    request: Request,
    answers: dict[str, str] | None = None,
) -> _PreparedSubmission:
    """Validate and normalize all submission fields before touching the database."""

    payment_plan = ""
    pdf_lang = ""
    status = ""
    academy_optin = False
    if request.kind == AcademySignup.Kind.WAITLIST:
        plan = clean(data.get("payment_plan"))
        if plan:
            if plan not in _payment_plans():
                raise SignupRefused("invalid_payment_plan")
            payment_plan = plan
    elif request.kind == AcademySignup.Kind.SYLLABUS:
        pdf_lang = clean(data.get("lang")).lower()
    else:
        raw_status = clean(data.get("status"))
        if raw_status in _statuses():
            status = raw_status
        academy_optin = clean(data.get("academy_optin")) == "yes"

    # The syllabus form's ``lang`` is the PDF's language, set above.
    browser_lang = (
        "" if request.kind == AcademySignup.Kind.SYLLABUS else clean(data.get("lang"), 40)
    )
    utm_snapshot = {key: clean(data.get(key)) for key in UTM_KEYS if clean(data.get(key))}
    candidate_token = secrets.token_urlsafe(32)
    return _PreparedSubmission(
        original_email=original,
        normalized_email=normalized,
        request=request,
        name=clean(data.get("name"), 60),
        payment_plan=payment_plan,
        status=status,
        academy_optin=academy_optin,
        pdf_lang=pdf_lang,
        answers=dict(answers or {}),
        browser_lang=browser_lang,
        consent_version=clean(data.get("consent_version"), 40),
        utm_snapshot=utm_snapshot,
        referrer=clean(data.get("referrer")),
        page=clean(data.get("page")),
        source_tag=attribution_source(data),
        is_test=is_test_address(normalized),
        candidate_token=candidate_token,
        candidate_digest=digest(candidate_token),
    )


def submit(data: dict[str, Any], *, now=None) -> None:
    """Store one form submission and queue its confirmation email.

    Raises :class:`SignupRefused` with the error code for a request the page
    never sends.  The honeypot field and the answers-only post never create a
    row.  Everything else is an upsert of the request's row.
    """

    now = now or timezone.now()
    if clean(data.get("website")):
        return  # the honeypot: pretend success, store nothing
    original, normalized = _normalized_email(data)
    request = _request_of(data)
    if request.kind == AcademySignup.Kind.SYLLABUS:
        # The questionnaire travels with the request and is stored with it.
        answers = _questionnaire(data)
    else:
        answers = _answers(data)
        if answers:
            _store_answers(normalized, request, answers, now=now)
            return
    prepared = _prepare_submission(original, normalized, data, request, answers)
    may_send_mail = not normalized.endswith("@example.com")
    conn = connections[DEFAULT_DB_ALIAS]
    if conn.vendor == "postgresql":
        if may_send_mail:
            with transaction.atomic():
                row, created, send_confirmation = _upsert_postgres(prepared, now)
                if send_confirmation:
                    send_confirmation_mail(
                        row, prepared.candidate_token, request_title=request.title
                    )
        else:
            row, created, send_confirmation = _upsert_postgres(prepared, now)
    else:
        with transaction.atomic():
            row, created, send_confirmation = _upsert_fallback(prepared, now)
            if send_confirmation and may_send_mail:
                send_confirmation_mail(row, prepared.candidate_token, request_title=request.title)
    logger.info(
        "academy_signup kind=%s created=%s confirmation_sent=%s email_ref=%s",
        row.kind,
        created,
        send_confirmation,
        email_ref(normalized),
    )


def _upsert_postgres(prepared: _PreparedSubmission, now) -> tuple[AcademySignup, bool, bool]:
    """Single-statement PostgreSQL upsert with conditional cooldown token issue."""

    insert_attribution: dict[str, Any] = {
        "first_utm": prepared.utm_snapshot,
        "last_utm": prepared.utm_snapshot,
        "source_tag": prepared.source_tag,
    }
    if prepared.referrer:
        insert_attribution["referrer"] = prepared.referrer
    if prepared.page:
        insert_attribution["page"] = prepared.page

    cooldown_cutoff = now - CONFIRMATION_COOLDOWN
    req = prepared.request
    table = AcademySignup._meta.db_table
    sql = f"""
        INSERT INTO {table} (
            kind, program, session, original_email, normalized_email,
            name, payment_plan, status, academy_optin, pdf_lang,
            answers, attribution, browser_lang, consent_version,
            submissions, is_test, confirmation_token_digest,
            confirmation_sent_at, confirmed_at, origin,
            created_at, updated_at
        )
        VALUES (
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s::jsonb, %s::jsonb, %s, %s,
            1, %s, %s,
            %s, NULL, 'website',
            %s, %s
        )
        ON CONFLICT (normalized_email, kind, program, session)
        DO UPDATE SET
            original_email = COALESCE(
                NULLIF(EXCLUDED.original_email, ''), {table}.original_email
            ),
            name = COALESCE(NULLIF(EXCLUDED.name, ''), {table}.name),
            payment_plan = COALESCE(
                NULLIF(EXCLUDED.payment_plan, ''), {table}.payment_plan
            ),
            status = COALESCE(NULLIF(EXCLUDED.status, ''), {table}.status),
            academy_optin = {table}.academy_optin OR EXCLUDED.academy_optin,
            pdf_lang = COALESCE(NULLIF(EXCLUDED.pdf_lang, ''), {table}.pdf_lang),
            answers = COALESCE({table}.answers, '{{}}'::jsonb) || EXCLUDED.answers,
            browser_lang = COALESCE(
                NULLIF(EXCLUDED.browser_lang, ''), {table}.browser_lang
            ),
            consent_version = COALESCE(
                NULLIF(EXCLUDED.consent_version, ''), {table}.consent_version
            ),
            attribution = (
                (EXCLUDED.attribution || COALESCE({table}.attribution, '{{}}'::jsonb))
                || jsonb_build_object('last_utm', EXCLUDED.attribution -> 'last_utm')
                || CASE
                    WHEN (EXCLUDED.attribution ->> 'referrer') IS NOT NULL
                         AND COALESCE({table}.attribution ->> 'referrer', '') = ''
                    THEN jsonb_build_object('referrer', EXCLUDED.attribution -> 'referrer')
                    ELSE '{{}}'::jsonb
                END
                || CASE
                    WHEN (EXCLUDED.attribution ->> 'page') IS NOT NULL
                         AND COALESCE({table}.attribution ->> 'page', '') = ''
                    THEN jsonb_build_object('page', EXCLUDED.attribution -> 'page')
                    ELSE '{{}}'::jsonb
                END
            ),
            submissions = COALESCE({table}.submissions, 0) + 1,
            confirmation_token_digest = CASE
                WHEN ({table}.confirmed_at IS NULL OR {table}.kind = %s)
                     AND ({table}.confirmation_sent_at IS NULL
                          OR {table}.confirmation_sent_at <= %s)
                THEN EXCLUDED.confirmation_token_digest
                ELSE {table}.confirmation_token_digest
            END,
            confirmation_sent_at = CASE
                WHEN ({table}.confirmed_at IS NULL OR {table}.kind = %s)
                     AND ({table}.confirmation_sent_at IS NULL
                          OR {table}.confirmation_sent_at <= %s)
                THEN EXCLUDED.confirmation_sent_at
                ELSE {table}.confirmation_sent_at
            END,
            updated_at = EXCLUDED.updated_at
        RETURNING
            id,
            name,
            (xmax = 0) AS created,
            (confirmation_token_digest = %s) AS send_confirmation
    """
    params = [
        req.kind,
        req.program,
        req.session,
        prepared.original_email,
        prepared.normalized_email,
        prepared.name,
        prepared.payment_plan,
        prepared.status,
        prepared.academy_optin,
        prepared.pdf_lang,
        json.dumps(prepared.answers),
        json.dumps(insert_attribution),
        prepared.browser_lang,
        prepared.consent_version,
        prepared.is_test,
        prepared.candidate_digest,
        now,
        now,
        now,
        AcademySignup.Kind.SYLLABUS,
        cooldown_cutoff,
        AcademySignup.Kind.SYLLABUS,
        cooldown_cutoff,
        prepared.candidate_digest,
    ]
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute(sql, params)
        returned = cursor.fetchone()
    assert returned is not None
    row_id, row_name, created, send_confirmation = returned
    row = AcademySignup(
        id=row_id,
        kind=req.kind,
        program=req.program,
        session=req.session,
        original_email=prepared.original_email,
        normalized_email=prepared.normalized_email,
        name=row_name,
    )
    row._state.adding = False
    row._state.db = DEFAULT_DB_ALIAS
    return row, bool(created), bool(send_confirmation)


def _upsert_fallback(prepared: _PreparedSubmission, now) -> tuple[AcademySignup, bool, bool]:
    """Non-PostgreSQL (SQLite test) upsert without redundant insert+update."""

    req = prepared.request
    key = {
        "normalized_email": prepared.normalized_email,
        "kind": req.kind,
        "program": req.program,
        "session": req.session,
    }
    row = AcademySignup.objects.filter(**key).first()
    if row is None:
        try:
            with transaction.atomic():
                row = AcademySignup.objects.create(
                    **key,
                    original_email=prepared.original_email,
                    name=prepared.name,
                    payment_plan=prepared.payment_plan,
                    status=prepared.status,
                    academy_optin=prepared.academy_optin,
                    pdf_lang=prepared.pdf_lang,
                    answers=prepared.answers,
                    attribution=_attribution(None, prepared),
                    browser_lang=prepared.browser_lang,
                    consent_version=prepared.consent_version,
                    submissions=1,
                    is_test=prepared.is_test,
                    confirmation_token_digest=prepared.candidate_digest,
                    confirmation_sent_at=now,
                    created_at=now,
                )
            return row, True, True
        except IntegrityError:
            row = AcademySignup.objects.get(**key)

    update_fields = ["submissions", "attribution", "updated_at"]
    row.submissions = (row.submissions or 0) + 1
    if prepared.original_email:
        row.original_email = prepared.original_email
        update_fields.append("original_email")
    if prepared.name:
        row.name = prepared.name
        update_fields.append("name")
    if prepared.payment_plan:
        row.payment_plan = prepared.payment_plan
        update_fields.append("payment_plan")
    if prepared.pdf_lang:
        row.pdf_lang = prepared.pdf_lang
        update_fields.append("pdf_lang")
    if prepared.answers:
        row.answers = {**(row.answers or {}), **prepared.answers}
        update_fields.append("answers")
    if prepared.status:
        row.status = prepared.status
        update_fields.append("status")
    if prepared.academy_optin:
        row.academy_optin = True
        update_fields.append("academy_optin")
    if prepared.browser_lang:
        row.browser_lang = prepared.browser_lang
        update_fields.append("browser_lang")
    if prepared.consent_version:
        row.consent_version = prepared.consent_version
        update_fields.append("consent_version")
    row.attribution = _attribution(row.attribution, prepared)
    send_confirmation = _needs_confirmation(row, req, now)
    if send_confirmation:
        row.confirmation_token_digest = prepared.candidate_digest
        row.confirmation_sent_at = now
        update_fields.extend(["confirmation_token_digest", "confirmation_sent_at"])
    row.save(update_fields=update_fields)
    return row, False, send_confirmation


def _needs_confirmation(row: AcademySignup, request: Request, now) -> bool:
    """Whether this submission sends a confirmation email.

    An unconfirmed row gets one, at most once a minute.  A confirmed waitlist
    or recording row needs nothing.  A confirmed syllabus request is the
    reader asking for the PDF again: it is sent after a fresh confirmation,
    so the only mail a submission can trigger is still a confirmation.
    """

    if row.confirmed_at is not None and request.kind != AcademySignup.Kind.SYLLABUS:
        return False
    sent = row.confirmation_sent_at
    return sent is None or now - sent >= CONFIRMATION_COOLDOWN


def _store_answers(normalized: str, request: Request, answers: dict[str, str], *, now=None) -> None:
    """The waitlist's quick questions, added to the row the same reader just made."""

    if request.kind != AcademySignup.Kind.WAITLIST:
        return
    now = now or timezone.now()
    conn = connections[DEFAULT_DB_ALIAS]
    if conn.vendor == "postgresql":
        table = AcademySignup._meta.db_table
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                UPDATE {table}
                SET answers = COALESCE(answers, '{{}}'::jsonb) || %s::jsonb,
                    updated_at = %s
                WHERE normalized_email = %s
                  AND kind = %s
                  AND program = %s
                  AND session = ''
                """,
                [
                    json.dumps(answers),
                    now,
                    normalized,
                    AcademySignup.Kind.WAITLIST,
                    request.program,
                ],
            )
        return
    with transaction.atomic():
        row = AcademySignup.objects.filter(
            normalized_email=normalized,
            kind=AcademySignup.Kind.WAITLIST,
            program=request.program,
        ).first()
        if row is None:
            return
        row.answers = {**(row.answers or {}), **answers}
        row.save(update_fields=["answers", "updated_at"])


# --- the confirmation ---------------------------------------------------------------


def issue_token(row: AcademySignup, now) -> str:
    token = secrets.token_urlsafe(32)
    row.confirmation_token_digest = digest(token)
    row.confirmation_sent_at = now
    return token


def confirm(token: object, *, now=None) -> Outcome:
    """Confirm the address behind ``token``; idempotent for a second click."""

    now = now or timezone.now()
    token = clean(token, 100)
    if not token:
        return Outcome(False, "missing")
    token_digest = digest(token)
    conn = connections[DEFAULT_DB_ALIAS]
    if conn.vendor == "postgresql":
        return _confirm_postgres(token_digest, now)
    with transaction.atomic():
        row = AcademySignup.objects.filter(confirmation_token_digest=token_digest).first()
        if row is None:
            return Outcome(False, "invalid")
        sent = row.confirmation_sent_at
        already = row.confirmed_at is not None and sent is not None and row.confirmed_at >= sent
        if already:
            return Outcome(True, "confirmed", row.kind, row.program)
        if sent is None or now - sent > CONFIRMATION_TTL:
            return Outcome(False, "invalid", row.kind, row.program)
        row.confirmed_at = now
        row.save(update_fields=["confirmed_at", "updated_at"])
        if row.kind == AcademySignup.Kind.SYLLABUS:
            generation = row.confirmation_token_digest[:16]
            send_syllabus_mail(row, generation)
    logger.info("academy_confirm kind=%s email_ref=%s", row.kind, email_ref(row.normalized_email))
    return Outcome(True, "confirmed", row.kind, row.program)


def _confirm_postgres(token_digest: str, now) -> Outcome:
    """Single-statement PostgreSQL CTE confirm without SELECT FOR UPDATE."""

    min_sent_at = now - CONFIRMATION_TTL
    table = AcademySignup._meta.db_table
    sql = f"""
        WITH matched AS (
            SELECT id, kind, program, normalized_email, name, pdf_lang,
                   confirmation_token_digest, confirmation_sent_at, confirmed_at
            FROM {table}
            WHERE confirmation_token_digest = %s
            LIMIT 1
        ),
        updated AS (
            UPDATE {table} AS target
            SET confirmed_at = %s,
                updated_at = %s
            FROM matched
            WHERE target.id = matched.id
              AND target.confirmation_token_digest = %s
              AND target.confirmation_sent_at IS NOT NULL
              AND target.confirmation_sent_at >= %s
              AND (target.confirmed_at IS NULL OR target.confirmed_at < target.confirmation_sent_at)
            RETURNING target.id, target.confirmed_at
        )
        SELECT
            matched.id,
            matched.kind,
            matched.program,
            matched.normalized_email,
            matched.name,
            matched.pdf_lang,
            matched.confirmation_token_digest,
            matched.confirmation_sent_at,
            COALESCE(updated.confirmed_at, matched.confirmed_at) AS confirmed_at,
            (updated.id IS NOT NULL) AS did_confirm
        FROM matched
        LEFT JOIN updated ON updated.id = matched.id
    """
    with connections[DEFAULT_DB_ALIAS].cursor() as cursor:
        cursor.execute(sql, [token_digest, now, now, token_digest, min_sent_at])
        found = cursor.fetchone()
    if found is None:
        return Outcome(False, "invalid")
    (
        row_id,
        kind,
        program,
        normalized_email,
        name,
        pdf_lang,
        stored_digest,
        sent,
        confirmed_at,
        did_confirm,
    ) = found
    if not did_confirm:
        already = confirmed_at is not None and sent is not None and confirmed_at >= sent
        if already:
            return Outcome(True, "confirmed", kind, program)
        if sent is None or now - sent > CONFIRMATION_TTL:
            return Outcome(False, "invalid", kind, program)
        # Concurrent write raced between snapshot and UPDATE; re-check latest state.
        latest = (
            AcademySignup.objects.filter(pk=row_id)
            .values_list("confirmation_token_digest", "confirmation_sent_at", "confirmed_at")
            .first()
        )
        if latest is None:
            return Outcome(False, "invalid", kind, program)
        latest_digest, latest_sent, latest_confirmed = latest
        if (
            latest_digest == token_digest
            and latest_confirmed is not None
            and latest_sent is not None
            and latest_confirmed >= latest_sent
        ):
            return Outcome(True, "confirmed", kind, program)
        return Outcome(False, "invalid", kind, program)

    if kind == AcademySignup.Kind.SYLLABUS:
        row = AcademySignup(
            id=row_id,
            kind=kind,
            program=program,
            normalized_email=normalized_email,
            name=name,
            pdf_lang=pdf_lang,
            confirmation_token_digest=stored_digest,
            confirmation_sent_at=sent,
            confirmed_at=confirmed_at,
        )
        row._state.adding = False
        row._state.db = DEFAULT_DB_ALIAS
        send_syllabus_mail(row, stored_digest[:16])
    logger.info("academy_confirm kind=%s email_ref=%s", kind, email_ref(normalized_email))
    return Outcome(True, "confirmed", kind, program)


# --- the mail -----------------------------------------------------------------------


def _send_postgres(
    *,
    purpose: str,
    to: str,
    context: dict[str, Any],
    idempotency_key: str,
    category: str = "",
    sender: str | None = None,
    extra: dict[str, Any] | None = None,
):
    """Single-CTE PostgreSQL durable mail enqueue (JobIntent + EmailDelivery).

    Mirrors ``community_base.mail.service.send`` while cutting its 4 primary
    queries + savepoint down to 1 CTE statement on the non-conflict path.
    Falls back to ``send_package_mail`` on any idempotency key conflict.
    """

    from community_base.jobs.backends import is_parallel_handler
    from community_base.jobs.dispatch import _best_effort_submit, hash_key, hash_payload
    from community_base.jobs.models import JobIntent
    from community_base.kernel.conf import get as cb_get
    from community_base.kernel.context import current_context
    from community_base.kernel.hooks import resolve as cb_resolve
    from community_base.mail.idempotency import IDEMPOTENCY_PATTERN
    from community_base.mail.models import EmailDelivery
    from community_base.mail.service import (
        MailError,
        _context_hash,
        _preference_decision,
        _template_version,
        _transport_options,
        _validate_identifier,
    )

    from course_management.package_mail import send_package_mail

    _validate_identifier("purpose", purpose, 128)
    if not isinstance(to, str) or not to or len(to) > 254 or "@" not in to:
        raise MailError("invalid recipient")
    if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
        raise MailError("invalid mail idempotency key")

    category_value = category or ""
    sender_value = sender or ""
    transport_options = _transport_options(extra)
    context_hash = _context_hash(checked_context(purpose, context))
    template_version = _template_version(purpose)
    resolver = cb_get("MAIL_PREFERENCE_RESOLVER")
    resolver = cb_resolve(resolver) if isinstance(resolver, str) else resolver
    decision = resolver(purpose=purpose, category=category_value or None, to=to, user=None)
    allowed, reason = _preference_decision(decision)

    now = timezone.now()
    delivery_id = uuid.uuid4()
    delivery_table = EmailDelivery._meta.db_table
    conn = connections[DEFAULT_DB_ALIAS]

    if allowed:
        job_id = uuid.uuid4()
        job_table = JobIntent._meta.db_table
        handler = "cb_mail.deliver"
        key_hash = hash_key(f"mail:{idempotency_key}")
        payload = {"delivery_id": str(delivery_id)}
        payload_hash = hash_payload(payload)
        correlation_id = current_context().correlation_id or ""
        sql = f"""
            WITH new_job AS (
                INSERT INTO {job_table} (
                    id, handler, key_hash, payload, payload_hash, status,
                    attempts, max_attempts, available_at, lease_token,
                    lease_expires_at, correlation_id, external_id,
                    last_error, created_at, updated_at
                )
                VALUES (
                    %s::uuid, %s, %s, %s::jsonb, %s, %s,
                    0, 5, %s, NULL,
                    NULL, %s, '',
                    '', %s, %s
                )
                ON CONFLICT (key_hash) DO NOTHING
                RETURNING id
            ),
            new_delivery AS (
                INSERT INTO {delivery_table} (
                    id, idempotency_key, purpose, category, template_key,
                    template_version, recipient_email, recipient_user_id,
                    context_hash, context_data, transport_options, sender_id,
                    state, external_message_id, reason_code,
                    related_object_type, related_object_id, job_id,
                    created_at, updated_at
                )
                SELECT
                    %s::uuid, %s, %s, %s, %s,
                    %s, %s, NULL,
                    %s, %s::jsonb, %s::jsonb, %s,
                    %s, '', '',
                    '', '', new_job.id,
                    %s, %s
                FROM new_job
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id, job_id
            )
            SELECT
                (SELECT id FROM new_delivery),
                (SELECT job_id FROM new_delivery)
        """
        with conn.cursor() as cursor:
            cursor.execute(
                sql,
                [
                    str(job_id),
                    handler,
                    key_hash,
                    json.dumps(payload),
                    payload_hash,
                    JobIntent.Status.PENDING,
                    now,
                    correlation_id,
                    now,
                    now,
                    str(delivery_id),
                    idempotency_key,
                    purpose,
                    category_value,
                    purpose,
                    template_version,
                    to,
                    context_hash,
                    json.dumps(dict(context)),
                    json.dumps(transport_options),
                    sender_value,
                    EmailDelivery.State.PENDING,
                    now,
                    now,
                ],
            )
            inserted = cursor.fetchone()
        if not inserted or inserted[0] is None:
            return send_package_mail(
                purpose=purpose,
                to=to,
                context=context,
                idempotency_key=idempotency_key,
                category=category_value,
                sender=sender,
                extra=extra,
            )
        inserted_delivery_id, inserted_job_id = inserted
        deferred = handler in cb_get("JOBS_DEFERRED_HANDLERS") or is_parallel_handler(handler)
        if not deferred:
            if conn.in_atomic_block:
                transaction.on_commit(
                    lambda: _best_effort_submit(inserted_job_id),
                    using=DEFAULT_DB_ALIAS,
                    robust=True,
                )
            else:
                _best_effort_submit(inserted_job_id)
        delivery = EmailDelivery(
            id=inserted_delivery_id,
            idempotency_key=idempotency_key,
            purpose=purpose,
            category=category_value,
            template_key=purpose,
            template_version=template_version,
            recipient_email=to,
            context_hash=context_hash,
            context_data=dict(context),
            transport_options=transport_options,
            sender_id=sender_value,
            state=EmailDelivery.State.PENDING,
            job_id=inserted_job_id,
        )
        delivery._state.adding = False
        delivery._state.db = DEFAULT_DB_ALIAS
        return delivery

    sql = f"""
        INSERT INTO {delivery_table} (
            id, idempotency_key, purpose, category, template_key,
            template_version, recipient_email, recipient_user_id,
            context_hash, context_data, transport_options, sender_id,
            state, external_message_id, reason_code,
            related_object_type, related_object_id, job_id,
            created_at, updated_at
        )
        VALUES (
            %s::uuid, %s, %s, %s, %s,
            %s, %s, NULL,
            %s, %s::jsonb, %s::jsonb, %s,
            %s, '', %s,
            '', '', NULL,
            %s, %s
        )
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id
    """
    with conn.cursor() as cursor:
        cursor.execute(
            sql,
            [
                str(delivery_id),
                idempotency_key,
                purpose,
                category_value,
                purpose,
                template_version,
                to,
                context_hash,
                json.dumps(dict(context)),
                json.dumps(transport_options),
                sender_value,
                EmailDelivery.State.SUPPRESSED,
                reason,
                now,
                now,
            ],
        )
        inserted = cursor.fetchone()
    if not inserted or inserted[0] is None:
        return send_package_mail(
            purpose=purpose,
            to=to,
            context=context,
            idempotency_key=idempotency_key,
            category=category_value,
            sender=sender,
            extra=extra,
        )
    delivery = EmailDelivery(
        id=inserted[0],
        idempotency_key=idempotency_key,
        purpose=purpose,
        category=category_value,
        template_key=purpose,
        template_version=template_version,
        recipient_email=to,
        context_hash=context_hash,
        context_data=dict(context),
        transport_options=transport_options,
        sender_id=sender_value,
        state=EmailDelivery.State.SUPPRESSED,
        reason_code=reason,
    )
    delivery._state.adding = False
    delivery._state.db = DEFAULT_DB_ALIAS
    return delivery


def _send(**kwargs: Any):
    if (
        connections[DEFAULT_DB_ALIAS].vendor == "postgresql"
        and kwargs.get("user") is None
        and kwargs.get("related") is None
    ):
        return _send_postgres(**kwargs)
    from course_management.package_mail import send_package_mail

    return send_package_mail(**kwargs)


def _request_title(row: AcademySignup) -> str:
    if row.kind == AcademySignup.Kind.RECORDING:
        session = _sessions().get(row.session) or {}
        return f"the recording of {session.get('title') or 'the session'}"
    name = _programs().get(row.program, row.program)
    if row.kind == AcademySignup.Kind.SYLLABUS:
        return f"the {name} syllabus"
    return f"the {name} waitlist"


def _sender(row: AcademySignup) -> dict[str, Any]:
    if row.kind == AcademySignup.Kind.RECORDING:
        return {"sender": SESSIONS_SENDER, "extra": {"reply_to": [SESSIONS_REPLY_TO]}}
    return {"sender": COURSES_SENDER}


def send_confirmation_mail(row: AcademySignup, token: str, *, request_title: str | None = None):
    """The double opt-in email: the one mail an unconfirmed address may get."""

    from course_management.package_mail import mail_idempotency_key

    return _send(
        purpose=CONFIRM_PURPOSE,
        to=row.normalized_email,
        context={
            "user_name": row.name,
            "request_title": request_title if request_title is not None else _request_title(row),
            "confirm_url": f"{academy_url('confirm/')}?token={token}",
        },
        idempotency_key=mail_idempotency_key(CONFIRM_PURPOSE, str(row.pk), digest(token)[:16]),
        **_sender(row),
    )


def syllabus_link(program: str, lang: str, *, now=None) -> str:
    """The signed link to one syllabus PDF; it stops working after a week."""

    signer = signing.TimestampSigner(salt=SYLLABUS_LINK_SALT)
    token = signer.sign(f"{program}-{lang}")
    return f"{academy_url(f'syllabus/{program}-{lang}.pdf')}?token={token}"


def syllabus_file_of(name: str, token: object) -> tuple[str, str] | str:
    """``(program, lang)`` a valid link names, else ``"invalid"`` or ``"expired"``."""

    signer = signing.TimestampSigner(salt=SYLLABUS_LINK_SALT)
    try:
        value = signer.unsign(str(token or ""), max_age=SYLLABUS_LINK_TTL)
    except signing.SignatureExpired:
        return "expired"
    except signing.BadSignature:
        return "invalid"
    if value != name:
        return "invalid"
    program, _, lang = value.rpartition("-")
    if lang not in SYLLABUS_LANGS or program not in _programs():
        return "invalid"
    return program, lang


def send_syllabus_mail(row: AcademySignup, generation: str):
    """The syllabus link, in the language asked for, to a confirmed address."""

    from course_management.package_mail import mail_idempotency_key

    if row.confirmed_at is None:
        return None
    lang = row.pdf_lang if row.pdf_lang in SYLLABUS_LANGS else "en"
    return _send(
        purpose=SYLLABUS_PURPOSE,
        to=row.normalized_email,
        context={
            "user_name": row.name,
            "program_name": _programs().get(row.program, row.program),
            "lang": lang,
            "syllabus_url": syllabus_link(row.program, lang),
        },
        idempotency_key=mail_idempotency_key(SYLLABUS_PURPOSE, str(row.pk), generation),
        **_sender(row),
    )
