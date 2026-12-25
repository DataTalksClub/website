"""``POST /api/slack/member-joined``: the authenticated Dapier join callback (#670).

Contract (JSON, UTF-8, at most ``joins.MAX_BODY_BYTES``)::

    Authorization: Bearer <management credential>
    {"workspace_id": "T…", "slack_user_id": "U…", "event_id": "Ev…",
     "event_time": 1733770000 | "1733770000", "email": "…" | null}

The credential must belong to an active *service* principal holding the explicit
``slack_access.ingest_member_joins`` permission and carry the
``slack.member_joins.ingest`` scope. ``201`` records a new join, ``200`` returns
the stored classification for a duplicate or delayed event. Errors use the
management API envelope: ``401`` authentication, ``403`` permission, ``413``
size, ``415`` media type, ``400`` schema, ``422`` workspace mismatch (nothing
recorded), ``503`` workspace not configured. Neither responses nor logs carry
the email address or any account identity.
"""

from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.http import HttpRequest, JsonResponse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.identity_values import normalize_account_email
from management_api.authentication import authenticate, mark_used
from management_api.errors import APIError, error_response, permission_denied
from management_api.json_input import parse_json_object
from management_auth.models import APIPrincipal
from management_auth.services import (
    SLACK_DIRECT_ADDITIONS_INGEST_SCOPE,
    SLACK_MEMBER_JOINS_INGEST_SCOPE,
    principal_has_permission,
)

from . import joins
from .review_requests import record_direct_addition

PERMISSION = "slack_access.ingest_member_joins"
SCOPE = SLACK_MEMBER_JOINS_INGEST_SCOPE


def _authorize(request: HttpRequest, *, scope=SCOPE, permission=PERMISSION) -> None:
    identity = authenticate(request)
    principal = identity.principal
    if (
        principal.kind != APIPrincipal.Kind.SERVICE
        or scope not in identity.credential.scopes
        or not principal_has_permission(principal, permission)
    ):
        raise permission_denied()
    mark_used(identity)


@csrf_exempt
@never_cache
@require_POST
def member_joined(request: HttpRequest) -> JsonResponse:
    try:
        _authorize(request)
        payload = parse_json_object(request, max_bytes=joins.MAX_BODY_BYTES)
        try:
            report = joins.parse_report(payload)
        except joins.InvalidJoinReport:
            raise APIError(400, "invalid_request", "The join report is invalid.") from None
        expected = getattr(settings, "SLACK_WORKSPACE_ID", "")
        if not expected:
            raise APIError(503, "workspace_unknown", "The Slack workspace is not configured.")
        if report.workspace_id != expected:
            raise APIError(422, "workspace_mismatch", "The join is for another workspace.")
        result = joins.ingest(report)
    except APIError as error:
        return error_response(request, error)
    return JsonResponse(joins.summary(result), status=201 if result.created else 200)


@csrf_exempt
@never_cache
@require_POST
def direct_addition(request: HttpRequest) -> JsonResponse:
    """Receive a completed operator step from Dapier, without sending an invite."""
    try:
        _authorize(
            request,
            scope=SLACK_DIRECT_ADDITIONS_INGEST_SCOPE,
            permission="slack_access.ingest_direct_additions",
        )
        payload = parse_json_object(request, max_bytes=joins.MAX_BODY_BYTES)
        if set(payload) != {"email", "added_at"}:
            raise APIError(400, "invalid_request", "Expected an email and addition timestamp.")
        email = normalize_account_email(payload["email"])
        try:
            if email is None or len(email) > 254:
                raise ValueError
            validate_email(email)
            raw_time = payload["added_at"]
            added_at = parse_datetime(raw_time) if isinstance(raw_time, str) else None
            if (
                added_at is None
                or timezone.is_naive(added_at)
                or added_at > timezone.now() + timedelta(minutes=5)
            ):
                raise ValueError
        except (ValidationError, ValueError, OverflowError):
            raise APIError(400, "invalid_request", "Invalid email or timestamp.") from None
        recorded = record_direct_addition(email, added_at)
    except APIError as error:
        return error_response(request, error)
    return JsonResponse({"status": "recorded" if recorded else "no_current_request"})
