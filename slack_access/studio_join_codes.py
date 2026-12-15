"""Staff Studio management for the reusable time-window Slack join codes.

A join code lets people bypass the vouch and LinkedIn routes during a chosen
window (streams, course cohorts): they enter the code on the public join page.
Staff create one with a chosen code, a label, a timezone-aware window and an
optional join limit, then watch it here and can disable it before its window
ends.

Permissions follow the Slack Studio section: an active staff Studio session
(``core.access_studio``) plus the explicit ``slack_access.review_applications``
permission. Superuser status alone grants neither. This adapter keeps every
mutation inside ``slack_access.join_codes`` services (or a single audited
``enabled`` flip) and never renders or logs the chosen code or its digest: the
create form never echoes a submitted code, the list shows the label and counts
only, and audit metadata carries no secret material.

Routes and links are attached from the Studio files (``studio/urls.py`` and
``studio/registration.py``), never from ``slack_access/urls.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from functools import wraps

from django import forms
from django.contrib.auth.views import redirect_to_login
from django.db import IntegrityError
from django.http import HttpRequest, HttpResponse, HttpResponseForbidden, HttpResponseRedirect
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
from core.audit import AuditWriteContext, record_audit_event
from management_registry import CAPABILITY_REGISTRY

from .join_codes import create_join_code, normalize_join_code, with_counts
from .models import SlackJoinCode

#: The Slack Studio section's explicit reviewer permission. Join codes are an
#: operator surface over the same approval domain (a code is a third approval
#: route), so the section's own permission covers it.
MANAGE_PERMISSION = "slack_access.review_applications"

_DATETIME_FORMATS = ["%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"]

#: A generous cap on the join limit; the point is "small", not "unbounded".
_MAX_JOINS_CEILING = 1_000_000


class JoinCodeForm(forms.Form):
    """The staff create form. Validation the service also performs is repeated
    here only to give the operator a field-level error before a write."""

    code = forms.CharField(
        max_length=100,
        required=True,
        strip=True,
        error_messages={"required": "Choose the code people will type."},
    )
    label = forms.CharField(
        max_length=120,
        required=True,
        strip=True,
        error_messages={"required": "Give the code a label."},
    )
    starts_at = forms.DateTimeField(
        input_formats=_DATETIME_FORMATS,
        required=True,
        error_messages={"required": "Choose when the code becomes usable."},
    )
    expires_at = forms.DateTimeField(
        input_formats=_DATETIME_FORMATS,
        required=True,
        error_messages={"required": "Choose when the code stops working."},
    )
    max_joins = forms.IntegerField(
        required=False,
        min_value=1,
        max_value=_MAX_JOINS_CEILING,
        error_messages={
            "min_value": "The join limit must be a positive whole number.",
            "max_value": "That limit is too large; leave the field empty for unlimited.",
            "invalid": "The join limit must be a whole number.",
        },
        help_text="Leave empty for unlimited uses.",
    )

    def clean_code(self) -> str:
        code = self.cleaned_data["code"]
        if not code:
            raise forms.ValidationError("Choose the code people will type.")
        # The same normalization the join page applies, so staff see the same
        # refusal here before anything is written.
        if not normalize_join_code(code):
            raise forms.ValidationError("A join code has 6 to 32 letters and digits.")
        return code

    def clean(self) -> dict:
        cleaned = super().clean() or {}
        starts_at = cleaned.get("starts_at")
        expires_at = cleaned.get("expires_at")
        if starts_at is not None and expires_at is not None and expires_at <= starts_at:
            self.add_error(
                "expires_at",
                "The end must be after the start.",
            )
        return cleaned

    def first_errors(self) -> dict[str, str]:
        return {field: str(errors[0]) for field, errors in self.errors.items()}


def join_codes_required(
    view: Callable[..., HttpResponse],
) -> Callable[..., HttpResponse]:
    """The Studio shell gate plus this section's explicit permission.

    Like ``partners.studio_views.partner_codes_required``, this admits POST:
    the shell capability (``studio.home.read``) is a read capability, so its
    own method check would refuse every form.
    """

    @wraps(view)
    def wrapped(request: HttpRequest, *args, **kwargs) -> HttpResponse:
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


def _status(code: SlackJoinCode, now) -> str:
    if not code.enabled:
        return "disabled"
    if code.starts_at > now:
        return "scheduled"
    if code.expires_at <= now:
        return "expired"
    return "active"


_STATUS_LABELS = {
    "scheduled": "Scheduled",
    "active": "Active",
    "expired": "Expired",
    "disabled": "Disabled",
}


def _audit(request: HttpRequest, action: str, code: SlackJoinCode) -> None:
    """One audit row per command, identified by actor and label only.

    The chosen code, its digest and the window values are operator input, not
    evidence about the action, so they stay out of the audit trail.
    """

    record_audit_event(
        action=action,
        target_type="slack.join_code",
        target_label=code.label,
        outcome="succeeded",
        context=AuditWriteContext(
            actor_id=request.user.pk,
            actor_ref=f"user:{request.user.pk}",
        ),
        changes={},
        metadata={"join_code_id": code.pk},
    )


def _initial() -> dict[str, str]:
    """Prefill the window in the current Django timezone, start now, end in four hours.

    The strings are what ``datetime-local`` submits, so the unbound form
    renders valid ``value`` attributes and the operator sees the same clock
    the table uses.
    """

    fmt = _DATETIME_FORMATS[0]
    now = timezone.localtime()
    return {
        "starts_at": now.strftime(fmt),
        "expires_at": (now + timedelta(hours=4)).strftime(fmt),
    }


def _create(request: HttpRequest, form: JoinCodeForm) -> SlackJoinCode:
    """Call the shared service; every non-form failure surfaces as ValueError."""

    return create_join_code(
        label=form.cleaned_data["label"],
        code=form.cleaned_data["code"],
        starts_at=form.cleaned_data["starts_at"],
        expires_at=form.cleaned_data["expires_at"],
        created_by=request.user,
        max_joins=form.cleaned_data["max_joins"],
    )


@join_codes_required
@require_http_methods(["GET", "HEAD", "POST"])
def code_list(request: HttpRequest) -> HttpResponse:
    form = JoinCodeForm(initial=_initial())
    field_errors: dict[str, str] = {}
    if request.method == "POST":
        form = JoinCodeForm(request.POST)
        if form.is_valid():
            try:
                created = _create(request, form)
            except ValueError as error:
                # The service refused the write (a duplicate code, or a value
                # it rejects). Its messages are operator-facing and carry no
                # secret, and nothing is echoed: the code field rerenders
                # blank, never with the submitted code.
                field_errors = {"code": str(error) or "That code was refused."}
            except IntegrityError:
                field_errors = {
                    "code": "This code already exists. Choose another one.",
                }
            else:
                _audit(request, "slack.join_code.created", created)
                return HttpResponseRedirect(f"{reverse('studio:slack-join-codes')}?saved=created")
        field_errors = field_errors or form.first_errors()
    now = timezone.now()
    codes = [
        {
            "code": code,
            "status": _status(code, now),
            "status_label": _STATUS_LABELS[_status(code, now)],
            "unlimited": code.max_joins is None,
        }
        # with_counts() carries joined/reserved so a page of rows costs no
        # per-row seat queries.
        for code in with_counts()[:500]
    ]
    return render(
        request,
        "slack_access/join_codes.html",
        {
            "codes": codes,
            "form": form,
            "field_errors": field_errors,
            "saved": request.GET.get("saved", ""),
            "page_timezone": timezone.get_current_timezone_name(),
        },
        status=400 if field_errors else 200,
    )


def _set_enabled(request: HttpRequest, code_id: int, enabled: bool, action: str) -> HttpResponse:
    code = get_object_or_404(SlackJoinCode, pk=code_id)
    code.enabled = enabled
    code.save(update_fields=["enabled"])
    _audit(request, action, code)
    url = reverse("studio:slack-join-codes")
    return HttpResponseRedirect(f"{url}?saved={'disabled' if not enabled else 'enabled'}")


@join_codes_required
@require_POST
def code_disable(request: HttpRequest, code_id: int) -> HttpResponse:
    """Disable a code before its window ends; it stops working immediately."""

    return _set_enabled(request, code_id, enabled=False, action="slack.join_code.disabled")


@join_codes_required
@require_POST
def code_enable(request: HttpRequest, code_id: int) -> HttpResponse:
    return _set_enabled(request, code_id, enabled=True, action="slack.join_code.enabled")
