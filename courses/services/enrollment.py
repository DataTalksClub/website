"""The live learner enrollment action and its confirmation mail (#460).

The enrollment confirmation is an explicit effect of a learner enrolling,
not of an ``Enrollment`` row being saved. Every live learner path that can
create an enrollment goes through this module. Importers and seeds create
rows with the plain ORM, so they never send mail.

The confirmation is durable package mail: recording it writes the
``EmailDelivery`` row and its delivery job in the enrollment's own
transaction, so the two commit or roll back together.  It used to be an
``on_commit`` callback, a single attempt with nothing stored before it: a
process that died between the commit and the callback left an enrollment that
was never confirmed and never would be.
"""

from __future__ import annotations

import logging

from django.db import transaction

from course_management.package_mail import send_enrollment_confirmation_mail
from courses.models.cohort import Enrollment
from courses.registration_wall import require_registration_approval

logger = logging.getLogger(__name__)


def enroll_learner(student, cohort) -> tuple[Enrollment, bool]:
    """Return the learner's enrollment in ``cohort``, creating it if absent.

    Only a newly created enrollment records the confirmation mail, in the
    transaction that creates the enrollment.
    """

    require_registration_approval(cohort, student)
    with transaction.atomic():
        enrollment, created = Enrollment.objects.get_or_create(
            student=student,
            course=cohort,
        )
        if created:
            confirm_new_enrollment(enrollment)
    return enrollment, created


def confirm_new_enrollment(enrollment: Enrollment) -> None:
    """Record the confirmation for an enrollment a learner just created.

    Used directly by a live path that persists the enrollment itself (the
    enrollment form saves its own instance).  The delivery row joins the
    caller's transaction, so a rolled-back enrollment sends nothing.  A
    confirmation that cannot be recorded (an address the mail app refuses)
    never blocks the enrollment: it is logged with the enrollment id.
    """

    try:
        with transaction.atomic():
            send_enrollment_confirmation_mail(enrollment)
    except Exception as error:
        logger.error(
            "enrollment_confirmation_not_recorded",
            extra={"enrollment_id": enrollment.pk, "exception_type": type(error).__name__},
        )
