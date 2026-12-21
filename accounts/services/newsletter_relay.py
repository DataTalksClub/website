"""Push the site's newsletter decisions to Relay audience ``dtc`` (site -> Relay).

Every push is made as Relay client ``dtc-newsletter`` with that client's own
key (``RELAY_NEWSLETTER_API_KEY``): Relay sends a campaign only to the
subscriptions of the client it is sent from, and the newsletter list lives
under ``dtc``/``dtc-newsletter`` (``email-audience-merge.md``, decision 8).
There is no fallback to the site's own ``dtc-website`` key: without the
newsletter key a job fails, alerts and retries until the key is configured.

``_docs/architecture/email-audience-merge.md`` ("Ownership after cutover"):
Relay owns send-time subscription truth; the site owns the consent *events*
captured on it and pushes each one as soon as it is real.  Three decisions
are pushed, all after commit, as leased, retried durable jobs:

* a confirmed newsletter consent (an account turning *active*, or a confirmed
  event registration with the box ticked) -> a contact upsert, ``subscribed``,
  exactly like a course registration (``courses.services.registration_contacts``);
* a member turning the newsletter off on the account page -> an audience-wide
  unsubscribe from ``dtc``.

A pending consent (confirmation link not clicked yet) is never pushed: consent
from an unconfirmed address is not consent (rule 4).  A "no" that is not an
explicit account-page opt-out -- an unticked onboarding box, an event
registration without consent -- is never pushed as an unsubscribe (rule 6).

Every push reads what Relay holds first -- unsubscribes, bounces, complaints
and the ``newsletter`` category -- and keeps any of them.  A member who is
already active on the site and registers without a fresh tick was not asked
again, so their push may only add course tags to a contact Relay still holds
``subscribed``; a contact Relay is missing is never recreated.

Every job re-reads the current state before calling Relay, so a retried or
late job never undoes a newer decision.  Failures are logged and alerted by
id only, never by address.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import partial

import requests
from community_base.jobs.models import JobIntent
from community_base.kernel.conf import get
from community_base.mail.relay_contacts import RelayContactsClient, RelayContactsError
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.operator_alerts import notify_operator_alert, safe_error_fields

logger = logging.getLogger(__name__)

# The newsletter's Relay scope; course registrations push their newsletter
# consent here too (registration_contacts).  Course mail is not sent from it.
RELAY_CLIENT = "dtc-newsletter"
RELAY_AUDIENCE = "dtc"
# Relay keys are per client; this one belongs to ``dtc-newsletter`` only.
API_KEY_SETTING = "RELAY_NEWSLETTER_API_KEY"
# About 20 hours of retries (backoff 5 s doubling, capped at 1 h): a missing
# or rejected key waits for the operator instead of dying within minutes.
MAX_ATTEMPTS = 30
# The merge tags website-originated consent ``consent-site``; the second tag
# names where on the site it was given.
SITE_CONSENT_TAG = "consent-site"
OPT_OUT_REASON = "account_settings"
FAILURE_EVENT = "newsletter_contacts_failed"

CONSENT_HANDLER = "accounts.newsletter_consent_contacts"
#: A consent the onboarding engine recorded (issue #670): pushed only while
#: Relay holds no opt-out, like every form-collected consent.
CHECKED_CONSENT_HANDLER = "accounts.newsletter_consent_checked_contacts"
OPT_OUT_HANDLER = "accounts.newsletter_opt_out_contacts"


def consent_tags(source: str) -> list[str]:
    detail = "-".join(source.lower().replace("_", " ").replace("-", " ").split())
    return [SITE_CONSENT_TAG, f"consent-{detail}"] if detail else [SITE_CONSENT_TAG]


def newsletter_contacts_client() -> RelayContactsClient:
    """The ``dtc-newsletter`` contacts client; an empty key raises, never falls back."""

    return RelayContactsClient(
        get("RELAY_BASE_URL"), getattr(settings, API_KEY_SETTING, ""), RELAY_CLIENT
    )


def push_consent(email: str, tags: list[str]) -> None:
    """Upsert one confirmed address as subscribed to ``dtc``.

    Relay keeps an audience-wide unsubscribe, a global unsubscribe, a bounce
    and a complaint in force at send time, so this never overrides an opt-out
    made elsewhere (rule 3).
    """

    newsletter_contacts_client().upsert_contact(
        email.strip().lower(),
        RELAY_AUDIENCE,
        status="subscribed",
        verified=True,
        email_validation={"status": "externally_validated"},
        tags=tags,
    )


# The Relay category the newsletter is sent under.  A contact that disabled
# it holds a category opt-out, and a consent push must respect it exactly
# like an unsubscribe; both preference reads ask for the category by tag.
NEWSLETTER_CATEGORY = "newsletter"
CATEGORY_OPT_OUT_REASON = "newsletter_category_opt_out"

# Opt-outs a consent push must never override, in report order.  Relay keeps
# global unsubscribes, bounces, complaints and audience unsubscribes in force
# at send time anyway, but an upsert *would* flip a ``dtc-newsletter``
# unsubscribe back to subscribed, so every push reads all six first.
OPT_OUT_REASONS = (
    "global_unsubscribe",
    "audience_unsubscribe",
    "client_unsubscribe",
    "hard_bounce",
    "complaint",
    CATEGORY_OPT_OUT_REASON,
)


def relay_opt_out_reason(email: str) -> str | None:
    """The opt-out Relay holds for this address in ``dtc``, or ``None``.

    One read of ``GET /api/contacts/preferences`` as ``dtc-newsletter``: it
    reports suppression, audience/client unsubscribes and the ``newsletter``
    category preference even for a contact with no ``dtc-newsletter``
    subscription yet.  A Relay that does not report the unsubscribe flags is
    treated as unknown (retryable), never as "no".
    """

    client = newsletter_contacts_client()
    document = client._request(
        "GET",
        "/api/contacts/preferences",
        expected={200},
        params={
            "email": email.strip().lower(),
            "audience": RELAY_AUDIENCE,
            "client": RELAY_CLIENT,
            "category_tags": NEWSLETTER_CATEGORY,
        },
    )
    return _opt_out_reason(document)


def _opt_out_reason(document: dict) -> str | None:
    flags = {key: document.get(key) for key in ("audience_unsubscribed", "client_unsubscribed")}
    reasons = document.get("suppression_reasons")
    if (
        any(not isinstance(value, bool) for value in flags.values())
        or not isinstance(reasons, list)
        or not isinstance(document.get("global_unsubscribed"), bool)
    ):
        raise RelayContactsError("relay_opt_out_state_unknown", retryable=True)
    if document["global_unsubscribed"] or "global_unsubscribed" in reasons:
        return "global_unsubscribe"
    if flags["audience_unsubscribed"]:
        return "audience_unsubscribe"
    if flags["client_unsubscribed"]:
        return "client_unsubscribe"
    if "hard_bounce" in reasons:
        return "hard_bounce"
    if "complaint" in reasons:
        return "complaint"
    if _newsletter_category_disabled(document.get("categories")):
        return CATEGORY_OPT_OUT_REASON
    return None


def _newsletter_category_disabled(categories) -> bool:
    """A held ``newsletter`` category row that Relay reports as disabled.

    A document without category rows (a brand-new contact, or an older read
    that did not ask for the category) is not an opt-out; a row whose
    ``enabled`` is not a bool is an unknown state, never a "no".
    """

    if categories is None:
        return False
    if not isinstance(categories, list):
        raise RelayContactsError("relay_opt_out_state_unknown", retryable=True)
    for row in categories:
        if not isinstance(row, dict) or not isinstance(row.get("tag"), str):
            raise RelayContactsError("relay_opt_out_state_unknown", retryable=True)
        if row["tag"] != NEWSLETTER_CATEGORY:
            continue
        enabled = row.get("enabled")
        if not isinstance(enabled, bool):
            raise RelayContactsError("relay_opt_out_state_unknown", retryable=True)
        if not enabled:
            return True
    return False


class _BatchRateLimited(RelayContactsError):
    def __init__(self, retry_after: str):
        super().__init__("relay_batch_rate_limited", retryable=True, status=429)
        # Relay documents Retry-After in seconds for this endpoint.
        self.retry_after = (
            int(retry_after) if retry_after.isascii() and retry_after.isdecimal() else 0
        )


def relay_batch_opt_out_reasons(emails: list[str]) -> list[str | None]:
    """Read an ordered batch of normalized addresses under the newsletter key."""

    from community_base.kernel.relay import RETRYABLE_HTTP_STATUSES, _json_object

    from core.relay_diagnostics import _extract_relay_error_details, record_request_failure

    batch_path = "/api/contacts/preferences/batch"
    client = newsletter_contacts_client()
    try:
        response = client.transport.request(
            "POST",
            f"{client.base_url}{batch_path}",
            headers={"Authorization": f"Bearer {client.api_key}", "Accept": "application/json"},
            json={
                "audience": RELAY_AUDIENCE,
                "client": RELAY_CLIENT,
                "emails": emails,
                "category_tags": [NEWSLETTER_CATEGORY],
            },
            timeout=client.timeout_seconds,
            allow_redirects=False,
        )
    except requests.Timeout as error:
        exc = RelayContactsError("relay_timeout", retryable=True)
        record_request_failure(
            method="POST",
            path=batch_path,
            payload=None,
            exc=exc,
            response=None,
            relay_code=None,
            fields=None,
            has_document=False,
        )
        raise exc from error
    except requests.RequestException as error:
        # This POST is read-only and can be retried after a transport failure.
        exc = RelayContactsError("relay_batch_unavailable", retryable=True)
        record_request_failure(
            method="POST",
            path=batch_path,
            payload=None,
            exc=exc,
            response=None,
            relay_code=None,
            fields=None,
            has_document=False,
        )
        raise exc from error
    try:
        status = response.status_code
        document = _json_object(response)
        if status == 429:
            rate_exc = _BatchRateLimited(response.headers.get("Retry-After", ""))
            relay_code, fields = _extract_relay_error_details(document)
            record_request_failure(
                method="POST",
                path=batch_path,
                payload=None,
                exc=rate_exc,
                response=response,
                relay_code=relay_code,
                fields=fields,
                has_document=document is not None,
            )
            raise rate_exc
        if status != 200:
            relay_code, fields = _extract_relay_error_details(document)
            retryable = (
                document is None
                or status in RETRYABLE_HTTP_STATUSES
                or (isinstance(status, int) and status >= 500)
            )
            http_exc = RelayContactsError(
                "relay_batch_http_error", status=status, retryable=retryable
            )
            record_request_failure(
                method="POST",
                path=batch_path,
                payload=None,
                exc=http_exc,
                response=response,
                relay_code=relay_code,
                fields=fields,
                has_document=document is not None,
            )
            raise http_exc
        if document is None:
            unknown_exc = RelayContactsError("relay_batch_state_unknown", retryable=True)
            record_request_failure(
                method="POST",
                path=batch_path,
                payload=None,
                exc=unknown_exc,
                response=response,
                relay_code=None,
                fields=None,
                has_document=False,
            )
            raise unknown_exc
    finally:
        response.close()

    results = document.get("results") if isinstance(document, dict) else None
    if not isinstance(results, list) or len(results) != len(emails):
        raise RelayContactsError("relay_batch_state_unknown")
    reasons = []
    for email, row in zip(emails, results, strict=True):
        if (
            not isinstance(row, dict)
            or row.get("email") != email.casefold()
            or row.get("audience") != RELAY_AUDIENCE
            or row.get("client") != RELAY_CLIENT
        ):
            raise RelayContactsError("relay_batch_state_unknown")
        categories = row.get("categories")
        if (
            not isinstance(categories, list)
            or len(categories) != 1
            or not isinstance(categories[0], dict)
            or categories[0].get("tag") != NEWSLETTER_CATEGORY
            or not isinstance(categories[0].get("enabled"), bool)
        ):
            raise RelayContactsError("relay_batch_state_unknown")
        reason = _opt_out_reason(row)
        if reason is None and row.get("suppressed") is not False:
            raise RelayContactsError("relay_batch_state_unknown")
        reasons.append(reason or (None if categories[0]["enabled"] else CATEGORY_OPT_OUT_REASON))
    return reasons


def push_consent_unless_opted_out(email: str, tags: list[str]) -> str:
    """Push a confirmed consent unless Relay holds any opt-out; return the outcome.

    Returns ``"synced"`` or the opt-out reason (one of ``OPT_OUT_REASONS``).
    """

    reason = relay_opt_out_reason(email)
    if reason is not None:
        return reason
    push_consent(email, tags)
    return "synced"


def tag_subscribed_contact(email: str, tags: list[str]) -> str:
    """Only tag an existing subscriber. A concurrent erasure must win."""
    relay = newsletter_contacts_client()
    contact = relay.contact_status(email.strip().lower(), RELAY_AUDIENCE)
    if not contact.exists:
        return "missing"
    if contact.global_unsubscribed:
        return "global_unsubscribe"
    if contact.hard_bounced:
        return "hard_bounce"
    if contact.complained:
        return "complaint"
    audience = contact.audience_subscription.get("status")
    client = contact.client_subscription.get("status")
    if audience == "unsubscribed":
        return "audience_unsubscribe"
    if client == "unsubscribed":
        return "client_unsubscribe"
    if client != "subscribed" or audience == "pending" or contact.contact_id is None:
        return "other"
    # Address upserts could recreate a contact erased after the status read.
    for tag in tags:
        relay.add_tag(contact.contact_id, RELAY_AUDIENCE, tag)
    return "synced"


def opted_out_on_site_since(user, moment) -> bool:
    """The member turned the newsletter off on the site after ``moment``.

    A later "no" from the person outranks an earlier ticked box.
    """

    if user is None or user.newsletter_subscribed or moment is None:
        return False
    changed = user.newsletter_preference_changed_at
    return changed is not None and changed > moment


def push_opt_out(email: str) -> None:
    """Unsubscribe one address from the whole ``dtc`` audience."""

    newsletter_contacts_client().unsubscribe(
        email.strip().lower(), RELAY_AUDIENCE, scope="audience", reason=OPT_OUT_REASON
    )


def report_failure(
    identifiers: Mapping[str, int | str], error: BaseException | None = None
) -> None:
    """Log the failure with its class and safe code, then alert ops (deduplicated)."""

    reason = (
        safe_error_fields(error)
        if error is not None
        else {"error_type": "none", "reason": "submission_pending"}
    )
    logger.error(FAILURE_EVENT, extra={**identifiers, **reason})
    try:
        notify_operator_alert(FAILURE_EVENT, identifiers)
    except Exception as alert_error:
        logger.error(
            "newsletter_contacts_alert_failed",
            extra={**identifiers, **safe_error_fields(alert_error)},
        )


def queue_contacts_job(
    handler: str, key: str, payload: dict, identifiers: Mapping[str, int | str]
) -> None:
    """Create the durable job; a failed enqueue never breaks the saved decision.

    When called inside an active transaction, writes the job intent in that
    same transaction (joining any active ``batch_job_intents()`` batch and
    avoiding a second ``BEGIN``/``COMMIT`` round trip).  When called outside a
    transaction (e.g. from ``transaction.on_commit``), opens its own short
    transaction.  The key makes a replay of the same decision a no-op.
    """

    from community_base.jobs.dispatch import hash_key
    from django.db import connections

    from courses.services.registration_flow import insert_job_intent_once

    check_cb = (
        partial(_check_submission, hash_key(key), identifiers)
        if get("JOBS_BACKEND") == "relay" and not get("RELAY_SUBMIT_ASYNC")
        else None
    )
    try:
        if connections["default"].in_atomic_block:
            insert_job_intent_once(
                handler, key, payload, max_attempts=MAX_ATTEMPTS, after_submit=check_cb
            )
            return
        with transaction.atomic():
            # One INSERT ... ON CONFLICT DO NOTHING instead of a read, a
            # savepoint, the INSERT and a release (intake 3ce11420); the same
            # row, key and replay answer.
            insert_job_intent_once(
                handler, key, payload, max_attempts=MAX_ATTEMPTS, after_submit=check_cb
            )
    except Exception as error:
        report_failure(identifiers, error)


def _enqueue_contacts_job(
    handler: str, key: str, payload: dict, identifiers: Mapping[str, int | str]
) -> None:
    """Enqueue in the active transaction when inside one, else after commit."""

    from django.db import connections

    if connections["default"].in_atomic_block:
        queue_contacts_job(handler, key, payload, identifiers)
        return
    transaction.on_commit(partial(queue_contacts_job, handler, key, payload, identifiers))


def _check_submission(key_hash: str, identifiers: Mapping[str, int | str]) -> None:
    try:
        if not JobIntent.objects.filter(
            key_hash=key_hash, status=JobIntent.Status.PENDING
        ).exists():
            return
    except Exception:
        pass
    report_failure(identifiers)


def _stamp(moment) -> int:
    return int(moment.timestamp() * 1_000_000)


def queue_account_consent(user) -> None:
    """After commit: push this account's newsletter consent once it is active."""

    if not user.newsletter_subscribed or user.newsletter_consented_at is None:
        return
    key = f"newsletter-consent:{user.pk}:{_stamp(user.newsletter_consented_at)}"
    _enqueue_contacts_job(
        CONSENT_HANDLER,
        key,
        {"user_id": user.pk},
        {"user_id": user.pk},
    )


