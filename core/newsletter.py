"""Newsletter signup service wired to Relay's public list subscribe endpoint.

``POST /newsletter`` validates and queues (:func:`queue_newsletter_subscription`);
the worker makes the Relay call (:func:`run_newsletter_subscription`), so the
request thread makes no outbound HTTP.

Exactly once: one pending row per address, and only the newest job queued for
a row may submit it (``dispatch`` in the payload).  The worker holds the row
locked for the Relay call and deletes it in the same transaction, so a
re-queue cannot slip in while a call is in flight.  What remains -- the worker
dying after Relay answered but before the delete commits -- repeats the call,
and Relay's subscribe is idempotent per address: a repeat answers
``already_subscribed`` and sends nothing.

Visible result: the POST answers with the optimistic "subscribed" message and
a signed status token; the worker leaves Relay's actual outcome in the cache
under that token and the page asks ``POST /newsletter/status`` for it, so
``already_subscribed`` and ``not_resubscribed`` still reach the visitor.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import requests
from community_base.jobs.dispatch import dispatch_after_commit
from community_base.jobs.registry import JobContext, JobPayload, register_handler
from community_base.jobs.runner import PermanentJobError, RetryableJobError
from community_base.kernel.conf import get
from community_base.mail.relay import RequestsTransport
from django.core import signing
from django.core.cache import cache
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import validate_email
from django.db import IntegrityError, transaction
from django.utils import timezone

if TYPE_CHECKING:
    from core.models import PendingNewsletterSignup

from core.newsletter_attribution import attributed_page, placement_tag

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
# How long the worker's Relay outcome stays readable by the page that asked.
NEWSLETTER_OUTCOME_SECONDS = 15 * 60
NEWSLETTER_STATUS_SALT = "core.newsletter.status"

MESSAGES: dict[str, str] = {
    "subscribed": ("You're in! You're subscribed to the weekly DataTalks.Club newsletter."),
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
    #: Signed name of the queued signup; the page reads Relay's outcome with it.
    status_token: str = ""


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
    tag: str = "",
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

    tag = placement_tag(tag)
    safe_page = attributed_page(page.strip(), tag)[:MAX_PAGE_URL_LENGTH]
    try:
        signup = _queue_pending_signup(normalized_email, safe_page, tag)
    except IntegrityError:
        # A concurrent submit for the same address created the row first;
        # its job covers this one.
        logger.info("newsletter_signup_already_pending")
        signup = _pending_signup_key(normalized_email)
    result = _result("subscribed", ok=True, http_status=200)
    if signup is None:
        return result
    return NewsletterSubscribeResult(
        ok=result.ok,
        status=result.status,
        message=result.message,
        http_status=result.http_status,
        status_token=signing.dumps(list(signup), salt=NEWSLETTER_STATUS_SALT),
    )


def _pending_signup_key(normalized_email: str) -> tuple[int, int] | None:
    from core.models import PendingNewsletterSignup

    return (
        PendingNewsletterSignup.objects.filter(normalized_email=normalized_email)
        .values_list("pk", "dispatches")
        .first()
    )


def _queue_pending_signup(normalized_email: str, page: str, tag: str) -> tuple[int, int] | None:
    """Store or re-queue the address; the ``(row id, dispatch)`` whose job covers it."""

    from core.models import PendingNewsletterSignup

    now = timezone.now()
    # Optimistic INSERT skips the redundant pre-insert SELECT on the common
    # new-signup path; the unique ``normalized_email`` constraint routes
    # duplicates and stale re-queues into the fallback branch below.
    try:
        with transaction.atomic():
            row = PendingNewsletterSignup.objects.create(
                normalized_email=normalized_email, page=page, placement_tag=tag, queued_at=now
            )
            dispatch_after_commit(
                NEWSLETTER_SUBSCRIBE_HANDLER,
                f"newsletter-signup:{row.pk}:{row.dispatches}",
                {"signup_id": row.pk, "dispatch": row.dispatches},
                available_at=now + NEWSLETTER_JOB_DELAY,
            )
            return row.pk, row.dispatches
    except IntegrityError:
        pass

    existing = PendingNewsletterSignup.objects.filter(normalized_email=normalized_email).first()
    if existing is None:
        return None
    if existing.queued_at > now - NEWSLETTER_REQUEUE_AFTER:
        return existing.pk, existing.dispatches

    # Conditional on the count read above, so of two concurrent re-queues only
    # one moves the row and queues a job.  A worker submitting the row holds it
    # locked, so this waits for it and then finds the row gone (submitted) or
    # unchanged.
    with transaction.atomic():
        moved = PendingNewsletterSignup.objects.filter(
            pk=existing.pk, dispatches=existing.dispatches
        ).update(dispatches=existing.dispatches + 1, queued_at=now)
        if not moved:
            return None
        next_dispatch = existing.dispatches + 1
        dispatch_after_commit(
            NEWSLETTER_SUBSCRIBE_HANDLER,
            f"newsletter-signup:{existing.pk}:{next_dispatch}",
            {"signup_id": existing.pk, "dispatch": next_dispatch},
            available_at=now + NEWSLETTER_JOB_DELAY,
        )
        return existing.pk, next_dispatch


def _outcome_key(signup_id: int, dispatch: int) -> str:
    return f"newsletter-outcome:{signup_id}:{dispatch}"


def newsletter_outcome(token: str) -> NewsletterSubscribeResult | None:
    """Relay's outcome for a signed status token, or ``None`` while it is pending.

    Reads only the cache: no database statement and no outbound call.  An
    unknown or expired token reads as pending; the page then keeps the
    message it already shows.
    """

    try:
        signup_id, dispatch = signing.loads(
            token, salt=NEWSLETTER_STATUS_SALT, max_age=NEWSLETTER_OUTCOME_SECONDS
        )
    except (signing.BadSignature, TypeError, ValueError):
        return None
    try:
        status = cache.get(_outcome_key(int(signup_id), int(dispatch)))
    except Exception:
        logger.warning("newsletter_outcome_unreadable", exc_info=True)
        return None
    if not isinstance(status, str) or status not in MESSAGES:
        return None
    ok = status in {"subscribed", "already_subscribed"}
    return _result(status, ok=ok, http_status=200)


@register_handler(NEWSLETTER_SUBSCRIBE_HANDLER)
def run_newsletter_subscription(context: JobContext, payload: JobPayload) -> None:
    """Worker: submit one pending signup to Relay, then forget the address."""

    del context
    from core.models import PendingNewsletterSignup

    signup_id = payload.get("signup_id")
    if not isinstance(signup_id, int) or isinstance(signup_id, bool):
        raise PermanentJobError("newsletter_invalid_payload")
    dispatch = payload.get("dispatch")
    with transaction.atomic():
        # Locked for the Relay call: a re-queue for the address waits, then
        # finds the row deleted.  Jobs queued before ``dispatch`` existed
        # carry none and own their row.
        row = PendingNewsletterSignup.objects.select_for_update().filter(pk=signup_id).first()
        if row is None:
            return  # Already submitted by an earlier run of this job.
        if dispatch is not None and dispatch != row.dispatches:
            return  # A newer job owns this signup now.
        if not row.needs_placement_tag:
            result = subscribe_to_newsletter(row.normalized_email, page=row.page)
            if not result.ok and result.status != "invalid_email":
                raise RetryableJobError(f"newsletter_{result.status}")
            if row.placement_tag and result.status == "subscribed":
                # Keep the new-subscription outcome across retries of the authenticated tag call.
                row.needs_placement_tag = True
                row.save(update_fields=["needs_placement_tag"])
            else:
                _finish_signup(row, result.status)
                return

    from community_base.mail.relay_contacts import RelayContactsError

    from accounts.services.newsletter_relay import tag_subscribed_contact

    with transaction.atomic():
        row = PendingNewsletterSignup.objects.select_for_update().filter(pk=signup_id).first()
        if row is None or (dispatch is not None and dispatch != row.dispatches):
            return
        try:
            tag_outcome = tag_subscribed_contact(row.normalized_email, [row.placement_tag])
        except (RelayContactsError, ImproperlyConfigured) as exc:
            raise RetryableJobError("newsletter_placement_tag_failed") from exc
        if tag_outcome == "other":
            raise RetryableJobError("newsletter_placement_subscription_not_ready")
        if tag_outcome != "synced":
            logger.info("newsletter_placement_tag_skipped", extra={"outcome": tag_outcome})
        _finish_signup(row, "subscribed")


def _finish_signup(row: PendingNewsletterSignup, status: str) -> None:
    outcome_key = _outcome_key(row.pk, row.dispatches)
    row.delete()
    transaction.on_commit(lambda: _remember_outcome(outcome_key, status))
    logger.info("newsletter_signup_submitted", extra={"relay_status": status})


def _remember_outcome(key: str, status: str) -> None:
    try:
        cache.set(key, status, NEWSLETTER_OUTCOME_SECONDS)
    except Exception:
        # The subscription itself is done; the page just keeps its message.
        logger.warning("newsletter_outcome_not_cached", exc_info=True)


def _relay_base_url() -> str:
    return str(get("RELAY_BASE_URL") or "").strip().rstrip("/")


def _result(status: str, *, ok: bool, http_status: int) -> NewsletterSubscribeResult:
    return NewsletterSubscribeResult(
        ok=ok, status=status, message=MESSAGES[status], http_status=http_status
    )


def newsletter_signup_form(*, input_id: str, email: str = "", tag: str = ""):
    """The newsletter signup for ``forms/_signup_form.html``: one ``email`` field.

    Rendering only: ``core/newsletter_signup.js`` posts it to ``/newsletter``.
    """

    from django import forms

    class NewsletterSignupForm(forms.Form):
        email = forms.EmailField(
            label="Email",
            widget=forms.EmailInput(
                attrs={
                    "class": "form-control",
                    "autocomplete": "email",
                    "id": input_id,
                    "placeholder": "you@example.com",
                }
            ),
        )

    form = NewsletterSignupForm(initial={"email": email, "placement_tag": tag})
    if tag:
        form.fields["placement_tag"] = forms.CharField(
            widget=forms.HiddenInput(attrs={"id": f"{input_id}-placement"})
        )
    return form
