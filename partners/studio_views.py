"""Studio pages for partner codes: list with counts, create, edit, disable.

Access needs an active Studio staff session (``core.access_studio``) plus the
explicit ``partners.manage_partner_codes`` permission; superuser status alone
grants neither. Every mutation goes through ``partners.services``.
"""

from datetime import timedelta
from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.http import HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from accounts.studio_authorization import (
    StudioAuthenticationRequired,
    StudioAuthorizationDenied,
    authorize_studio_request,
    has_explicit_permission,
)
from accounts.studio_sessions import session_reference
from management_registry import CAPABILITY_REGISTRY

from . import services
from .forms import PartnerCodeForm
from .models import PartnerCode

MANAGE_PERMISSION = "partners.manage_partner_codes"
_DATETIME_INPUT = "%Y-%m-%dT%H:%M"


def partner_codes_required(view):
    """The Studio shell gate (staff session, ``core.access_studio``) plus our permission.

    Unlike ``studio.auth.staff_required`` this admits POST: the shell capability
    is a read capability, so its own method check would refuse every form.
    """

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        try:
            principal = authorize_studio_request(
                request_user=request.user,
                session_reference=session_reference(request),
                capability=CAPABILITY_REGISTRY.require("studio.home.read"),
            )
        except StudioAuthenticationRequired:
            if session_reference(request):
                return HttpResponseForbidden("Studio access denied")
            return redirect_to_login(request.get_full_path())
        except StudioAuthorizationDenied:
            return HttpResponseForbidden("Studio access denied")
        if not has_explicit_permission(principal.user, MANAGE_PERMISSION):
            return HttpResponseForbidden("Studio access denied")
        response = view(request, *args, **kwargs)
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    return never_cache(wrapped)


def _status(code, now):
    if code.is_disabled:
        return "disabled"
    if code.expires_at <= now:
        return "expired"
    if code.max_redemptions is not None and code.redemption_count >= code.max_redemptions:
        return "used up"
    return "active"


def _initial(code=None):
    if code is None:
        expires = timezone.now() + timedelta(days=90)
        return {"expires_at": expires.strftime(_DATETIME_INPUT)}
    return {
        "partner_name": code.partner_name,
        "destination": code.destination,
        "expires_at": code.expires_at.strftime(_DATETIME_INPUT),
        "max_redemptions": code.max_redemptions or "",
        "email_domain": code.email_domain,
    }


def _submit(request, form, command):
    """Run ``command`` on valid form data; return field errors or ``None``."""

    if not form.is_valid():
        return form.first_errors()
    try:
        command(form.cleaned_data)
    except services.PartnerCodeError as error:
        return error.errors
    return None


@partner_codes_required
@require_http_methods(["GET", "HEAD", "POST"])
def code_list(request):
    field_errors: dict[str, str] = {}
    submitted = _initial()
    if request.method == "POST":
        form = PartnerCodeForm(request.POST)
        submitted = request.POST.dict()
        created = []

        def create(data):
            created.append(services.create_code(request.user, data))

        field_errors = _submit(request, form, create) or {}
        if not field_errors:
            url = reverse("studio:partner-code-detail", args=[created[0].public_id])
            return HttpResponseRedirect(f"{url}?saved=created")
    now = timezone.now()
    codes = [
        {"code": code, "status": _status(code, now)} for code in PartnerCode.objects.all()[:500]
    ]
    return render(
        request,
        "partners/studio_list.html",
        {
            "codes": codes,
            "submitted": submitted,
            "field_errors": field_errors,
        },
        status=400 if field_errors else 200,
    )


@partner_codes_required
@require_http_methods(["GET", "HEAD", "POST"])
def code_detail(request, public_id):
    code = get_object_or_404(PartnerCode, public_id=public_id)
    field_errors: dict[str, str] = {}
    submitted = _initial(code)
    if request.method == "POST":
        form = PartnerCodeForm(request.POST, editing=True)
        submitted = request.POST.dict()
        field_errors = (
            _submit(request, form, lambda data: services.update_code(request.user, code, data))
            or {}
        )
        if not field_errors:
            url = reverse("studio:partner-code-detail", args=[code.public_id])
            return HttpResponseRedirect(f"{url}?saved=updated")
    return render(
        request,
        "partners/studio_detail.html",
        {
            "code": code,
            "status": _status(code, timezone.now()),
            "submitted": submitted,
            "field_errors": field_errors,
            "saved": request.GET.get("saved", ""),
            "partner_link": request.build_absolute_uri(reverse("partners:link", args=[code.code])),
        },
        status=400 if field_errors else 200,
    )


@partner_codes_required
@require_POST
def code_disable(request, public_id):
    code = get_object_or_404(PartnerCode, public_id=public_id)
    action = request.POST.get("action")
    if action not in {"disable", "enable"}:
        return HttpResponseRedirect(reverse("studio:partner-code-detail", args=[public_id]))
    services.set_disabled(request.user, code, action == "disable")
    url = reverse("studio:partner-code-detail", args=[public_id])
    return HttpResponseRedirect(f"{url}?saved={action}d")
