"""One operator-approved transactional follow-up for existing Slack requests."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from allauth.account.models import EmailAddress
from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Trim, Upper
from django.urls import reverse

from accounts.identity_resolution import IDENTITY_ELIGIBLE_STATES
from accounts.identity_values import canonical_json, sha256_text
from core.mail_context import site_name
from core.mail_required import checked_batch_context
from core.mail_templates import override_loader
from core.models import MailTemplatePublication
from core.runtime_config import get_bool_setting
from course_management.relay_campaigns import (
    RelayCampaignError,
    cancel_transient_batch,
    get_transient_batch,
    submit_transient_list,
)

from . import services
from .models import Application, Decision, LinkedInEvidence, Membership

PURPOSE = "slack-pending-reminder"


class BatchChanged(ValueError):
    """The approved snapshot no longer matches the state at enqueue."""


def request_url():
    """The signed-in Slack request page; never a vouch link or a Slack URL.

    Built as ``slack_access.invitation_delivery.issue_invite`` builds its own,
    from the site's canonical origin.
    """

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return f"{site}{reverse('slack-access:application')}"


@dataclass(frozen=True)
class Batch:
    cutoff: datetime
    public_ids: tuple[UUID, ...]
    template_version: int | None
    copy_sha256: str
    request_url: str

    @property
    def approval_digest(self):
        return sha256_text(
            canonical_json(
                {
                    "purpose": PURPOSE,
                    "cutoff": self.cutoff.astimezone(UTC).isoformat(),
                    "applications": [str(public_id) for public_id in self.public_ids],
                    "template_version": self.template_version,
                    "copy_sha256": self.copy_sha256,
                    "request_url": self.request_url,
                }
            )
        )


def candidates(cutoff):
    """The requests that still await either route, as one database read.

    A pending request, created by the cutoff, whose account is active with an
    eligible identity and a verified address, and that has nothing yet that
    could approve it: no present or banned Slack membership of its own, no
    sponsor, no vouch, approval or renewal decision, and no LinkedIn post that
    is submitted or verified. A request that is waiting for its post, or whose
    post was marked for resubmission, still awaits evidence.
    """

    verified = EmailAddress.objects.alias(folded_email=Upper("email")).filter(
        user_id=OuterRef("user_id"),
        folded_email=Upper(Trim(OuterRef("user__email"))),
        verified=True,
    )
    blocked_membership = Membership.objects.filter(user_id=OuterRef("user_id")).filter(
        Q(present=True) | Q(banned_at__isnull=False)
    )
    prior_decision = Decision.objects.filter(application_id=OuterRef("pk")).filter(
        Q(action__in=("vouch", "request_vouch_renewal")) | Q(action__startswith="approve_")
    )
    return (
        Application.objects.filter(
            state=Application.State.PENDING,
            created_at__lte=cutoff,
            user__is_active=True,
            joined_at__isnull=True,
            sponsor__isnull=True,
            approval_source="",
            approved_at__isnull=True,
        )
        .filter(
            Q(user__identity__identity_state__in=IDENTITY_ELIGIBLE_STATES)
            | Q(user__identity__isnull=True),
            Exists(verified),
            ~Exists(blocked_membership),
            ~Exists(prior_decision),
        )
        .exclude(
            linkedin_evidence__status__in=(
                LinkedInEvidence.Status.SUBMITTED,
                LinkedInEvidence.Status.VERIFIED,
            )
        )
    )


def snapshot(cutoff):
    """Read opaque application identifiers only. No addresses or links leave the query."""
    copy = override_loader(PURPOSE)
    if copy is None:
        raise BatchChanged("The reminder template is missing.")
    return Batch(
        cutoff=cutoff,
        public_ids=tuple(
            candidates(cutoff).order_by("public_id").values_list("public_id", flat=True)
        ),
        template_version=MailTemplatePublication.objects.filter(key=PURPOSE)
        .values_list("version", flat=True)
        .first(),
        copy_sha256=sha256_text(canonical_json({"copy": copy})),
        request_url=request_url(),
    )


def batch_key(batch):
    """Relay's list and idempotency key: bound to the approved batch, nothing personal."""
    return key_for_digest(batch.approval_digest)


