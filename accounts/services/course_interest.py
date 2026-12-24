"""DataTalks.Club Weekly signups beside a course's printable download.

A course page lists the worksheet whose ``course_slug`` names its family
(``content.sync_parsers.downloads``), with the direct PDF link and, beside it,
an optional form: an email address and an unticked box asking for
DataTalks.Club Weekly.  The PDF never depends on the form.

The flow is a double opt-in, on purpose stricter than the generic /newsletter
form, because it also records which course the reader is interested in:

1. The form stores one :class:`~accounts.models.CourseInterestSignup` row and
   emails a confirmation link (``course-interest-confirm``).  The reply is the
   same for every valid address -- new, already subscribed, unsubscribed or
   suppressed -- so the form reveals nothing about anybody's contact state,
   and an anonymous post can never tag an address it does not own.
2. The link opens a page with one button; only that POST (not the GET a mail
   scanner makes) confirms.  Confirming re-resolves the course on the server,
   reads the Relay opt-out state, and, unless Relay holds any opt-out (global,
   audience or client unsubscribe, bounce, complaint, newsletter category
   off), upserts the address into ``dtc``/``dtc-newsletter`` as subscribed
   with ``consent-site``, ``consent-course-download`` and
   ``course-interest-<course slug>``.  An opt-out is never overridden here.

The course tag comes only from the server-resolved family slug: the browser
posts a download slug, the site reads that worksheet's synced ``course_slug``
and accepts it only while a visible ``courses.Course`` carries it.  Live Relay
had no interest-tag convention (``course-<slug>`` marks registrants and feeds
course mail), so interest uses its own ``course-interest-`` prefix and never
joins a course's announcement audience.

Logs carry a short digest of the address, never the address.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

CONFIRM_PURPOSE = "course-interest-confirm"
#: Version of the consent wording the form shows; bump it when the copy changes.
CONSENT_VERSION = "course-download-2026-12-08"
CONSENT_SOURCE = "course download"
INTEREST_TAG_PREFIX = "course-interest-"
CONFIRMATION_TTL = timedelta(days=7)
#: A repeat submission inside this window stores nothing new and sends no mail.
CONFIRMATION_COOLDOWN = timedelta(minutes=5)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")
MAX_EMAIL = 254
MAX_TOKEN = 100
COURSES_SENDER = "courses"


class SignupRefused(ValueError):
    """A submission the page cannot accept; ``str()`` is the error code."""


@dataclass(frozen=True)
class CourseDownload:
    """A worksheet whose course association resolved to a visible family."""

    slug: str
    title: str
    lead: str
    pdf_path: str
    course_slug: str
    course_title: str

    @property
    def interest_tag(self) -> str:
        return f"{INTEREST_TAG_PREFIX}{self.course_slug}"


@dataclass(frozen=True)
class Confirmation:
    """What a confirmation found: ``state`` picks the page's copy."""

    state: str  # "confirmed", "opted_out", "invalid", "failed"
    course_title: str = ""
    course_slug: str = ""
    #: The download the form was for and the address the click proved, so
    #: the page can hand over the file (never rendered as such).
    download_slug: str = ""
    address: str = ""


def _visible_course_title(course_slug: str) -> str | None:
    from courses.models import Course

    if not course_slug:
        return None
    return (
        Course.objects.filter(slug=course_slug, visible=True)
        .values_list("title", flat=True)
        .first()
    )


def _download_of(record: dict, course_title: str) -> CourseDownload:
    from django.urls import reverse

    slug = str(record["slug"])
    return CourseDownload(
        slug=slug,
        title=str(record.get("title") or ""),
        lead=str(record.get("lead") or ""),
        # The worksheet's own PDF route (the record's public path is its page).
        pdf_path=reverse("download-worksheet-pdf", args=[slug]),
        course_slug=str(record["course_slug"]),
        course_title=course_title,
    )


def resolve_download(download_slug: str) -> CourseDownload | None:
    """The worksheet ``download_slug`` names, if its course is a visible family.

    ``None`` for an unknown worksheet, one without ``course_slug``, or an
    orphan whose slug no visible family carries.
    """

    from content import catalogue

    record = catalogue.download_worksheet(download_slug)
    if record is None:
        return None
    title = _visible_course_title(str(record.get("course_slug") or ""))
    if title is None:
        return None
    return _download_of(record, title)


