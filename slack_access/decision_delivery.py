"""Queue applicant-facing mail alongside a saved moderator decision."""

from django.conf import settings
from django.urls import reverse

from course_management.package_mail import mail_idempotency_key, send_package_mail

from .models import LinkedInEvidence

PURPOSE = "slack-application-decision"

_CORRECTION_STEPS = {
    LinkedInEvidence.Issue.MISSING: (
        "Check that the link opens your published post, then submit it again."
    ),
    LinkedInEvidence.Issue.PRIVATE: "Set your post's audience to Anyone, then submit it again.",
    LinkedInEvidence.Issue.MISMATCHED: (
        "Publish from your verified profile using the template and your request code, "
        "then submit the post again."
    ),
    LinkedInEvidence.Issue.UNVERIFIED: (
        "You can submit your profile for identity verification on LinkedIn and resubmit your "
        "post once LinkedIn verifies your identity. Or use the link below to ask a "
        "DataTalks.Club Slack member to vouch for you."
    ),
}


def notify_linkedin_correction(decision, evidence):
    outcome = "Your LinkedIn post needs another look"
    details = f"{evidence.get_issue_display()}."
    request_route = "slack-access:application"
    if evidence.issue == LinkedInEvidence.Issue.UNVERIFIED:
        outcome = "We declined your Slack application through LinkedIn"
        details = "We reviewed your post. Your LinkedIn profile doesn't show identity verification."
        request_route = "slack-access:join-vouch"
    return notify_applicant(
        decision,
        outcome=outcome,
        details=details,
        next_step=_CORRECTION_STEPS.get(
            evidence.issue,
            "Follow the LinkedIn instructions on your request page, then submit the post again.",
        ),
        request_route=request_route,
    )


def notify_applicant(
    decision, *, outcome, details, next_step, request_route="slack-access:application"
):
    application = decision.application
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    return send_package_mail(
        purpose=PURPOSE,
        to=application.user.email,
        context={
            "outcome": outcome,
            "details": details,
            "next_step": next_step,
            "request_url": f"{site}{reverse(request_route)}",
        },
        idempotency_key=mail_idempotency_key(PURPOSE, str(decision.pk)),
        category="account",
        user=application.user,
    )
