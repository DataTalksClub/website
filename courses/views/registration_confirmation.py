"""Double opt-in confirmation endpoints for course registrations.

- ``registration_confirm_view`` (GET ``register/confirm/<token>/``):
  marks the registration confirmed; idempotent; expired/invalid tokens
  render a page with a resend option.
- ``registration_confirmation_resend_view`` (POST): rate-limited resend.
- ``registration_confirmation_fix_email_view`` (POST): correct the
  address ("wrong email? fix it") and send a new confirmation.

Mirrors DataTalksClub/course-management-platform
``courses/views/registration_confirmation.py`` (CMP commit c2f7d87),
adapted to the website stack: sends go through the durable
``community_base.mail`` delivery (``course_management.package_mail``)
instead of CMP's Relay sync, and audit events use
``course_management.observability``.
"""

import logging

from django.db import transaction
from django.forms import EmailField
from django.forms import ValidationError as FormValidationError
from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

from core.db_router import caught_up_replica_reads
from course_management.observability import record_event
from courses.email_validation import email_domain_has_mx, suggest_email_correction
from courses.models.cohort import CourseRegistration, RegistrationCampaign
from courses.registration_confirmation import (
    confirm_registration_by_token,
    issue_confirmation_token,
    managed_registration,
    queue_confirmation_send,
    resend_allowed,
)
from courses.views.registration_form import (
    normalized_registration_email,
    registration_email_taken,
)

logger = logging.getLogger(__name__)


def _queue_confirmation_send(request, registration):
    # One durable intent in this transaction; the job sends the email after
    # the response (intake 1c6399a0).
    queue_confirmation_send(registration)


@never_cache
@require_GET
def registration_confirm_view(request, token):
    registration, outcome = confirm_registration_by_token(CourseRegistration, token)
    if registration is not None:
        record_event(
            "registration.confirmed",
            request=request,
            user=getattr(request, "user", None),
            properties={
                "campaign_slug": registration.campaign.slug,
                "registration_id": registration.id,
                "outcome": outcome,
                "path": "/register/confirm/[redacted]/",
            },
        )
        campaign = registration.campaign
    else:
        campaign = None

    context = {
        "campaigns": RegistrationCampaign.objects.filter(is_active=True),
        "registration": registration,
        "campaign": campaign,
        "outcome": outcome,
        # Read on the primary, before the standby block below: whether this
        # member can invite depends on the confirmation this click just wrote.
        **_invite_handoff(request.user, registration, outcome),
    }
    # The page reads site settings and navigation, never rows this click
    # wrote; once the standby shows the commit they come from there instead
    # of the primary (intake 8fe34533).
    with caught_up_replica_reads():
        response = render(request, "courses/registration_confirm.html", context)
    response["Referrer-Policy"] = "no-referrer"
    return response


def _invite_handoff(user, registration, outcome) -> dict:
    """The post-confirmation handoff: a link to the cohort's "Invite friends" page.

    Only for a confirmed registration that is the signed-in member's own (by
    account or address) and can invite; a confirmation link opened signed
    out, or by someone else, shows nothing personal.  Judged from the row in
    hand, so the click keeps its one registration read and writes nothing
    more (the invite code is created on the invite page, not here).
    """

    if outcome not in {"confirmed", "already_confirmed"} or registration is None:
        return {}
    if not getattr(user, "is_authenticated", False):
        return {}
    email = (user.email or "").strip().lower()
    owns = registration.user_id == user.pk or (
        bool(email) and registration.email_normalized == email
    )
    if not owns or not registration.email_confirmed:
        return {}
    campaign = registration.campaign
    if campaign.requires_approval:
        if registration.status != CourseRegistration.Status.APPROVED:
            return {}
    elif registration.status == CourseRegistration.Status.REJECTED:
        return {}
    cohort_id = registration.course_id or campaign.current_course_id
    if cohort_id is None:
        return {}
    from django.urls import reverse

    from courses.models import Cohort

    # The confirm lookup joined the campaign's cohort and family (intake
    # 59a84e14); a registration on another cohort, or a row from the locked
    # path, reads it as before.
    current_course = RegistrationCampaign.current_course.field
    cohort = (
        campaign.current_course
        if cohort_id == campaign.current_course_id and current_course.is_cached(campaign)
        else None
    )
    if cohort is None or not Cohort.course.field.is_cached(cohort):
        cohort = Cohort.objects.select_related("course").filter(pk=cohort_id).first()
    if cohort is None:
        return {}
    return {
        "invite_page_url": reverse(
            "cohort_referrals", args=[cohort.course.slug, cohort.identifier]
        ),
    }