def downloads_for_course(course_slug: str, course_title: str) -> tuple[CourseDownload, ...]:
    """Every published worksheet naming this (visible) family, in slug order."""

    from content import catalogue, resource_page_settings

    records = sorted(catalogue.download_worksheets(), key=lambda record: str(record.get("slug")))
    if getattr(settings, "DOWNLOADS_CATALOG_ENABLED", False):
        overrides = resource_page_settings.resource_overrides()
        projected = []
        for record in records:
            metadata = resource_page_settings.page_metadata(
                record, overrides.get(str(record["slug"]), {})
            )
            if metadata["course_slug"] == course_slug:
                projected.append(
                    _download_of(
                        {**record, **metadata, "lead": metadata["page_lead"]}, course_title
                    )
                )
        return tuple(projected)
    return tuple(
        _download_of(record, course_title)
        for record in records
        if record.get("course_slug") == course_slug
    )


# --- helpers -------------------------------------------------------------------------


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def email_ref(normalized_email: str) -> str:
    """The short address digest logs carry instead of the address."""

    return digest(normalized_email)[:12]


def is_test_address(normalized_email: str) -> bool:
    """Reserved addresses that never receive mail (tests and live checks)."""

    domain = normalized_email.rpartition("@")[2]
    return domain in {"example.com", "example.org", "example.net"} or domain.endswith(".invalid")


def normalized_email(raw: object) -> str:
    value = raw.strip()[:MAX_EMAIL] if isinstance(raw, str) else ""
    normalized = value.lower()
    if not EMAIL_RE.match(normalized):
        raise SignupRefused("invalid_email")
    try:
        validate_email(normalized)
    except ValidationError as error:
        raise SignupRefused("invalid_email") from error
    return normalized


def _admit(normalized: str) -> None:
    """A durable per-address ceiling shared by every worker (2 a minute).

    Keyed by the address only: behind the proxy ``REMOTE_ADDR`` is not the
    visitor.  The confirmation cooldown below bounds the mail itself.
    """

    from management_auth.models import APIRateAdmission
    from management_auth.rate_limits import RateLimitExceeded, RateLimitUnavailable, admit

    subject = hashlib.sha256(b"dtc:course-interest:v1\0" + normalized.encode()).hexdigest()
    try:
        admit(
            cost_class=APIRateAdmission.CostClass.ADAPTIVE,
            cost=5,
            invalid_prefix=f"course-interest-{subject}",
        )
    except (RateLimitExceeded, RateLimitUnavailable) as error:
        raise SignupRefused("rate_limited") from error


# --- the form ------------------------------------------------------------------------


def submit(
    download: CourseDownload,
    *,
    email: object,
    consent: bool,
    now=None,
    admit: bool = True,
    contact_details: dict[str, str] | None = None,
    allow_download_only: bool = False,
) -> str | None:
    """Store the request and queue its confirmation email.

    Raises :class:`SignupRefused` (``invalid_email``, ``consent_required``,
    ``rate_limited``).  Every accepted address gets the same outcome for the
    caller, whatever Relay holds for it.  A reserved test address
    (:func:`is_test_address`) gets no mail; its fresh token is returned
    instead so a test or a live check can confirm it.  The view never shows it.
    """

    now = now or timezone.now()
    normalized = normalized_email(email)
    if not consent and not allow_download_only:
        raise SignupRefused("consent_required")
    if admit:
        _admit(normalized)
    from courses.services import email_verification

    with transaction.atomic():
        # The address first, then the signup row: the confirm click's lock
        # order (intake 223bd9d8).  The email below is a confirmation request
        # for the address like a registration's, so it is stamped on it.
        address = email_verification.lock_address(normalized)
        row, created = _request_row(normalized, download, now, newsletter_consent=bool(consent))
        if not created:
            row.submissions += 1
            row.download_slug = download.slug
            row.consent_version = CONSENT_VERSION
            row.newsletter_consent = bool(consent)
        sent = row.confirmation_sent_at
        send = sent is None or now - sent >= CONFIRMATION_COOLDOWN
        token = ""
        if send:
            token = secrets.token_urlsafe(32)
            row.confirmation_token_digest = digest(token)
            row.confirmation_sent_at = now
            if contact_details is not None:
                row.contact_details = contact_details
        row.save()
        if send and address.confirmed_at is None:
            email_verification.note_requested(address, now)
        if send and not is_test_address(normalized):
            # Recorded in this transaction, not from ``on_commit``: the raw
            # token exists only here, so a callback lost after the commit left
            # a row stamped "sent" with no mail and no way to send one inside
            # the cooldown.  Now the stamp and the delivery commit together.
            send_confirmation_mail(row, download, token)
    logger.info(
        "course_interest_submitted",
        extra={
            "course_slug": download.course_slug,
            "new_request": created,
            "confirmation_sent": send,
            "email_ref": email_ref(normalized),
        },
    )
    return token if is_test_address(normalized) else None


