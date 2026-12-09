"""Operator preview and explicit test-send helpers for cohort package mail.

Builds the exact native package-mail contexts for a cohort without creating
or mutating any learner, registration, or enrollment rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from accounts.services.email_verification import registration_confirmation_url
from core.mail_context import resolve_mail_context
from course_management.mail_payloads import (
    registration_confirmation_course_context,
    registration_confirmation_urls,
)
from course_management.package_mail import (
    PURPOSE_ENROLLMENT_CONFIRMATION,
    PURPOSE_REGISTRATION_CONFIRMATION,
    cohort_display_name,
    cohort_public_url,
    mail_idempotency_key,
    send_package_mail,
)
from course_management.public_urls import public_route_url
from courses.models.cohort import Cohort, RegistrationCampaign
from courses.services.registration_flow import (
    PENDING_PURPOSE,
    REGISTERED_PURPOSE,
    _confirm_url,
    campaign_requires_approval,
)

SUPPORTED_COHORT_MAIL_PURPOSES: tuple[str, ...] = (
    PURPOSE_REGISTRATION_CONFIRMATION,
    PURPOSE_ENROLLMENT_CONFIRMATION,
    REGISTERED_PURPOSE,
    PENDING_PURPOSE,
)
PREVIEW_TOKEN = "preview-token-not-valid"
PREVIEW_RECIPIENT = "preview@example.invalid"
OPERATOR_TEST_KEY_PREFIX = "operator-test"
#: The only addresses an operator test-send may reach. A test must never be
#: able to contact a learner or an arbitrary address; widening this tuple is a
#: reviewed code change, not a request parameter.
OPERATOR_TEST_RECIPIENTS: tuple[str, ...] = ("orin@datatalks.club",)


class PackageMailPreviewError(ValueError):
    """Invalid input for a cohort package-mail preview or operator test-send."""

    def __init__(self, message: str, *, code: str = "invalid_request") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class CohortMailPreview:
    cohort_slug: str
    campaign_slug: str | None
    purpose: str
    template_key: str
    subject: str
    plain_text: str
    html: str
    context: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "cohort_slug": self.cohort_slug,
            "campaign_slug": self.campaign_slug,
            "purpose": self.purpose,
            "template_key": self.template_key,
            "subject": self.subject,
            "plain_text": self.plain_text,
            "html": self.html,
            "context": self.context,
        }


def resolve_cohort_campaign(cohort: Cohort) -> RegistrationCampaign | None:
    """Return the active campaign promoting ``cohort``, or any campaign for it."""
    active = (
        RegistrationCampaign.objects.filter(current_course=cohort, is_active=True)
        .order_by("pk")
        .first()
    )
    if active is not None:
        return active
    return RegistrationCampaign.objects.filter(current_course=cohort).order_by("pk").first()


def validate_purpose(purpose: str) -> str:
    cleaned = (purpose or "").strip()
    if cleaned not in SUPPORTED_COHORT_MAIL_PURPOSES:
        allowed = ", ".join(SUPPORTED_COHORT_MAIL_PURPOSES)
        raise PackageMailPreviewError(
            f"Unsupported purpose '{cleaned}'. Supported: {allowed}.",
            code="unsupported_purpose",
        )
    return cleaned


def validate_single_recipient(recipient: object) -> str:
    if not isinstance(recipient, str):
        raise PackageMailPreviewError(
            "recipient must be a single email address string.",
            code="invalid_recipient",
        )
    cleaned = recipient.strip().lower()
    if not cleaned or any(ch in cleaned for ch in (",", ";", " ", "\t", "\n", "\r")):
        raise PackageMailPreviewError(
            "recipient must be a single email address without separators.",
            code="invalid_recipient",
        )
    try:
        validate_email(cleaned)
    except ValidationError as exc:
        raise PackageMailPreviewError(
            "recipient must be a valid email address.",
            code="invalid_recipient",
        ) from exc
    if cleaned not in OPERATOR_TEST_RECIPIENTS:
        raise PackageMailPreviewError(
            "recipient is not an approved operator test address.",
            code="recipient_not_allowed",
        )
    return cleaned


def _registration_confirmation_context(
    cohort: Cohort,
    campaign: RegistrationCampaign | None,
) -> dict[str, Any]:
    course_context = registration_confirmation_course_context(cohort)
    if campaign is not None:
        urls = registration_confirmation_urls(campaign, cohort, token=PREVIEW_TOKEN)
        course_url = urls["course_url"] or urls["registration_url"]
        campaign_title = campaign.title
        profile_url = urls["profile_url"]
        confirmation_url = urls["confirmation_url"]
        requires_approval = campaign_requires_approval(campaign)
    else:
        course_url = cohort_public_url(cohort)
        campaign_title = cohort.title
        profile_url = public_route_url("account_settings")
        confirmation_url = registration_confirmation_url(PREVIEW_TOKEN)
        requires_approval = False
    return {
        "course_title": course_context["course_title"] or campaign_title,
        "course_url": course_url,
        "start_date": course_context["course_start_date"],
        "campaign_title": campaign_title,
        "profile_url": profile_url,
        "confirmation_url": confirmation_url,
        "verify_email_prompt": "",
        "requires_approval": requires_approval,
        "suggested_courses": "",
    }


def _enrollment_confirmation_context(cohort: Cohort) -> dict[str, Any]:
    return {
        "course_title": cohort.title,
        "cohort_name": cohort_display_name(cohort),
        "course_url": cohort_public_url(cohort),
    }


def _course_registered_context(
    cohort: Cohort,
    campaign: RegistrationCampaign | None,
) -> dict[str, Any]:
    course_context = registration_confirmation_course_context(cohort)
    if campaign is not None:
        urls = registration_confirmation_urls(campaign, cohort, token="")
        course_url = urls["course_url"] or urls["registration_url"]
        title = course_context["course_title"] or campaign.title
        requires_approval = campaign_requires_approval(campaign)
    else:
        course_url = cohort_public_url(cohort)
        title = course_context["course_title"] or cohort.title
        requires_approval = False
    return {
        "course_title": title,
        "course_url": course_url,
        "start_date": course_context["course_start_date"],
        "requires_approval": requires_approval,
    }


def _registration_pending_context(
    cohort: Cohort,
    campaign: RegistrationCampaign | None,
) -> dict[str, Any]:
    course_context = registration_confirmation_course_context(cohort)
    title = course_context["course_title"]
    if not title and campaign is not None:
        title = campaign.title
    if not title:
        title = cohort.title
    return {
        "course_title": title,
        "confirm_url": _confirm_url(PREVIEW_TOKEN),
        "start_date": course_context["course_start_date"],
        "requires_approval": campaign_requires_approval(campaign),
    }


def build_cohort_mail_context(
    cohort: Cohort,
    purpose: str,
    *,
    recipient_name: str = "",
) -> tuple[dict[str, Any], RegistrationCampaign | None]:
    """Build the native template context for ``cohort`` and ``purpose``."""
    valid_purpose = validate_purpose(purpose)
    campaign = resolve_cohort_campaign(cohort)
    if valid_purpose == PURPOSE_REGISTRATION_CONFIRMATION:
        context = _registration_confirmation_context(cohort, campaign)
    elif valid_purpose == PURPOSE_ENROLLMENT_CONFIRMATION:
        context = _enrollment_confirmation_context(cohort)
    elif valid_purpose == REGISTERED_PURPOSE:
        context = _course_registered_context(cohort, campaign)
    else:
        context = _registration_pending_context(cohort, campaign)
    cleaned_name = (recipient_name or "").strip()
    if cleaned_name:
        context["user_name"] = cleaned_name
    return context, campaign


def preview_cohort_package_mail(
    cohort: Cohort,
    purpose: str,
    *,
    recipient_name: str = "",
) -> CohortMailPreview:
    """Render ``purpose`` for ``cohort`` with zero DB writes and zero sends."""
    valid_purpose = validate_purpose(purpose)
    context, campaign = build_cohort_mail_context(
        cohort,
        valid_purpose,
        recipient_name=recipient_name,
    )
    unsaved = EmailDelivery(
        purpose=valid_purpose,
        template_key=valid_purpose,
        recipient_email=PREVIEW_RECIPIENT,
        recipient_user=None,
    )
    resolved = resolve_mail_context(delivery=unsaved, context=context)
    rendered = render_delivery(unsaved, resolved)
    campaign_slug = None
    if campaign is not None:
        campaign_slug = campaign.slug
    return CohortMailPreview(
        cohort_slug=cohort.slug,
        campaign_slug=campaign_slug,
        purpose=valid_purpose,
        template_key=valid_purpose,
        subject=rendered.subject,
        plain_text=rendered.plain_text,
        html=rendered.html,
        context=resolved,
    )


def send_operator_test_package_mail(
    cohort: Cohort,
    purpose: str,
    *,
    recipient_email: object,
    recipient_name: str = "",
) -> dict[str, Any]:
    """Send one audited operator test email to an approved address, once.

    Never creates or mutates a learner, registration or enrollment row."""
    valid_purpose = validate_purpose(purpose)
    email = validate_single_recipient(recipient_email)
    context, _ = build_cohort_mail_context(
        cohort,
        valid_purpose,
        recipient_name=recipient_name,
    )
    preview = preview_cohort_package_mail(
        cohort,
        valid_purpose,
        recipient_name=recipient_name,
    )
    # One key per cohort, purpose and recipient: a repeated call replays the
    # original delivery instead of sending a second email.
    key = mail_idempotency_key(
        OPERATOR_TEST_KEY_PREFIX,
        valid_purpose,
        cohort.slug,
        email,
    )
    delivery = send_package_mail(
        purpose=valid_purpose,
        to=email,
        context=context,
        idempotency_key=key,
        category="",
        user=None,
    )
    return {
        "cohort_slug": preview.cohort_slug,
        "campaign_slug": preview.campaign_slug,
        "purpose": preview.purpose,
        "template_key": preview.template_key,
        "recipient": email,
        "delivery_id": str(delivery.id),
        "state": delivery.state,
        "idempotency_key": delivery.idempotency_key,
        "subject": preview.subject,
        "plain_text": preview.plain_text,
        "context": preview.context,
    }