@transaction.atomic
def registration_confirmation_resend_view(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return render(
            request,
            "courses/registration_resend_status.html",
            {
                "sent": False,
                "error": "Use the resend button to request an email.",
            },
            status=405,
        )
    token = (request.POST.get("token") or "").strip()
    registration = managed_registration(CourseRegistration, token)
    if not token and request.POST.get("email"):
        return _public_resend(request)
    if registration is None or not token:
        return render(
            request,
            "courses/registration_resend_status.html",
            {
                "sent": False,
                "error": ("That confirmation link is invalid. Please register again."),
                "registration": None,
                "campaign": None,
            },
        )
    campaign = registration.campaign
    if registration.email_confirmed:
        return render(
            request,
            "courses/registration_resend_status.html",
            {
                "sent": False,
                "already_confirmed": True,
                "registration": registration,
                "campaign": campaign,
            },
        )
    allowed, reason = resend_allowed(registration)
    if not allowed:
        return render(
            request,
            "courses/registration_resend_status.html",
            {
                "sent": False,
                "rate_limited": True,
                "reason": reason,
                "registration": registration,
                "campaign": campaign,
            },
            status=429 if reason != "already_confirmed" else 200,
        )
    issue_confirmation_token(registration)
    _queue_confirmation_send(request, registration)
    record_event(
        "registration.confirmation_resent",
        request=request,
        user=getattr(request, "user", None),
        properties={
            "campaign_slug": campaign.slug,
            "registration_id": registration.id,
        },
    )
    return render(
        request,
        "courses/registration_resend_status.html",
        {
            "sent": True,
            "registration": registration,
            "campaign": campaign,
        },
    )


def validate_fixed_confirmation_email(campaign, registration, email):
    """Returns (normalized, error_message). Empty error means valid."""
    email_field = EmailField()
    try:
        email_field.clean(email)
    except FormValidationError:
        return "", "Enter a valid email address."
    normalized = normalized_registration_email(email)
    suggestion = suggest_email_correction(normalized)
    if suggestion and suggestion.lower() != normalized:
        return "", f"Did you mean {suggestion}?"
    mx_result = email_domain_has_mx(normalized)
    if mx_result is False:
        return "", "That email domain does not accept mail. Please check the address."
    if registration_email_taken(campaign, normalized):
        if normalized != registration.email_normalized:
            return "", "That address is already registered for this course."
    return normalized, ""


@transaction.atomic
def registration_confirmation_fix_email_view(request: HttpRequest) -> HttpResponse:
    if request.method != "POST":
        return render(
            request,
            "courses/registration_fix_email_status.html",
            {
                "updated": False,
                "error": "Use the fix-email form to update.",
            },
            status=405,
        )
    token = (request.POST.get("token") or "").strip()
    new_email = (request.POST.get("email") or "").strip()
    registration = managed_registration(CourseRegistration, token)
    if registration is None or not token:
        return render(
            request,
            "courses/registration_fix_email_status.html",
            {
                "updated": False,
                "error": ("That confirmation link is invalid. Please register again."),
                "registration": None,
                "campaign": None,
            },
        )
    campaign = registration.campaign
    if registration.email_confirmed:
        return render(
            request,
            "courses/registration_fix_email_status.html",
            {
                "updated": False,
                "already_confirmed": True,
                "registration": registration,
                "campaign": campaign,
            },
        )
    allowed, reason = resend_allowed(registration)
    if not allowed:
        return render(
            request,
            "courses/registration_fix_email_status.html",
            {
                "registration": registration,
                "campaign": campaign,
                "error": (
                    "Please wait a minute before trying again."
                    if reason.startswith("cooldown")
                    else "Too many confirmation requests. Please try again after 24 hours."
                ),
            },
            status=429,
        )
    normalized, error = validate_fixed_confirmation_email(campaign, registration, new_email)
    if error:
        return render(
            request,
            "courses/registration_fix_email_status.html",
            {
                "updated": False,
                "error": error,
                "registration": registration,
                "campaign": campaign,
            },
        )
    registration.email = new_email.strip()
    registration.email_normalized = normalized
    registration.save(
        update_fields=[
            "email",
            "email_normalized",
        ]
    )
    from courses.services.cross_sell import follow_email_fix

    follow_email_fix(registration)
    issue_confirmation_token(registration)
    _queue_confirmation_send(request, registration)
    record_event(
        "registration.confirmation_email_fixed",
        request=request,
        user=getattr(request, "user", None),
        properties={
            "campaign_slug": campaign.slug,
            "registration_id": registration.id,
        },
    )
    return render(
        request,
        "courses/registration_fix_email_status.html",
        {
            "updated": True,
            "registration": registration,
            "campaign": campaign,
        },
    )


def _public_resend(request):
    """Recovery for a lost/invalid link; disclose no registration identity."""
    email = normalized_registration_email(request.POST.get("email", ""))
    campaign_slug = request.POST.get("campaign_slug", "").strip()
    registration = (
        CourseRegistration.objects.select_for_update()
        .filter(email_normalized=email, campaign__slug=campaign_slug)
        .first()
    )
    if registration is not None and resend_allowed(registration)[0]:
        issue_confirmation_token(registration)
        _queue_confirmation_send(request, registration)
    return render(
        request,
        "courses/registration_resend_status.html",
        {"recovery_requested": True},
    )
