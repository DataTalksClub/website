"""Approve a Slack request through a join code: the applicant's side of the route.

One transaction, entered under the graph lock, with the same checks and order
as every other approval: a verified, active, unbanned, identity-eligible
account that is not already in Slack. The authoritative read of the request
(and, for an existing one, the trusted-roster membership check) happens under
that lock, so a decision that commits while this one waits -- a ban, a staff
review, the Slack join itself -- is seen before anything is written, and a
current member is never approved. The code adds two things of its own: it
must be usable now, and it must have a seat. When the submitter had to tick
the community rules (``accept_rules``), the acknowledgement is recorded in the
same transaction, so it persists only with a successful submission.
"""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from . import join_codes, rules, services
from .existing_member import current_member
from .invitation_delivery import issue_invite, mint_invite
from .join_codes import JoinCodeUnavailable
from .models import Application, Decision, SlackJoinCode

DECLINED_MESSAGE = (
    "Your Slack request was declined, so a code cannot admit you. "
    "Contact the community team for help."
)


def join_with_code(user, *, code, accept_rules=False):
    """Approve ``user``'s request with ``code`` and issue its invitation; return the request.

    A pending request (fresh, or waiting for a vouch or a review) is approved
    on the spot; an approved one is left alone, except that a lapsed invitation
    is replaced. Every refusal is a ``PermissionDenied`` (the account) or a
    ``JoinCodeUnavailable`` (the code), raised before anything is committed.
    """
    normalized = join_codes.normalize_join_code(code)
    if not normalized:
        raise JoinCodeUnavailable("unknown")
    code_row = join_codes.usable_join_code(normalized)
    return join_with_code_row(user, code_row, accept_rules=accept_rules)


def join_with_code_digest(user, *, digest, accept_rules=False):
    """The same approval, resolved from the stored digest of a code typed earlier.

    The code-first join keeps only the digest while the person signs in,
    creates an account or verifies the address; this entry completes it without
    the code ever returning. The lookup and ``require_usable`` revalidate the
    code's window and revocation at completion time, and the shared core below
    re-checks the account and the seat under the graph lock, so nothing that
    changed since the submit is missed.
    """
    row = SlackJoinCode.objects.filter(digest=digest).first()
    if row is None:
        raise JoinCodeUnavailable("unknown")
    join_codes.require_usable(row)
    return join_with_code_row(user, row, accept_rules=accept_rules)


@transaction.atomic
def join_with_code_row(user, join_code, *, accept_rules=False):
    """The one approval transaction, entered with the code row already resolved."""
    services._lock()
    standing = services._verified_unbanned(user, include_trusted_membership=True)
    application = (
        Application.objects.select_for_update().filter(user=user).first()
        if standing["has_application"]
        else None
    )
    if application is None:
        # No request yet: ``apply_in_transaction`` owns the creation and its
        # own checks; the graph lock it waits on is the one this transaction
        # already holds.
        application, _created = services.apply_in_transaction(user)
    elif standing["trusted_member"] or (
        standing["present_member"] and current_member(user) is not None
    ):
        raise services.AlreadyInSlack("You are already in DataTalks.Club Slack.")
    if accept_rules:
        rules.record_acknowledgement(user)
    if application.state == Application.State.PENDING:
        return _approve(application, join_code)
    if application.state == Application.State.APPROVED:
        return _renew(application, join_code)
    if application.state == Application.State.JOINED:
        raise services.AlreadyInSlack("You are already in DataTalks.Club Slack.")
    raise PermissionDenied(DECLINED_MESSAGE)


def _approve(application, join_code):
    """Record the approval through ``join_code``, its seat, its invite and its one email."""
    join_codes.reserve_seat(join_code, application)
    application.state = Application.State.APPROVED
    application.vouch_key = None
    application.approval_source = Application.JOIN_CODE
    application.approved_by = join_code.created_by
    application.approved_at = timezone.now()
    application.join_code = join_code
    application.save(
        update_fields=[
            "state",
            "vouch_key",
            "approval_source",
            "approved_by",
            "approved_at",
            "join_code",
        ]
    )
    Decision.objects.create(
        application=application, actor=join_code.created_by, action="approve_join_code"
    )
    # One email per (request, code): a second code approving the same request
    # later has its own slot, the same code never approves it twice.
    issue_invite(application, delivery=f"join_code_{join_code.pk}")
    return application


def _renew(application, join_code):
    """An approved request: nothing new while its invite stands; a lapsed one is replaced."""
    if application.invite_status() != "expired":
        return application
    if application.join_code_id != join_code.pk:
        # Another code authorizes the request anew: a new approval, a new email.
        return _approve(application, join_code)
    # The same code, entered again: hold a seat again (the lapsed invite gave
    # it back), mint a fresh invite, and send no second email, exactly like the
    # request page's own "Get a new invitation".
    join_codes.reserve_seat(join_code, application)
    mint_invite(application)
    Decision.objects.create(
        application=application, actor=application.user, action="join_code_reissue"
    )
    return application
