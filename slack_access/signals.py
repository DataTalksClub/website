"""Current enrollment changes reconcile Slack eligibility without mutating a GET."""

from django.core.exceptions import PermissionDenied
from django.db.models.signals import post_save
from django.dispatch import receiver

from courses.models import Enrollment

from .models import Application
from .services import refresh_course_approval


@receiver(post_save, sender=Enrollment, dispatch_uid="slack_access.course_eligibility")
def enrollment_saved(sender, instance, **kwargs):
    if kwargs.get("raw"):
        return
    changed_fields = kwargs.get("update_fields")
    if changed_fields and not {"student", "student_id", "course", "course_id"} & changed_fields:
        return
    if Application.objects.filter(
        user_id=instance.student_id,
        state=Application.State.PENDING,
    ).exists():
        try:
            refresh_course_approval(instance.student)
        except PermissionDenied:
            # Unverified/banned Slack eligibility must not prevent course enrollment.
            return
