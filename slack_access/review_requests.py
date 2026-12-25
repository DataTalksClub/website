"""Track operator action on Slack review requests using the read-only roster client."""

import logging
from datetime import datetime
from time import monotonic

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, Subquery
from django.utils import timezone

from .models import Application, Decision, Membership
from .roster import client_from_settings, verified_identities
from .services import _lock
from .slack_api import SlackReadError

logger = logging.getLogger(__name__)
REQUEST_ACTION = "request_invite_review"
POLL_BATCH = 20
POLL_BUDGET_SECONDS = 30
# A provider-wide failure would give every remaining lookup the same result.
_STOP_POLL_CODES = {
    "account_inactive",
    "invalid_auth",
    "missing_scope",
    "not_authed",
    "token_expired",
    "token_revoked",
    "not_allowed_token_type",
    "ratelimited",
    "access_denied",
    "http_failed",
    "transport_failed",
}

# Compare with the current address so a previous address cannot hide a request.
DIRECTLY_ADDED = (
    Q(review_added_at__isnull=False)
    & Q(review_added_email__iexact=F("user__email"))
    & ~Q(review_added_email="")
)
INVITED = DIRECTLY_ADDED | (
    Q(review_invited_email__iexact=F("user__email")) & ~Q(review_invited_email="")
)


def with_latest_request(applications):
    requests = Decision.objects.filter(
        application_id=OuterRef("pk"),
        action=REQUEST_ACTION,
        created_at__gte=OuterRef("redirect_consumed_at"),
    ).order_by("-created_at", "-pk")
    return applications.annotate(
        review_requested_at=Subquery(requests.values("created_at")[:1]),
        review_invited_email=Subquery(requests.values("slack_invited_email")[:1]),
        review_added_email=Subquery(requests.values("slack_added_email")[:1]),
        review_added_at=Subquery(requests.values("slack_added_at")[:1]),
    )


def current_requests(applications):
    return with_latest_request(
        applications.filter(
            state=Application.State.APPROVED,
            joined_at__isnull=True,
            redirect_consumed_at__isnull=False,
        ).exclude(Exists(Membership.objects.filter(user_id=OuterRef("user_id"), present=True)))
    ).filter(review_requested_at__isnull=False)


@transaction.atomic
def record_direct_addition(email: str, added_at: datetime) -> bool:
    """Apply a source mark only to the current request that existed at addition time."""
    _lock()
    verified, _ = verified_identities([email])
    user_id = verified.get(email.casefold())
    if user_id is None:
        return False

    application = (
        current_requests(Application.objects.using("default"))
        .filter(user_id=user_id, user__email__iexact=email, review_requested_at__lte=added_at)
        .first()
    )
    if application is None:
        return False

    request = (
        Decision.objects.using("default")
        .filter(
            application=application,
            action=REQUEST_ACTION,
            created_at=application.review_requested_at,
        )
        .order_by("-pk")
        .first()
    )
    if request is None:
        return False
    if request.slack_added_at is None or request.slack_added_at < added_at:
        request.slack_added_at = added_at
        request.slack_added_email = email
        request.save(update_fields=["slack_added_at", "slack_added_email"])
    return True


def reconcile_pending_invitations(*, client=None):
    """Refresh the least recently checked requests before counting overdue work."""
    candidates = current_requests(Application.objects.using("default")).exclude(DIRECTLY_ADDED)
    latest = (
        Decision.objects.using("default")
        .filter(
            application_id=OuterRef("pk"),
            action=REQUEST_ACTION,
            created_at=OuterRef("review_requested_at"),
        )
        .order_by("-pk")
    )
    rows = list(
        candidates.annotate(
            review_id=Subquery(latest.values("pk")[:1]),
            review_checked_at=Subquery(latest.values("slack_invite_checked_at")[:1]),
        )
        .order_by(F("review_checked_at").asc(nulls_first=True), "review_requested_at", "pk")
        .values_list("review_id", "review_checked_at", "user_id", "user__email")[:POLL_BATCH]
    )
    if not rows:
        return
    verified, _ = verified_identities({email for _, _, _, email in rows})
    try:
        if client is None:
            client = client_from_settings()
    except SlackReadError as error:
        logger.warning("slack_review_invite_poll_failed", extra={"code": str(error)})
        return

    deadline = monotonic() + POLL_BUDGET_SECONDS
    for decision_id, checked_at, user_id, email in rows:
        if monotonic() >= deadline:
            break
        decision = Decision.objects.using("default").filter(
            pk=decision_id, slack_invite_checked_at=checked_at
        )
        try:
            invited = verified.get(email.casefold()) == user_id and client.pending_invitation(email)
        except SlackReadError as error:
            logger.warning("slack_review_invite_poll_failed", extra={"code": str(error)})
            if str(error) in _STOP_POLL_CODES:
                break
            # Rotate past an individual failure and retain its last confirmed state.
            decision.update(slack_invite_checked_at=timezone.now())
        else:
            decision.update(
                slack_invite_checked_at=timezone.now(), slack_invited_email=email if invited else ""
            )
