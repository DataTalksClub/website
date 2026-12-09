"""Newsletter signup service wired to Relay's public list subscribe endpoint.

``POST /newsletter`` validates and queues (:func:`queue_newsletter_subscription`);
the worker makes the Relay call (:func:`run_newsletter_subscription`), so the
request thread makes no outbound HTTP.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta

import requests
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.kernel.conf import get
from community_base.mail.relay import RequestsTransport
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

NEWSLETTER_LIST_SLUG = "dtc-newsletter"
NEWSLETTER_CONTACT_EMAIL = "alexey@datatalks.club"
NEWSLETTER_TIMEOUT_SECONDS = 10
MAX_PAGE_URL_LENGTH = 2048
NEWSLETTER_SUBSCRIBE_HANDLER = "core.newsletter.subscribe"
# A future ``available_at`` keeps ``dispatch_after_commit`` from submitting the
# job over HTTP when the request commits; the worker picks it up on its poll.
NEWSLETTER_JOB_DELAY = timedelta(seconds=2)
# A pending row older than this lost its job (retries exhausted); a new
# submission for the address queues it again.
NEWSLETTER_REQUEUE_AFTER = timedelta(hours=1)

MESSAGES: dict[str, str] = {
    "subscribed": (
        "You're in! Your Slack invite is on its way. It usually arrives within 3 minutes."
    ),
    "already_subscribed": "You're already subscribed to our newsletter.",
    "not_resubscribed": (
        "This address unsubscribed earlier, so we can't add it again from this form. "
        f"Email {NEWSLETTER_CONTACT_EMAIL} and we'll sort it out."
    ),
    "invalid_email": "Please enter a valid email address.",
    "rate_limited": "Too many attempts. Please try again in a few minutes.",
    "failed": (
        "Something went wrong and we couldn't subscribe you. "
        f"Please try again, or email {NEWSLETTER_CONTACT_EMAIL}."
    ),
    "timeout": (
        f"The request took too long. Please try again, or email {NEWSLETTER_CONTACT_EMAIL}."
    ),
}


@dataclass(frozen=True)
class NewsletterSubscribeResult:
    """Normalized outcome returned by :func:`subscribe_to_newsletter`."""

    ok: bool
    status: str
    message: str
    http_status: int


def map_relay_outcome(status_code: int, body: object) -> NewsletterSubscribeResult:
    """Map one Relay public list subscribe response to a user-facing result."""

    if status_code == 200 and isinstance(body, dict):
        relay_status = body.get("status")
        if isinstance(relay_status, str) and relay_status in MESSAGES and relay_status != "failed":
            return NewsletterSubscribeResult(
                ok=True,
                status=relay_status,
                message=MESSAGES[relay_status],
                http_status=200,
            )

    if status_code == 400 and isinstance(body, dict):
        error = body.get("error")
        fields = error.get("fields") if isinstance(error, dict) else None
        if isinstance(fields, dict) and fields.get("email"):
            return NewsletterSubscribeResult(
                ok=False,
                status="invalid_email",
                message=MESSAGES["invalid_email"],
                http_status=400,
            )

    if status_code == 429:
        return NewsletterSubscribeResult(
            ok=False,
            status="rate_limited",
            message=MESSAGES["rate_limited"],
            http_status=429,
        )

    return NewsletterSubscribeResult(
        ok=False,
        status="failed",
        message=MESSAGES["failed"],
        http_status=502,
    )


def subscribe_to_newsletter(
    email: str,
    *,
    company: str = "",
    page: str = "",
    transport: RequestsTransport | None = None,
) -> NewsletterSubscribeResult:
    """Submit a newsletter signup to Relay's public list endpoint (worker only)."""

    if company.strip():
        return NewsletterSubscribeResult(
            ok=True,
            status="subscribed",
            message=MESSAGES["subscribed"],
            http_status=200,
        )

    normalized_email = email.strip()
    if not normalized_email:
        return NewsletterSubscribeResult(
            ok=False,
            status="invalid_email",
            message=MESSAGES["invalid_email"],
            http_status=400,
        )
    try:
        validate_email(normalized_email)
    except ValidationError:
        return NewsletterSubscribeResult(
            ok=False,
            status="invalid_email",
            message=MESSAGES["invalid_email"],
            http_status=400,
        )

    base_url = _relay_base_url()
    if not base_url:
        logger.warning("newsletter_relay_unconfigured")
        return NewsletterSubscribeResult(
            ok=False,
            status="failed",
            message=MESSAGES["failed"],
            http_status=503,
        )

    endpoint = f"{base_url}/api/public/lists/{NEWSLETTER_LIST_SLUG}/subscribe"
    safe_page = page.strip()[:MAX_PAGE_URL_LENGTH]
    client_transport = transport or RequestsTransport()
    try:
        response = client_transport.request(
            "POST",
            endpoint,
            json={"email": normalized_email, "company": "", "page": safe_page},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=NEWSLETTER_TIMEOUT_SECONDS,
        )
    except requests.Timeout:
        logger.warning("newsletter_relay_timeout")
        return NewsletterSubscribeResult(
            ok=False,
            status="timeout",
            message=MESSAGES["timeout"],
            http_status=504,
        )
    except requests.RequestException as exc:
        logger.warning("newsletter_relay_request_failed", extra={"error_type": type(exc).__name__})
        return NewsletterSubscribeResult(
            ok=False,
            status="failed",
            message=MESSAGES["failed"],
            http_status=502,
        )

    try:
        body: object = response.json()
    except (ValueError, TypeError):
        body = None
    return map_relay_outcome(response.status_code, body)