def _request_row(
    normalized: str, download: CourseDownload, now, *, newsletter_consent: bool = True
):
    from accounts.models import CourseInterestSignup

    # The row stays locked until submit() commits, so an overlapping submission
    # for the same address and course waits, then sees this one's
    # ``confirmation_sent_at`` and cooldown: one token, one email, no lost
    # ``submissions`` increment.  Only the database is touched under the lock:
    # the confirmation is a delivery row here and its job sends it after commit.
    key = {"normalized_email": normalized, "course_slug": download.course_slug}
    locked = CourseInterestSignup.objects.select_for_update()
    row = locked.filter(**key).first()
    if row is not None:
        return row, False
    try:
        with transaction.atomic():
            return (
                CourseInterestSignup.objects.create(
                    **key,
                    download_slug=download.slug,
                    newsletter_consent=newsletter_consent,
                    consent_version=CONSENT_VERSION,
                    created_at=now,
                ),
                True,
            )
    except IntegrityError:
        # A concurrent first submission won the insert (the unique index made
        # this one wait for it to commit); lock and update its row.
        return locked.get(**key), False


def confirm_url(token: str) -> str:
    from django.urls import reverse

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('course_interest_confirm')}?token={token}"


def send_confirmation_mail(row, download: CourseDownload, token: str):
    from course_management.package_mail import mail_idempotency_key, send_package_mail

    return send_package_mail(
        purpose=CONFIRM_PURPOSE,
        to=row.normalized_email,
        context={
            "course_title": download.course_title,
            "download_title": download.title,
            "confirm_url": confirm_url(token),
        },
        idempotency_key=mail_idempotency_key(CONFIRM_PURPOSE, str(row.pk), digest(token)[:16]),
        category="account",
        sender=COURSES_SENDER,
    )


# --- the confirmation ------------------------------------------------------------------


def pending_row(token: object, *, now=None):
    """The row an unexpired ``token`` names, or ``None``."""

    from accounts.models import CourseInterestSignup

    now = now or timezone.now()
    token = token.strip()[:MAX_TOKEN] if isinstance(token, str) else ""
    if not token:
        return None
    row = CourseInterestSignup.objects.filter(confirmation_token_digest=digest(token)).first()
    sent = row.confirmation_sent_at if row is not None else None
    if row is None or sent is None or now - sent > CONFIRMATION_TTL:
        return None
    return row


def course_title_of(row) -> str:
    return _visible_course_title(row.course_slug) or ""


def confirm(token: object, *, now=None) -> Confirmation:
    """Subscribe and tag the address behind ``token``; a second click changes nothing."""

    from community_base.mail.relay_contacts import RelayContactsError

    from accounts.services.newsletter_relay import push_consent, relay_batch_opt_out_reasons

    now = now or timezone.now()
    row = pending_row(token, now=now)
    if row is None:
        return Confirmation("invalid")
    title = course_title_of(row)
    if row.course_slug and not title:
        # The family was hidden or renamed since the form: no tag to give.
        return Confirmation("invalid")
    result = Confirmation(
        "confirmed", title, row.course_slug, row.download_slug, row.normalized_email
    )
    opted_out = Confirmation(
        "opted_out", title, download_slug=row.download_slug, address=row.normalized_email
    )
    if row.confirmed_at is not None and row.confirmed_at >= row.confirmation_sent_at:
        if not row.newsletter_consent:
            return result
        return result if row.outcome == row.Outcome.SYNCED else opted_out
    reason = None
    if row.newsletter_consent:
        try:
            reason = relay_batch_opt_out_reasons([row.normalized_email])[0]
            if reason is None:
                push_consent(row.normalized_email, interest_tags(row.course_slug))
        except (RelayContactsError, OSError):
            logger.warning(
                "course_interest_confirm_failed",
                extra={"signup_id": row.pk, "course_slug": row.course_slug},
            )
            return Confirmation("failed", title)
        row.confirmed_at = now
        row.outcome = row.Outcome.SYNCED if reason is None else row.Outcome.OPTED_OUT
        row.opt_out_reason = reason or ""
        row.save(update_fields=["confirmed_at", "outcome", "opt_out_reason", "updated_at"])
    else:
        row.confirmed_at = now
        row.save(update_fields=["confirmed_at", "updated_at"])
    # The click proves the address for every first touch (intake 223bd9d8):
    # the download's file, and whatever else waits on the address (event
    # seats, course registrations), is released with it.  An opt-out held in
    # Relay still blocks the newsletter above; it does not unprove the click.
    from courses.services import email_verification

    email_verification.confirm_address(
        row.normalized_email,
        method=email_verification.EmailVerification.Method.DOWNLOAD_LINK,
        now=now,
    )
    logger.info(
        "course_interest_confirmed",
        extra={"signup_id": row.pk, "course_slug": row.course_slug, "outcome": row.outcome},
    )
    return result if reason is None else opted_out