def key_for_digest(approved_digest):
    return f"{PURPOSE}-{approved_digest[:32]}"


def relay_published_version():
    """The newest version Relay holds for the reminder template.

    The submission also pins the approved version; this check keeps the batch
    from going out while Relay already holds a newer, unapproved version.
    """

    from community_base.mail.relay import configured_client

    versions = configured_client().template_versions(PURPOSE)
    return max((row["version"] for row in versions), default=None)


def _members(batch):
    """Recheck every approved request under row locks; any change refuses the batch."""
    rows = dict(
        candidates(batch.cutoff)
        .filter(public_id__in=batch.public_ids)
        .values_list("public_id", "user_id")
    )
    members = []
    for public_id in batch.public_ids:
        user_id = rows.get(public_id)
        recipient = None if user_id is None else services.lock_pending_reminder_recipient(user_id)
        if recipient is None:
            raise BatchChanged("An approved request is no longer eligible.")
        _user, email = recipient
        members.append(
            {"source_object_key": f"application-{public_id}", "email": email, "metadata": {}}
        )
    return members


def enqueue(cutoff, approved_digest):
    """Submit the approved batch to Relay in one transient-list request.

    Under the Slack graph lock, the audience, copy, request link and published
    template version must still hash to the digest the owner approved, Relay's
    newest template version must be that version, and every request must still
    be pending with a verified identity and address, no Slack membership, no
    vouch and no submitted LinkedIn post. Any difference refuses the whole
    batch before anything reaches Relay. Relay then owns delivery, suppression,
    retries and status; this site keeps no delivery rows for the campaign, and
    a repeated submission is an idempotent replay keyed by the approved batch.
    """

    if get_bool_setting("relay.transactional_dry_run"):
        raise BatchChanged("Transactional delivery is in dry-run mode.")
    with transaction.atomic():
        services._lock()
        batch = snapshot(cutoff)
        if batch.approval_digest != approved_digest or batch.template_version is None:
            raise BatchChanged("The approved batch or published template no longer matches.")
        if not batch.public_ids:
            raise BatchChanged("The approved batch is empty.")
        if relay_published_version() != batch.template_version:
            raise BatchChanged("Relay's published template differs from the approved version.")
        members = _members(batch)
        key = batch_key(batch)
        receipt = submit_transient_list(
            list_key=key,
            name="Slack pending request follow-up",
            template_key=PURPOSE,
            idempotency_key=key,
            context=checked_batch_context(
                PURPOSE, {"request_url": batch.request_url, "site_name": site_name()}, members
            ),
            members=members,
            template_version=batch.template_version,
        )
    transient_list = receipt.get("transient_recipient_list")
    if (
        receipt.get("idempotency_key") != key
        or receipt.get("template_key") != PURPOSE
        or not isinstance(transient_list, dict)
        or transient_list.get("key") != key
        or transient_list.get("member_count") != len(members)
    ):
        raise RelayCampaignError("Relay did not acknowledge the reminder batch.")
    if receipt.get("template_version") != batch.template_version:
        raise RelayCampaignError("Relay did not confirm the approved template version.")
    return {
        "batch_key": key,
        "members": len(members),
        **{
            name: receipt[name]
            for name in (
                "created_count",
                "enqueued_count",
                "skipped_count",
                "idempotent_replay_count",
            )
            if isinstance(receipt.get(name), int)
        },
    }


#: Counts Relay reports for a batch; nothing per recipient.
READBACK_FIELDS = (
    "message_count",
    "status_counts",
    "pending_count",
    "skip_reasons",
    "template_versions",
    "cancelled_count",
    "not_cancellable_count",
)


def _batch_counts(key, response):
    counts = {name: response[name] for name in READBACK_FIELDS if name in response}
    return {"batch_key": key, **counts}


def readback(approved_digest):
    """Relay's aggregate delivery status for the approved batch."""
    key = key_for_digest(approved_digest)
    return _batch_counts(key, get_transient_batch(key))


def cancel(approved_digest):
    """Withdraw every message of the approved batch that Relay has not started sending."""
    key = key_for_digest(approved_digest)
    return _batch_counts(key, cancel_transient_batch(key))
