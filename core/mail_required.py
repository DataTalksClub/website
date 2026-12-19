"""No mail leaves with a context that its template is known to refuse.

Relay validates a transactional send against the template's required context
and answers HTTP 400 ``context.<key>: required`` when a key is absent, ``None``
or an empty string; the delivery then goes dead and nobody hears.  That killed
2,003 event confirmations between 10 and 18 December 2026 (``slack_url``) and
46 re-sent course mails on 19 December (``download_title``, ``slack_url``).

The required keys are a property of ``email_templates/<purpose>.md``
(``core.mail_templates``), so the site can run the same check itself:

- ``checked_context`` is the one helper every code path that records an
  ``EmailDelivery`` passes its context through.  Under the test settings
  (``MAIL_REQUIRED_CONTEXT_STRICT``) a missing key raises
  :class:`MailContextError`, so the suite fails at the sender.  In production
  it logs ``mail_required_context_missing`` and lets the row be written: the
  row is the audit record, and raising would turn a broken mail into a broken
  registration.
- ``checked_batch_context`` is the same check for one Relay batch (the shared
  context plus each member's metadata).
- ``refuse_incomplete`` runs in the deliver job (``MAIL_CONTEXT_RESOLVER``),
  whichever path queued the delivery.  A delivery whose resolved context still
  misses a key is marked dead with ``missing_required_context`` and a
  ``core.RelayRequestFailure`` row naming the key, and no request is sent.  The
  dead-work alert (``core.dead_work``) reports it by purpose.

``core/tests/test_mail_required_context.py`` finds every sender in the source
tree and fails when one bypasses the helper.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from django.conf import settings

logger = logging.getLogger(__name__)

#: ``EmailDelivery.reason_code`` and ``RelayRequestFailure.error_code`` of a
#: delivery the site refused to send.
REASON = "missing_required_context"
#: ``RelayRequestFailure.method`` of a row the site wrote without a request.
LOCAL_METHOD = "LOCAL"
LOCAL_PATH = "mail/required-context"
JOB_ERROR = "mail_context_incomplete"
DELIVER_HANDLER = "cb_mail.deliver"


class MailContextError(RuntimeError):
    """A mail context lacks a key its template requires (test settings only)."""

    def __init__(self, purpose: str, missing: list[str]):
        self.purpose = purpose
        self.missing = list(missing)
        super().__init__(
            f"mail purpose {purpose!r} misses required context: {', '.join(missing)}. "
            "Pass the value, or list the key under optional_context in "
            f"email_templates/{purpose}.md when it may be empty."
        )


@lru_cache(maxsize=8)
def _catalog(directory: str) -> dict[str, tuple[tuple[str, ...], str]]:
    """Per purpose: the required keys and the digest of the shipped file."""

    from core.mail_templates import load_templates

    del directory  # the cache key; ``load_templates`` reads the same setting
    return {
        template.key: (template.required_context, template.source_digest())
        for template in load_templates()
    }


def _entry(purpose: str) -> tuple[tuple[str, ...], str] | None:
    directory = settings.COMMUNITY_BASE.get("MAIL_TEMPLATE_DIR")
    if not directory:
        return None  # no template source configured: nothing to judge by
    return _catalog(str(directory)).get(purpose)


def required_keys(purpose: str) -> tuple[str, ...]:
    """The keys ``purpose`` requires; empty for a purpose with no file here."""

    entry = _entry(purpose)
    return entry[0] if entry is not None else ()


def missing_required(purpose: str, context: Mapping[str, Any]) -> list[str]:
    """Required keys Relay would refuse: absent, ``None`` or an empty string.

    Mirrors Relay's ``validate_context_requirements``: ``0`` and ``False`` are
    values, so they pass.
    """

    missing = []
    for name in required_keys(purpose):
        value = context.get(name)
        if value is None or (isinstance(value, str) and value == ""):
            missing.append(name)
    return missing


def checked_context(purpose: str, context: Any) -> Any:
    """Return ``context`` as it is, after checking it against ``purpose``.

    Every path that records a delivery calls this before it writes the row.
    """

    if not isinstance(context, Mapping):
        return context  # the caller's own validation rejects it
    missing = missing_required(purpose, context)
    if not missing:
        return context
    if getattr(settings, "MAIL_REQUIRED_CONTEXT_STRICT", False):
        raise MailContextError(purpose, missing)
    logger.error(
        "mail_required_context_missing",
        extra={"mail_purpose": purpose, "missing_keys": ",".join(missing), "stage": "enqueue"},
    )
    return context


def checked_batch_context(purpose: str, context: Any, members: Any) -> Any:
    """``checked_context`` for one Relay batch; returns the shared ``context``.

    A batch member renders the shared context plus its own ``metadata``.  A
    batch with a missing key is reported once, not once per member.  In
    production the batch is still submitted: Relay's answer for a batch is the
    caller's to handle, and a wrong local refusal would stop a whole reminder.
    """

    if not isinstance(context, Mapping):
        return context
    missing: set[str] = set()
    for member in members or ():
        metadata = member.get("metadata") if isinstance(member, Mapping) else None
        merged = {**context, **metadata} if isinstance(metadata, Mapping) else context
        missing.update(missing_required(purpose, merged))
    if not missing:
        return context
    names = sorted(missing)
    if getattr(settings, "MAIL_REQUIRED_CONTEXT_STRICT", False):
        raise MailContextError(purpose, names)
    logger.error(
        "mail_required_context_missing",
        extra={"mail_purpose": purpose, "missing_keys": ",".join(names), "stage": "batch"},
    )
    return context


def _pins_shipped_file(delivery: Any, digest: str) -> bool:
    """Whether the delivery renders the version that carries the shipped file.

    A delivery queued before a release that added a required key still pins
    the older version, and a version edited with the Relay CLI may require
    less: Relay accepts both, so neither is judged by the file.
    """

    from core.models import MailTemplatePublication

    row = (
        MailTemplatePublication.objects.filter(key=delivery.purpose)
        .values_list("source_version", "source_digest")
        .first()
    )
    return row is not None and row[1] == digest and row[0] == delivery.template_version


def _in_own_deliver_job(delivery: Any) -> bool:
    """Whether the running durable job is ``cb_mail.deliver`` for this delivery.

    The context resolver also runs for a preview, the canary and each member
    of a batch; none of those is a single send this module may stop.
    """

    from community_base.jobs.models import JobIntent
    from community_base.kernel.context import current_context

    job_id = current_context().job_id
    if not job_id:
        return False
    row = JobIntent.objects.filter(pk=job_id).values_list("handler", "payload").first()
    if row is None or row[0] != DELIVER_HANDLER or not isinstance(row[1], dict):
        return False
    return row[1].get("delivery_id") == str(delivery.pk)


def refuse_incomplete(delivery: Any, context: Mapping[str, Any]) -> None:
    """Stop a delivery whose resolved context Relay is known to refuse.

    Marks it dead, keeps the reason where the dead-work alert reads it and
    raises ``PermanentJobError`` so the job is not retried.  Returns silently
    for a complete context, and reads the database only for an incomplete one.
    """

    entry = _entry(delivery.purpose)
    if entry is None:
        return
    missing = missing_required(delivery.purpose, context)
    if not missing:
        return
    if not _in_own_deliver_job(delivery) or not _pins_shipped_file(delivery, entry[1]):
        return

    from community_base.jobs.runner import PermanentJobError
    from community_base.mail.models import EmailDelivery
    from django.db import transaction
    from django.utils import timezone

    from core.models import RelayRequestFailure

    detail = "; ".join(f"context.{name}=required" for name in missing)[:300]
    logger.error(
        "mail_required_context_missing",
        extra={
            "mail_purpose": delivery.purpose,
            "missing_keys": ",".join(missing),
            "stage": "deliver",
            "delivery_id": str(delivery.pk),
        },
    )
    with transaction.atomic():
        EmailDelivery.objects.filter(pk=delivery.pk).update(
            state=EmailDelivery.State.DEAD, reason_code=REASON, updated_at=timezone.now()
        )
        RelayRequestFailure.objects.create(
            method=LOCAL_METHOD,
            path=LOCAL_PATH,
            status=None,
            error_code=REASON,
            relay_code="",
            detail=detail,
            idempotency_key=delivery.idempotency_key[:200],
        )
    raise PermanentJobError(JOB_ERROR)
