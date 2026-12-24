"""Store a batch of certificate URLs together with their "certificate ready" notices.

The notice is durable package mail: recording it writes an ``EmailDelivery``
row and its ``cb_mail.deliver`` job in the caller's transaction
(``course_management.package_mail.send_package_mail``).  So the batch is one
transaction: a certificate URL is committed only together with the notice it
owes.

Until 24 Dec 2026 the URLs were written first and each notice was a separate
``transaction.on_commit`` callback with no row behind it.  One notice that
raised dropped every notice after it, and a re-run could not repair that: an
enrollment whose URL is already stored is not notified again
(``should_notify_certificate_available``).

Now one enrollment's failing notice is confined to a savepoint.  That
enrollment's URL is not stored and the response reports it as
``notification_failed``, so sending the same entry again does both; every
other enrollment in the batch keeps its URL and its notice.
"""

import logging

from django.db import transaction

from courses.models.cohort import Enrollment

logger = logging.getLogger(__name__)


def persist_certificate_updates(enrollments_to_update):
    if enrollments_to_update:
        enrollments = enrollments_to_update.values()
        Enrollment.objects.bulk_update(
            enrollments,
            ["certificate_url"],
        )
        # A ``bulk_update`` sends no signal: the certificate URL rides the
        # learner's enrollment snapshot.
        from courses.services.learner_state import bump_learner_state

        bump_learner_state(
            user_ids=[enrollment.student_id for enrollment in enrollments_to_update.values()]
        )


def record_certificate_notifications(
    enrollments_to_notify,
    notification_sender,
) -> set[int]:
    """Record each notice in the surrounding transaction; return the enrollments that failed."""

    failed: set[int] = set()
    for enrollment in enrollments_to_notify.values():
        try:
            with transaction.atomic():
                notification_sender(enrollment)
        except Exception as error:
            logger.error(
                "certificate_notice_not_recorded",
                extra={"enrollment_id": enrollment.pk, "exception_type": type(error).__name__},
            )
            failed.add(enrollment.pk)
    return failed
