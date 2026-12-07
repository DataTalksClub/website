"""Approval gates cohort participation; public course materials remain readable.

The flag belongs to the delivery, so repointing or closing a registration
campaign cannot unlock an earlier cohort. This mirrors CMP's registration wall.
"""

from django.core.exceptions import PermissionDenied

from course_management.mail_payloads import normalized_user_email
from courses.models.cohort import CourseRegistration
from courses.services.viewer_state import viewer_registrations


def registration_wall_status_for_user(cohort, user):
    if not user.is_authenticated:
        return None
    email = normalized_user_email(user)
    if not email:
        return None
    for registration in viewer_registrations(user):
        if registration.course_id == cohort.pk and registration.email_normalized == email:
            return registration.status
    return None


def registration_wall_blocks_user(cohort, user):
    if not cohort.requires_registration_approval or user.is_staff:
        return False
    if not user.is_authenticated:
        return True
    email = normalized_user_email(user)
    if not email:
        return True
    return not any(
        registration.course_id == cohort.pk
        and registration.email_normalized == email
        and registration.status == CourseRegistration.Status.APPROVED
        for registration in viewer_registrations(user)
    )


def require_registration_approval(cohort, user):
    if registration_wall_blocks_user(cohort, user):
        raise PermissionDenied("Registration approval is required before submitting.")


def registration_wall_context(cohort, user):
    return {
        "registration_wall": bool(cohort and cohort.requires_registration_approval),
        "registration_wall_blocked": bool(cohort and registration_wall_blocks_user(cohort, user)),
        "registration_wall_status": registration_wall_status_for_user(cohort, user)
        if cohort
        else None,
    }
