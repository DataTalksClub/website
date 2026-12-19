"""A duplicate follow-up job must not die on the delivery that already exists.

Dead-work digest 2026-12-18: four ``event_registrants.seat_verification`` jobs
and one ``event_registrants.registration_confirmed`` job were retried five
times and went dead because the package raised ``MailConflict`` against the
mail the request (or a parallel job) had already queued.
"""

from __future__ import annotations

from unittest.mock import patch

from community_base.mail.service import MailConflict
from django.test import SimpleTestCase

from event_registrants import registrant_mail


class _Registration:
    pk = "11111111-1111-4111-8111-111111111111"
    normalized_email = "seat@example.invalid"
    version = 1
    status = "pending_verification"
    event = object()


class _Query:
    def __init__(self, registration):
        self.registration = registration

    def select_related(self, *_):
        return self

    def filter(self, **_):
        return self

    def first(self):
        return self.registration


class SeatVerificationConflictTests(SimpleTestCase):
    def test_conflict_is_already_queued(self) -> None:
        from community_base.events.models import EventRegistration

        reg = _Registration()
        reg.status = EventRegistration.Status.PENDING_VERIFICATION
        with (
            patch.object(EventRegistration.objects, "select_related", return_value=_Query(reg)),
            patch("event_registrants.registrant_mail.transaction.atomic"),
            patch("core.page_cache.note_model_write"),
            patch("events.identity.canonical_detail_path", return_value="/events/x"),
            patch("events.registration.send_seat_verification", side_effect=MailConflict("x")),
        ):
            self.assertEqual(
                registrant_mail.send_seat_verification_followups(reg.pk, 1), "already_queued"
            )


class RegistrationConfirmedConflictTests(SimpleTestCase):
    def test_conflict_still_queues_newsletter_consent(self) -> None:
        from community_base.events.models import EventRegistration

        reg = _Registration()
        with (
            patch.object(EventRegistration.objects, "select_related", return_value=_Query(reg)),
            patch("event_registrants.registrant_mail.transaction.atomic"),
            patch("core.page_cache.note_model_write"),
            patch("courses.services.email_verification.confirm_address"),
            patch.object(
                registrant_mail, "send_registration_confirmed", side_effect=MailConflict("x")
            ),
            patch(
                "event_registrants.newsletter_contacts.queue_event_newsletter_consent"
            ) as consent,
        ):
            self.assertEqual(
                registrant_mail.send_registration_confirmed_followups(reg.pk, 1), "queued"
            )
        consent.assert_called_once_with(reg)
