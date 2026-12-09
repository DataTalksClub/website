"""Operator API views for cohort package-mail preview and explicit test-send."""

from __future__ import annotations

from community_base.mail.service import MailConflict, MailError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.auth import token_required
from api.safety import error_response, require_staff_token
from api.utils import parse_json_body
from course_management.package_mail import PURPOSE_REGISTRATION_CONFIRMATION
from course_management.package_mail_preview import (
    PackageMailPreviewError,
    preview_cohort_package_mail,
    send_operator_test_package_mail,
)
from courses.models.cohort import Cohort


def _optional_string(
    data: dict, key: str, default: str = ""
) -> tuple[str | None, JsonResponse | None]:
    raw = data.get(key, default)
    if raw is None:
        return default, None
    if not isinstance(raw, str):
        return None, error_response(f"{key} must be a string", "invalid_request")
    return raw, None


def _parse_preview_request(request) -> tuple[dict | None, JsonResponse | None]:
    data, error = parse_json_body(request)
    if error is not None:
        return None, error
    if not isinstance(data, dict):
        return None, error_response("Expected a JSON object", "invalid_request")
    return data, None


@csrf_exempt
@require_POST
@token_required
def course_package_mail_preview_view(request, course_slug: str):
    """Render a cohort's native package-mail template with zero DB writes."""
    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error

    data, parse_error = _parse_preview_request(request)
    if parse_error is not None or data is None:
        return parse_error

    purpose, purpose_error = _optional_string(
        data,
        "purpose",
        PURPOSE_REGISTRATION_CONFIRMATION,
    )
    if purpose_error is not None or purpose is None:
        return purpose_error

    recipient_name, name_error = _optional_string(data, "recipient_name", "")
    if name_error is not None or recipient_name is None:
        return name_error

    cohort = get_object_or_404(Cohort, slug=course_slug)
    try:
        preview = preview_cohort_package_mail(
            cohort,
            purpose,
            recipient_name=recipient_name,
        )
    except PackageMailPreviewError as exc:
        return error_response(str(exc), exc.code)
    return JsonResponse(preview.as_dict(), status=200)


@csrf_exempt
@require_POST
@token_required
def course_package_mail_test_send_view(request, course_slug: str):
    """Send one audited operator test email to an explicit single recipient."""
    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error

    data, parse_error = _parse_preview_request(request)
    if parse_error is not None or data is None:
        return parse_error

    if data.get("confirm") is not True:
        return error_response(
            "Explicit confirmation required: set confirm to true.",
            "confirmation_required",
        )

    purpose, purpose_error = _optional_string(
        data,
        "purpose",
        PURPOSE_REGISTRATION_CONFIRMATION,
    )
    if purpose_error is not None or purpose is None:
        return purpose_error

    recipient_name, name_error = _optional_string(data, "recipient_name", "")
    if name_error is not None or recipient_name is None:
        return name_error

    idempotency_key, key_error = _optional_string(data, "idempotency_key", "")
    if key_error is not None or idempotency_key is None:
        return key_error

    cohort = get_object_or_404(Cohort, slug=course_slug)
    try:
        result = send_operator_test_package_mail(
            cohort,
            purpose,
            recipient_email=data.get("recipient"),
            recipient_name=recipient_name,
            idempotency_suffix=idempotency_key,
        )
    except PackageMailPreviewError as exc:
        return error_response(str(exc), exc.code)
    except MailConflict as exc:
        return error_response(str(exc), "idempotency_conflict", status=409)
    except MailError as exc:
        return error_response(str(exc), "mail_error", status=400)
    return JsonResponse(result, status=202)
