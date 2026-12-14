"""Persist reviewed Slack access outcomes and their delivery."""

import uuid

from django.core.exceptions import PermissionDenied
from django.db.models import Exists, OuterRef
from django.utils import timezone

from .decision_delivery import notify_applicant, notify_linkedin_correction
from .invitation_delivery import issue_invite
from .models import Application, Decision, LinkedInEvidence, Membership, RosterMember

MAX_DECLINE_REASON_LENGTH = 400
DEFAULT_DECLINE_REASON = (
    "We couldn't verify that your request meets the requirements for Slack access."
)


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


def record_approval(application, actor, *, source):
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


def approve_or_confirm(application, actor):
    if confirmed_memberships().filter(user_id=application.user_id).exists():
        return _confirm_membership(application, actor)
    require_not_joined(application)
    if application.invite_status() != "expired":
        raise PermissionDenied("This application already has an issued or used invitation.")
    record_approval(application, actor, source=_review_source(application))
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
