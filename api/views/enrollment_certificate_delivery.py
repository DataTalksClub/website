from functools import partial

from django.db import transaction

from courses.models.cohort import Enrollment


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
            user_ids=[
                enrollment.student_id for enrollment in enrollments_to_update.values()
            ]
        )


def queue_certificate_notifications(
    enrollments_to_notify,
    notification_sender,
):
    for enrollment in enrollments_to_notify.values():
        send_notification = partial(notification_sender, enrollment)
        transaction.on_commit(send_notification)
