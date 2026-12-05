"""The Academy forms: store a request, confirm the address, then send.

Three forms on the Academy pages post here from ``academy/static/academy/
academy.js`` (``academy.api``) with the request bodies the retired signup
backend (an AWS Lambda) took, so the field keys, values and validation are
the same:

waitlist   ``{email, track, name, payment_plan, ...}`` from the home and
           program pages; a later ``{email, track, answers}`` post adds the
           optional quick-question answers to that row.
syllabus   ``{source: "syllabus-<program>", email, lang}``: the full syllabus
           PDF, mailed once the address is confirmed.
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
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

from content import catalogue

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


def _request_of(data: dict[str, Any]) -> Request:
    source = clean(data.get("source"))
    if source == LAYOFF_PROOF_SOURCE:
        # Registering for a session is the event page's form now; only the QR
        # recording form still posts this source.
        session = clean(data.get("session"))
        if clean(data.get("form")) != "qr" or session not in _sessions():
            raise SignupRefused("invalid_session")
        return Request(AcademySignup.Kind.RECORDING, session=session)
    if source.startswith(SYLLABUS_SOURCE_PREFIX):
        program = source[len(SYLLABUS_SOURCE_PREFIX) :]
        if program not in _programs():
            raise SignupRefused("invalid_track")
        if clean(data.get("lang")).lower() not in SYLLABUS_LANGS:
            raise SignupRefused("invalid_lang")
        return Request(AcademySignup.Kind.SYLLABUS, program=program)
    track = clean(data.get("track"))
    if track not in _programs():
        raise SignupRefused("invalid_track")
    return Request(AcademySignup.Kind.WAITLIST, program=track)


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


def _attribution(row: AcademySignup, data: dict[str, Any]) -> dict[str, Any]:
    held = dict(row.attribution or {})
    snapshot = {key: clean(data.get(key)) for key in UTM_KEYS if clean(data.get(key))}
    held.setdefault("first_utm", snapshot)
    held["last_utm"] = snapshot
    for key in ("referrer", "page"):
        value = clean(data.get(key))
        if value and not held.get(key):
            held[key] = value
    held.setdefault("source_tag", attribution_source(data))
    return held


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
    answers = _answers(data)
    if answers:
        _store_answers(normalized, request, answers)
        return
    with transaction.atomic():
        row, created = _locked_row(original, normalized, request, now)
        _update(row, data, request, created=created)
        send_confirmation = _needs_confirmation(row, request, now)
        if send_confirmation:
            token = issue_token(row, now)
        row.save()
        if send_confirmation and not normalized.endswith("@example.com"):
            transaction.on_commit(lambda: send_confirmation_mail(row, token))
    logger.info(
        "academy_signup kind=%s created=%s confirmation_sent=%s email_ref=%s",
        row.kind,
        created,
        send_confirmation,
        email_ref(normalized),
    )


def _locked_row(
    original: str, normalized: str, request: Request, now
) -> tuple[AcademySignup, bool]:
    key = {
        "normalized_email": normalized,
        "kind": request.kind,
        "program": request.program,
        "session": request.session,
    }
    row = AcademySignup.objects.select_for_update().filter(**key).first()
    if row is not None:
        return row, False
    try:
        with transaction.atomic():
            return (
                AcademySignup.objects.create(
                    **key,
                    original_email=original,
                    is_test=is_test_address(normalized),
                    created_at=now,
                    submissions=0,
                ),
                True,
            )
    except IntegrityError:
        # A concurrent first submission won the insert; update its row.
        return AcademySignup.objects.select_for_update().get(**key), False


def _update(row: AcademySignup, data: dict[str, Any], request: Request, *, created: bool) -> None:
    row.submissions = (row.submissions or 0) + 1
    if not created:
        row.original_email = clean(data.get("email"), 254) or row.original_email
    name = clean(data.get("name"), 60)
    if name:
        row.name = name
    if request.kind == AcademySignup.Kind.WAITLIST:
        plan = clean(data.get("payment_plan"))
        if plan:
            if plan not in _payment_plans():
                raise SignupRefused("invalid_payment_plan")
            row.payment_plan = plan
    elif request.kind == AcademySignup.Kind.SYLLABUS:
        row.pdf_lang = clean(data.get("lang")).lower()
    else:
        status = clean(data.get("status"))
        if status in _statuses():
            row.status = status
        if clean(data.get("academy_optin")) == "yes":
            row.academy_optin = True
    if request.kind != AcademySignup.Kind.SYLLABUS:
        # The syllabus form's ``lang`` is the PDF's language, set above.
        row.browser_lang = clean(data.get("lang"), 40) or row.browser_lang
    consent = clean(data.get("consent_version"), 40)
    if consent:
        row.consent_version = consent
    row.attribution = _attribution(row, data)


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


def _store_answers(normalized: str, request: Request, answers: dict[str, str]) -> None:
    """The waitlist's quick questions, added to the row the same reader just made."""

    if request.kind != AcademySignup.Kind.WAITLIST:
        return
    with transaction.atomic():
        row = (
            AcademySignup.objects.select_for_update()
            .filter(
                normalized_email=normalized,
                kind=AcademySignup.Kind.WAITLIST,
                program=request.program,
            )
            .first()
        )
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
    with transaction.atomic():
        row = (
            AcademySignup.objects.select_for_update()
            .filter(confirmation_token_digest=digest(token))
            .first()
        )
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
            transaction.on_commit(lambda: send_syllabus_mail(row, generation))
    logger.info("academy_confirm kind=%s email_ref=%s", row.kind, email_ref(row.normalized_email))
    return Outcome(True, "confirmed", row.kind, row.program)


# --- the mail -----------------------------------------------------------------------


def _send(**kwargs: Any):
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


def send_confirmation_mail(row: AcademySignup, token: str):
    """The double opt-in email: the one mail an unconfirmed address may get."""

    from course_management.package_mail import mail_idempotency_key

    return _send(
        purpose=CONFIRM_PURPOSE,
        to=row.normalized_email,
        context={
            "user_name": row.name,
            "request_title": _request_title(row),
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