def interest_tags(course_slug: str) -> list[str]:
    """The Relay tags a confirmed download signup carries, whichever path confirmed it.

    ``consent-site`` and ``consent-course-download``, plus
    ``course-interest-<course slug>`` for a worksheet of a course; a download
    without a course (``course_slug == ""``) is only subscribed.
    """

    from accounts.services.newsletter_relay import consent_tags

    interest = [f"{INTEREST_TAG_PREFIX}{course_slug}"] if course_slug else []
    return [*consent_tags(CONSENT_SOURCE), *interest]


#: The durable job that pushes an onboarding-confirmed signup to Relay.
CONTACTS_HANDLER = "accounts.course_interest_contacts"


def record_confirmed_interest(
    download: CourseDownload,
    *,
    email: str,
    contact_details: dict[str, str] | None = None,
    now=None,
) -> None:
    """A download signup whose address the onboarding click just proved (issue #670).

    The same record and the same Relay consent and tags as this module's own
    confirmation (:func:`confirm`): one ``CourseInterestSignup`` row per
    address and course, confirmed now, and pushed by a durable job after
    commit (never a Relay call inside the caller's transaction).  An opt-out
    held in Relay still wins (:func:`sync_confirmed_interest`).
    """

    from accounts.services.newsletter_relay import _stamp, queue_contacts_job

    now = now or timezone.now()
    normalized = normalized_email(email)
    with transaction.atomic():
        row, created = _request_row(normalized, download, now)
        if not created:
            row.submissions += 1
            row.download_slug = download.slug
            row.consent_version = CONSENT_VERSION
        if contact_details is not None:
            row.contact_details = contact_details
        row.newsletter_consent = True
        row.confirmed_at = now
        row.outcome = row.Outcome.PENDING
        row.opt_out_reason = ""
        row.save()
        key = f"course-interest:{row.pk}:{_stamp(now)}"
        transaction.on_commit(
            lambda: queue_contacts_job(
                CONTACTS_HANDLER, key, {"signup_id": row.pk}, {"signup_id": row.pk}
            )
        )
    logger.info(
        "course_interest_confirmed_by_onboarding",
        extra={"signup_id": row.pk, "course_slug": download.course_slug},
    )


def sync_confirmed_interest(signup_id: int) -> str:
    """The job half of :func:`record_confirmed_interest`; returns the outcome."""

    from accounts.models import CourseInterestSignup
    from accounts.services.newsletter_relay import push_consent, relay_batch_opt_out_reasons

    row = CourseInterestSignup.objects.filter(pk=signup_id, confirmed_at__isnull=False).first()
    if row is None:
        return "skipped"
    if row.outcome == row.Outcome.SYNCED:
        return "synced"
    reason = relay_batch_opt_out_reasons([row.normalized_email])[0]
    if reason is None:
        push_consent(row.normalized_email, interest_tags(row.course_slug))
    row.outcome = row.Outcome.SYNCED if reason is None else row.Outcome.OPTED_OUT
    row.opt_out_reason = reason or ""
    row.save(update_fields=["outcome", "opt_out_reason", "updated_at"])
    return row.outcome


# --- the form's rendering ---------------------------------------------------------------


def weekly_signup_form(
    download: CourseDownload,
    *,
    email: str = "",
    error: str = "",
    error_field: str = "",
):
    """The Weekly signup for ``forms/_signup_form.html``: ``email`` and ``consent``.

    Rendering only: :func:`submit` reads the POST (``email``, ``consent=yes``,
    the ``company`` honeypot).  On the retry page the refusal is shown on its
    field.
    """

    from django import forms

    class WeeklySignupForm(forms.Form):
        email = forms.EmailField(
            label="Email",
            widget=forms.EmailInput(attrs={"class": "form-control", "autocomplete": "email"}),
        )
        consent = forms.BooleanField(
            label=(
                "Send me DataTalks.Club Weekly and note my interest in "
                f"{download.course_title}. I can unsubscribe anytime."
            ),
            widget=forms.CheckboxInput(attrs={"class": "form-check-input", "value": "yes"}),
        )

    auto_id = f"download-{download.slug}-%s"
    if not error:
        return WeeklySignupForm(auto_id=auto_id, initial={"email": email})
    form = WeeklySignupForm({"email": email}, auto_id=auto_id)
    form.errors.clear()
    form.add_error("consent" if error_field == "consent" else "email", error)
    return form
