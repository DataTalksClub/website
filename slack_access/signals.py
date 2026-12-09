"""Current enrollment changes reconcile Slack eligibility without mutating a GET."""

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.signals import post_save
from django.dispatch import receiver

from courses.models import Enrollment

from .models import Application
from .services import refresh_course_approval


def _refresh_pending_application(student_id):
    application = (
        Application.objects.select_related("user")
        .filter(user_id=student_id, state=Application.State.PENDING)
        .first()
    )
    if application is not None:
        try:
            refresh_course_approval(application.user)
        except PermissionDenied:
            # Unverified or banned learners can still enroll in a course.
            return


@receiver(post_save, sender=Enrollment, dispatch_uid="slack_access.course_eligibility")
def enrollment_saved(sender, instance, *, raw, using, update_fields, **kwargs):
    if raw:
        return
    if update_fields and not {"student", "student_id", "course", "course_id"} & update_fields:
        return
    student_id = instance.student_id
    transaction.on_commit(
        lambda: _refresh_pending_application(student_id),
        using=using,
        robust=True,
    )
