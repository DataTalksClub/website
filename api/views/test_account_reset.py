"""Staff API for resetting allowlisted test accounts (``dtc accounts reset-test-user``)."""

from __future__ import annotations

from django.http import HttpRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt

from accounts.auth import token_required
from accounts.services.test_account_reset import TestAccountResetError, reset_test_user
from api.safety import error_response, require_staff_token
from api.utils import parse_json_body, require_methods


@csrf_exempt
@token_required
@require_methods("POST")
def reset_test_user_view(request: HttpRequest) -> JsonResponse:
    """Wipe an allowlisted test account and its related auth/test records."""

    staff_error = require_staff_token(request)
    if staff_error is not None:
        return staff_error
    data, error = parse_json_body(request)
    if error is not None:
        return error
    if not isinstance(data, dict) or set(data) != {"email"}:
        return error_response('Body must be {"email": "..."}', "invalid_request")
    try:
        result = reset_test_user(email=data.get("email"))
    except TestAccountResetError as refused:
        return error_response(str(refused), refused.code, status=refused.status)
    response = JsonResponse(result, status=200)
    response["Cache-Control"] = "private, no-store"
    return response
