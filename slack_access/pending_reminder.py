"""One operator-approved transactional follow-up for existing Slack requests."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q
from django.db.models.functions import Trim, Upper
from django.urls import reverse

from accounts.identity_resolution import IDENTITY_ELIGIBLE_STATES
from accounts.identity_values import canonical_json, sha256_text
from core.mail_templates import override_loader
from core.models import MailTemplatePublication
from course_management.package_mail import mail_idempotency_key, send_package_mail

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


def delivery_key(public_id):
    return mail_idempotency_key(PURPOSE, str(public_id))


@transaction.atomic
def queue_one(batch, public_id):
    # Keep the graph lock for one application so a batch cannot stall other
    # Slack requests while the mail and durable job rows are inserted.
    services._lock()
    key = delivery_key(public_id)
    if EmailDelivery.objects.filter(idempotency_key=key).exists():
        return "already_recorded"

    user_id = (
        candidates(batch.cutoff)
        .filter(public_id=public_id)
        .values_list("user_id", flat=True)
        .first()
    )
    if user_id is None:
        return "no_longer_eligible"
    recipient = services.lock_pending_reminder_recipient(user_id)
    if recipient is None:
        return "no_longer_eligible"
    user, email = recipient
    delivery = send_package_mail(
        purpose=PURPOSE,
        to=email,
        context={"request_url": batch.request_url},
        idempotency_key=key,
        category="account",
        user=user,
    )
    if delivery.template_version != batch.template_version:
        raise BatchChanged("The queued template version differs from the approved version.")
    if delivery.reason_code == "transactional_dry_run":
        raise BatchChanged("Transactional delivery is in dry-run mode.")
    return "recorded"


def enqueue(cutoff, approved_digest):
    """Only queue from the approved snapshot, rechecking each request.

    The audience, copy and published template version must still hash to the
    digest the owner approved; anything else refuses the whole batch. Each
    request is then checked again inside its own transaction under the Slack
    graph lock, right before its delivery is recorded, so a request that
    changes while the batch runs is skipped and recorded as such.
    """

    batch = snapshot(cutoff)
    if batch.approval_digest != approved_digest or batch.template_version is None:
        raise BatchChanged("The approved batch or published template no longer matches.")
    counts = {"recorded": 0, "already_recorded": 0, "no_longer_eligible": 0}
    for public_id in batch.public_ids:
        counts[queue_one(batch, public_id)] += 1
    return counts


def readback():
    """The campaign's recorded deliveries as counts per state; nothing per recipient."""

    rows = (
        EmailDelivery.objects.filter(purpose=PURPOSE)
        .values("state", "reason_code")
        .annotate(count=Count("id"))
        .order_by("state", "reason_code")
    )
    return {
        "deliveries": sum(row["count"] for row in rows),
        "states": {f"{row['state']}:{row['reason_code'] or '-'}": row["count"] for row in rows},
    }
