"""Require direct sign-in for device approval."""

from community_base.kernel.services import ServiceContext
from community_base.studio.impersonation import SESSION_KEY
from django.http import JsonResponse
from django.utils.deprecation import MiddlewareMixin

from accounts.privacy_capabilities import ERASURE_PERMISSION
from accounts.studio_authorization import has_explicit_permission
from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from management_auth.constants import SLACK_STAFF_APPROVAL_PERMISSION

from .moderator_decisions import is_staff_approver


class StaffApproverDeviceMiddleware(MiddlewareMixin):
    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method != "POST" or request.resolver_match.url_name not in (
            "community_device_login_page",
            "community_device_login_approve",
        ):
            return None
        if (
            request.resolver_match.url_name == "community_device_login_page"
            and request.POST.get("action") != "decide"
        ):
            return None
        impersonator_id = request.session.get(SESSION_KEY)
        if impersonator_id is None:
            return None
        if has_explicit_permission(request.user, ERASURE_PERMISSION):
            reason = "privacy_operator_impersonated"
            message = "Privacy operators must sign in directly to authorize their devices."
        elif is_staff_approver(request.user.pk) or has_explicit_permission(
            request.user, SLACK_STAFF_APPROVAL_PERMISSION
        ):
            reason = "staff_approval_owner_impersonated"
            message = "Staff approvers must sign in directly to authorize their devices."
        else:
            # Token polling evaluates live grants, including any added after
            # approval. Only a direct sign-in may approve a device.
            reason = "device_approval_impersonated"
            message = "Sign in directly to authorize a device."

        context = ServiceContext.from_current(actor_ref=f"user:{impersonator_id}")
        record_audit_event(
            action="auth.device_login.approval",
            target_type="auth.device_login",
            target_label="device-approval",
            outcome=AuditEvent.Outcome.DENIED,
            context=AuditWriteContext.for_actor_ref(context),
            metadata={"reason": reason},
        )
        return JsonResponse({"error": reason, "message": message}, status=403)
