"""Persist reviewed Slack access outcomes and their delivery."""

import uuid
from contextlib import contextmanager
from contextvars import ContextVar

from allauth.account.models import EmailAddress
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef
from django.utils import timezone

from accounts.studio_authorization import has_explicit_permission
from management_auth.constants import SLACK_STAFF_APPROVAL_PERMISSION

from .decision_delivery import notify_applicant, notify_linkedin_correction
from .invitation_delivery import issue_invite
from .models import Application, Decision, LinkedInEvidence, Membership, RosterMember

MAX_DECLINE_REASON_LENGTH = 400
DEFAULT_DECLINE_REASON = (
    "We couldn't verify that your request meets the requirements for Slack access."
)
_staff_delegation_allowed: ContextVar[bool] = ContextVar("staff_delegation_allowed", default=True)


def confirmed_memberships():
    return Membership.objects.filter(present=True, banned_at__isnull=True).filter(
        ~Exists(
            RosterMember.objects.filter(
                membership_id=OuterRef("pk"),
                slack_state=RosterMember.SlackState.DEACTIVATED,
            )
        )
    )


def review_queue_context(result, *, preloaded=None):
    from .request_details import review_profiles

    rows = result["applications"]
    if preloaded is not None:
        info = preloaded["profiles"]
        confirmed_user_ids = preloaded["confirmed_user_ids"]
    else:
        # One batched read for the whole queue: the name, company, bio and links
        # all come from the same per-user info, so a 50-row page costs two
        # statements, not two per row batch (profile_links re-reads the same
        # rows when called separately).
        info = review_profiles([row["user_id"] for row in rows])
        members = confirmed_memberships().filter(user_id__in=[row["user_id"] for row in rows])
        confirmed_user_ids = set(members.values_list("user_id", flat=True))
    # The profile step's bio, name, company and links (intake 2955fb98) beside
    # the LinkedIn evidence the queue shows; the removed columns are never read.
    applications = [
        {
            **row,
            "bio": info.get(row["user_id"], {}).get("bio", ""),
            "name": info.get(row["user_id"], {}).get("name", ""),
            "company": info.get(row["user_id"], {}).get("company", ""),
            "profile_links": info.get(row["user_id"], {}).get("links", []),
        }
        for row in rows
    ]
    return {
        "applications": applications,
        "confirmed_user_ids": confirmed_user_ids,
        "decline_reason_max_length": MAX_DECLINE_REASON_LENGTH,
        "next_after": result["next_after"],
        "idempotency_key": uuid.uuid4(),
    }


def require_not_joined(application):
    if (
        application.joined_at
        or Membership.objects.filter(user_id=application.user_id, present=True).exists()
    ):
        raise PermissionDenied("This applicant has already joined Slack.")


class StaffApprovalDenied(PermissionDenied):
    code = "staff_approval_permission_required"
    message = "Staff approval requires an authorized approver signed in directly."

    def __init__(self, application, actor_id):
        super().__init__(self.message)
        self.application_id = application.pk
        self.actor_id = actor_id


@contextmanager
def audit_staff_approval_denial():
    """Record the refusal after the enclosed review transaction rolls back."""

    try:
        yield
    except StaffApprovalDenied as error:
        Decision.objects.create(
            application_id=error.application_id,
            actor_id=error.actor_id,
            action="deny_approve_staff",
        )
        raise


def is_staff_approver(user_id):
    owner_email = settings.SLACK_STAFF_APPROVER_EMAIL
    return bool(
        owner_email
        and user_id is not None
        and EmailAddress.objects.filter(
            user_id=user_id,
            user__is_staff=True,
            user__is_active=True,
            email__iexact=owner_email,
            verified=True,
        ).exists()
    )


def can_approve_on_staff_grounds(user):
    if user is None or not user.is_active or not user.is_staff:
        return False
    return is_staff_approver(user.pk) or (
        _staff_delegation_allowed.get()
        and has_explicit_permission(user, SLACK_STAFF_APPROVAL_PERMISSION)
        and EmailAddress.objects.filter(user=user, verified=True).exists()
    )


@contextmanager
def require_staff_approval_scope(has_scope):
    setting = _staff_delegation_allowed.set(has_scope)
    try:
        yield
    finally:
        _staff_delegation_allowed.reset(setting)


def record_approval(application, actor, *, source, impersonator_id=None):
    actor_id = actor.pk if actor is not None else None
    if source == "staff" and (
        impersonator_id is not None or not can_approve_on_staff_grounds(actor)
    ):
        raise StaffApprovalDenied(application, impersonator_id or actor_id)
    application.state = Application.State.APPROVED
    application.vouch_key = None
    application.approval_source = source
    application.approved_by = actor
    application.approved_at = timezone.now()
    application.save()
    Decision.objects.create(application=application, actor=actor, action=f"approve_{source}")


def _confirm_membership(application, actor):
    application.state = Application.State.JOINED
    application.vouch_key = None
    application.joined_at = application.joined_at or timezone.now()
    application.redirect_digest = ""
    application.save(update_fields=["state", "joined_at", "redirect_digest", "vouch_key"])
    decision = Decision.objects.create(
        application=application, actor=actor, action="confirm_joined"
    )
    notify_applicant(
        decision,
        outcome="Joined Slack",
        details="We confirmed that you are already a member of DataTalks.Club Slack.",
        next_step="Open Slack and switch to the DataTalks.Club workspace.",
    )
    return application


def _review_source(application):
    if application.sponsor_id:
        if not confirmed_memberships().filter(pk=application.sponsor_id).exists():
            raise PermissionDenied("Sponsor access has been revoked.")
        if application.awaiting_manual_renewal:
            return Application.VOUCH_RENEWAL
        return "staff"
    if LinkedInEvidence.objects.filter(
        application=application, status=LinkedInEvidence.Status.VERIFIED
    ).exists():
        return "linkedin"
    raise PermissionDenied("A member vouch or verified LinkedIn evidence is required.")


def approve_or_confirm(application, actor, *, impersonator_id=None):
    if confirmed_memberships().filter(user_id=application.user_id).exists():
        return _confirm_membership(application, actor)
    require_not_joined(application)
    if application.invite_status() != "expired":
        raise PermissionDenied("This application already has an issued or used invitation.")
    record_approval(
        application, actor, source=_review_source(application), impersonator_id=impersonator_id
    )
    issue_invite(application)
    return application


def decline(application, actor, *, reason):
    if not isinstance(reason, str) or len(reason) > MAX_DECLINE_REASON_LENGTH:
        raise ValueError(f"Use at most {MAX_DECLINE_REASON_LENGTH} characters for the reason.")
    application.state = Application.State.REJECTED
    application.vouch_key = None
    application.redirect_digest = ""
    application.save(update_fields=["state", "redirect_digest", "vouch_key"])
    decision = Decision.objects.create(application=application, actor=actor, action="reject")
    notify_applicant(
        decision,
        outcome="Declined",
        details=reason.strip() or DEFAULT_DECLINE_REASON,
        next_step="If you have questions, contact the community team from your Slack request page.",
    )
    return application


def save_linkedin_review(application, evidence, actor, *, outcome, send_correction):
    evidence.reviewed_by = actor
    evidence.reviewed_at = timezone.now()
    evidence.save(update_fields=["status", "issue", "reviewed_by", "reviewed_at"])
    decision = Decision.objects.create(
        application=application, actor=actor, action=f"linkedin_{outcome}"
    )
    if send_correction:
        notify_linkedin_correction(decision, evidence)
    return evidence