def queue_account_consent_checked(user) -> None:
    """After commit: push a form-collected account consent unless Relay holds an opt-out.

    The onboarding engine's consents (an event, course or Slack signup's
    explicit newsletter box) go here, never through :func:`queue_account_consent`:
    a box ticked on a signup form must not override an unsubscribe, a bounce
    or a complaint Relay already holds (``email-audience-merge.md`` rule 3).
    """

    if not user.newsletter_subscribed or user.newsletter_consented_at is None:
        return
    key = f"newsletter-consent-checked:{user.pk}:{_stamp(user.newsletter_consented_at)}"
    _enqueue_contacts_job(
        CHECKED_CONSENT_HANDLER,
        key,
        {"user_id": user.pk},
        {"user_id": user.pk},
    )


def queue_account_opt_out(user) -> None:
    """After commit: push the member's own account-page opt-out."""

    key = f"newsletter-opt-out:{user.pk}:{_stamp(timezone.now())}"
    _enqueue_contacts_job(
        OPT_OUT_HANDLER,
        key,
        {"user_id": user.pk},
        {"user_id": user.pk},
    )


def sync_account_consent(user_id: int) -> str:
    from accounts.models import User

    user = User.objects.filter(pk=user_id).first()
    # Re-read: a later opt-out, or a consent that is no longer active, wins.
    if user is None or not user.newsletter_subscribed or not (user.email or "").strip():
        return "skipped"
    # A consent job can run long after its click (retries, a submission the
    # sweeper revives).  The delay must not make it a direct resurrection:
    # like every other push, it reads what Relay holds first -- unsubscribes,
    # bounces, complaints and the newsletter category -- and keeps them.
    outcome = push_consent_unless_opted_out(
        user.email, consent_tags(user.newsletter_consent_source or "")
    )
    logger.info("newsletter_consent_synced", extra={"user_id": user_id, "outcome": outcome})
    return outcome


def sync_account_consent_checked(user_id: int) -> str:
    """The job half of :func:`queue_account_consent_checked`; returns the outcome."""

    from accounts.models import User

    user = User.objects.filter(pk=user_id).first()
    if user is None or not user.newsletter_subscribed or not (user.email or "").strip():
        return "skipped"
    outcome = push_consent_unless_opted_out(
        user.email, consent_tags(user.newsletter_consent_source or "")
    )
    logger.info("newsletter_consent_checked", extra={"user_id": user_id, "outcome": outcome})
    return outcome


def sync_account_opt_out(user_id: int) -> str:
    from accounts.models import User

    user = User.objects.filter(pk=user_id).first()
    # A member who turned the newsletter back on and confirmed it since then
    # has the newer decision; a stale opt-out must not undo it.
    if user is None or user.newsletter_subscribed or not (user.email or "").strip():
        return "skipped"
    push_opt_out(user.email)
    logger.info("newsletter_opt_out_synced", extra={"user_id": user_id})
    return "synced"