def queue_newsletter_subscription(
    email: str,
    *,
    company: str = "",
    page: str = "",
) -> NewsletterSubscribeResult:
    """Validate a signup and queue the Relay call for the worker.

    The request answers right away; the worker submits the address to Relay
    (intake 3503a4c2).  The visitor sees the "subscribed" answer for any
    valid address, as before for a new subscriber.  One pending row per
    address means a double submit calls Relay once.
    """

    if company.strip():
        return _result("subscribed", ok=True, http_status=200)
    normalized_email = email.strip().lower()
    if not normalized_email:
        return _result("invalid_email", ok=False, http_status=400)
    try:
        validate_email(normalized_email)
    except ValidationError:
        return _result("invalid_email", ok=False, http_status=400)
    if not _relay_base_url():
        logger.warning("newsletter_relay_unconfigured")
        return _result("failed", ok=False, http_status=503)

    safe_page = page.strip()[:MAX_PAGE_URL_LENGTH]
    try:
        _queue_pending_signup(normalized_email, safe_page)
    except IntegrityError:
        # A concurrent submit for the same address created the row first;
        # its job covers this one.
        logger.info("newsletter_signup_already_pending")
    return _result("subscribed", ok=True, http_status=200)


def _queue_pending_signup(normalized_email: str, page: str) -> None:
    from core.models import PendingNewsletterSignup

    now = timezone.now()
    with transaction.atomic():
        row = PendingNewsletterSignup.objects.filter(normalized_email=normalized_email).first()
        if row is None:
            # The unique address makes a concurrent create raise IntegrityError.
            row = PendingNewsletterSignup.objects.create(
                normalized_email=normalized_email, page=page, queued_at=now
            )
        elif row.queued_at > now - NEWSLETTER_REQUEUE_AFTER:
            return
        else:
            # Conditional on the count read above, so of two concurrent
            # re-queues only one moves the row and queues a job.
            moved = PendingNewsletterSignup.objects.filter(
                pk=row.pk, dispatches=row.dispatches
            ).update(dispatches=row.dispatches + 1, queued_at=now)
            if not moved:
                return
            row.dispatches += 1
        dispatch_after_commit(
            NEWSLETTER_SUBSCRIBE_HANDLER,
            f"newsletter-signup:{row.pk}:{row.dispatches}",
            {"signup_id": row.pk},
            available_at=now + NEWSLETTER_JOB_DELAY,
        )


@register_handler(NEWSLETTER_SUBSCRIBE_HANDLER)
def run_newsletter_subscription(context: JobContext, payload: JobPayload) -> None:
    """Worker: submit one pending signup to Relay, then forget the address."""

    del context
    from core.models import PendingNewsletterSignup

    signup_id = payload.get("signup_id")
    if not isinstance(signup_id, int) or isinstance(signup_id, bool):
        raise PermanentJobError("newsletter_invalid_payload")
    row = PendingNewsletterSignup.objects.filter(pk=signup_id).first()
    if row is None:
        return  # Already submitted by an earlier run of this job.
    result = subscribe_to_newsletter(row.normalized_email, page=row.page)
    if result.ok or result.status == "invalid_email":
        row.delete()
        logger.info("newsletter_signup_submitted", extra={"relay_status": result.status})
        return
    raise RetryableJobError(f"newsletter_{result.status}")


def _relay_base_url() -> str:
    return str(get("RELAY_BASE_URL") or "").strip().rstrip("/")


def _result(status: str, *, ok: bool, http_status: int) -> NewsletterSubscribeResult:
    return NewsletterSubscribeResult(
        ok=ok, status=status, message=MESSAGES[status], http_status=http_status
    )
