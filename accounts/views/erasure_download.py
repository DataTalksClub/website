"""Public privacy export landing and token-authenticated POST actions."""

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_safe

from accounts.services.erasure_download import FILENAME, recipient_action


def _private(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "private, no-store"
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    response["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; manifest-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    return response


@require_safe
def landing(request: HttpRequest) -> HttpResponse:
    request.private_response_required = True  # type: ignore[attr-defined]
    return _private(render(request, "privacy/erasure_download.html", {"landing": True}))


# The only credential is supplied in the POST body. These actions read no cookie
# authority and impose no account or session requirement.
@csrf_exempt
@sensitive_post_parameters()
@sensitive_variables("result")
def action(request: HttpRequest, operation: str) -> HttpResponse:
    request.private_response_required = True  # type: ignore[attr-defined]
    if request.method != "POST":
        return _private(HttpResponse(status=405, headers={"Allow": "POST"}))
    result = recipient_action(request.POST.get("token", ""), operation)
    if result is None:
        return _private(render(request, "privacy/erasure_download.html", status=410))
    if operation == "download":
        return _private(
            HttpResponse(
                bytes(result["file_data"]),
                content_type="application/octet-stream",
                headers={"Content-Disposition": f'attachment; filename="{FILENAME}"'},
            )
        )
    return _private(JsonResponse(result))
