"""Mint and record the account-bound DTC Slack invitation."""

import hashlib
import secrets
from datetime import UTC

from django.conf import settings
from django.urls import reverse
from django.utils import timezone

from .models import Application


def invite_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def mint_invite(application):
    token = secrets.token_urlsafe(32)
    application.redirect_digest = invite_digest(token)
    application.redirect_issued_at = timezone.now()
    application.save(update_fields=["redirect_digest", "redirect_issued_at"])
    return token


def issue_invite(application, *, delivery=None):
    """Record the delivery in the approval transaction.

    ``delivery`` names the mail's idempotency slot; an operator recovery passes
    its own so the one-per-approval slot never swallows the fresh invite.
    """
    from course_management.package_mail import (
        PURPOSE_SLACK_ACCESS,
        mail_idempotency_key,
        send_package_mail,
    )

    token = mint_invite(application)
    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    expires_at = application.invite_expires_at.astimezone(UTC)
    if delivery is None:
        delivery = "approval"
        if application.approval_source == Application.VOUCH_RENEWAL:
            delivery = Application.VOUCH_RENEWAL
    return send_package_mail(
        purpose=PURPOSE_SLACK_ACCESS,
        to=application.user.email,
        context={
            "invite_url": f"{site}{reverse('slack-access:redeem', args=[token])}",
            "request_url": f"{site}{reverse('slack-access:application')}",
            "expires_at": f"{expires_at.day} {expires_at:%B %Y, %H:%M} UTC",
        },
        idempotency_key=mail_idempotency_key(
            PURPOSE_SLACK_ACCESS, delivery, str(application.public_id)
        ),
        category="account",
        user=application.user,
    )
