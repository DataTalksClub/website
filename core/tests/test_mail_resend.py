"""Re-sending mail that died: who gets it again, with which note, and who does not."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from io import StringIO
from typing import Any
from unittest.mock import patch

from community_base.events.models import EventRegistration
from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from accounts.models import CourseInterestSignup, User
from accounts.services import course_interest, newsletter_consent
from core.mail_required import missing_required
from core.mail_resend import (
    APOLOGY,
    BUILDERS,
    NEXT_STEP,
    TEST_LINK,
    build_plan,
    note_for,
    send_plan,
    send_tests,
)
from core.mail_templates import RESEND_NOTE, RESEND_PURPOSES, load_templates
from core.models import MailTemplatePublication, RelayRequestFailure
from course_management.public_urls import slack_join_url
from events.tests.cohort_fixtures import make_event

DIED = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
COURSE_URL = "https://datatalks.club/courses/de-zoomcamp/2027"


def delivery(
    purpose: str,
    email: str,
    context: dict[str, Any],
    *,
    state: str = EmailDelivery.State.DEAD,
    at: datetime = DIED,
    key: str = "",
    reason: str = "relay_http_error",
    **fields: Any,
) -> EmailDelivery:
    row = EmailDelivery.objects.create(
        idempotency_key=key or f"{purpose}:{uuid.uuid4().hex}",
        purpose=purpose,
        template_key=purpose,
        category="events",
        recipient_email=email,
        context_hash="0" * 64,
        context_data=context,
        state=state,
        reason_code=reason if state == EmailDelivery.State.DEAD else "",
        **fields,
    )
    EmailDelivery.objects.filter(pk=row.pk).update(created_at=at, updated_at=at)
    row.refresh_from_db()
    return row


def course_mail(email: str, **kwargs: Any) -> EmailDelivery:
    context = {
        "course_title": "Data Engineering Zoomcamp 2027",
        "course_url": kwargs.pop("course_url", COURSE_URL),
        "slack_url": "https://datatalks.club/slack",
        "notify_only": False,
        "requires_approval": False,
    }
    return delivery("course-registered", email, context, **kwargs)


def decisions(plan) -> dict[str, str]:
    return {item.delivery_id: item.decision for item in plan.items}


def plan(**kwargs: Any):
    return build_plan(check_templates=False, **kwargs)


class PlanTests(TestCase):
    def test_dead_mail_is_planned_once_per_person_purpose_and_object(self):
        older = course_mail("a@example.com", at=DIED)
        newer = course_mail("a@example.com", at=DIED + timedelta(hours=1))
        other_course = course_mail("a@example.com", course_url=COURSE_URL + "-other")
        result = decisions(plan())
        self.assertEqual(result[str(newer.pk)], "send")
        self.assertEqual(result[str(older.pk)], "newer_dead_mail_covers_it")
        self.assertEqual(result[str(other_course.pk)], "send")

    def test_people_who_must_not_be_mailed_are_skipped_with_the_reason(self):
        before = course_mail("early@example.com", at=datetime(2026, 12, 8, tzinfo=UTC))
        got_it = course_mail("later@example.com")
        course_mail(
            "later@example.com",
            state=EmailDelivery.State.PROVIDER_ACCEPTED,
            at=DIED + timedelta(days=1),
        )
        bounced = course_mail("bounced@example.com")
        delivery(
            "newsletter-confirm", "bounced@example.com", {}, state=EmailDelivery.State.SUPPRESSED
        )
        held = course_mail(
            "held@example.com", reason="malformed_send_response", external_message_id="901"
        )
        unknown = course_mail("unknown@example.com", reason="malformed_send_response")
        delivery("event-reminder", "r@example.com", {})
        delivery("event-launch", "l@example.com", {}, state=EmailDelivery.State.PENDING)
        delivery("ops-alert", "ops@example.com", {})

        built = plan()
        result = decisions(built)

        self.assertNotIn(str(before.pk), result)
        self.assertEqual(result[str(got_it.pk)], "received_later")
        self.assertEqual(result[str(bounced.pk)], "recipient_suppressed_or_bounced")
        self.assertEqual(result[str(held.pk)], "relay_holds_the_original")
        self.assertEqual(result[str(unknown.pk)], "relay_may_hold_the_original")
        self.assertEqual(
            built.summary()["never_resent_purposes"],
            {"event-launch": 1, "event-reminder": 1, "ops-alert": 1},
        )
        self.assertEqual(built.summary()["to_send"], 0)

    def test_nothing_is_planned_until_the_template_with_the_note_is_published(self):
        mail = course_mail("a@example.com")
        self.assertEqual(
            decisions(build_plan())[str(mail.pk)], "template_with_note_not_published_yet"
        )
        template = next(item for item in load_templates() if item.key == "course-registered")
        MailTemplatePublication.objects.create(
            key="course-registered", version=10, source_digest=template.source_digest()
        )
        self.assertEqual(decisions(build_plan())[str(mail.pk)], "send")

    def test_summary_counts_people_and_flags_three_or_more_mails(self):
        for index in range(3):
            course_mail("many@example.com", course_url=f"{COURSE_URL}-{index}")
        course_mail("one@example.com")
        summary = plan().summary()
        self.assertEqual(summary["to_send"], 4)
        self.assertEqual(summary["distinct_recipients"], 2)
        self.assertEqual(summary["recipients_with_3_or_more"], 1)
        self.assertNotIn("example.com", json.dumps(summary))


class SendTests(TestCase):
    def test_legacy_registration_gets_the_current_slack_url(self):
        original = delivery(
            "course-registered",
            "legacy@example.com",
            {"course_title": "Data Engineering Zoomcamp", "course_url": COURSE_URL},
        )

        self.assertEqual(send_plan(plan(), sleep=lambda _: None)["queued"], 1)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        self.assertEqual(resent.context_data["slack_url"], slack_join_url())

    def test_retry_is_opt_in_and_only_for_a_confirmed_context_rejection(self):
        for label, status, detail in (
            ("eligible", 400, "context.slack_url=required"),
            ("wrong-field", 400, "context.course_url=required"),
            ("wrong-path", 400, "context.slack_url=required"),
            ("message-id", 400, "context.slack_url=required"),
            ("ambiguous", 400, "context.slack_url=required"),
            ("pending", 400, "context.slack_url=required"),
            ("retryable", 400, "context.slack_url=required"),
            ("newer-original", 400, "context.slack_url=required"),
            ("unavailable", 503, "context.slack_url=required"),
            ("no-diagnostic", None, ""),
        ):
            email = f"{label}@example.com"
            original = course_mail(email)
            failed = delivery(
                "course-registered",
                email,
                original.context_data,
                key=f"resend:{original.pk}",
                at=DIED + timedelta(days=1),
                external_message_id="relay-id" if label == "message-id" else "",
            )
            if status is not None:
                RelayRequestFailure.objects.create(
                    method="POST",
                    path="/api/jobs" if label == "wrong-path" else "/api/transactional/send",
                    status=status,
                    relay_code="validation_error",
                    detail=detail,
                    idempotency_key=failed.idempotency_key,
                )
            if label in {"ambiguous", "pending", "retryable"}:
                course_mail(email, state=EmailDelivery.State(label), at=DIED + timedelta(days=2))
            if label == "newer-original":
                newer = course_mail(email, at=DIED + timedelta(days=2))
                course_mail(email, key=f"resend:{newer.pk}", at=DIED + timedelta(days=3))

        self.assertEqual(plan().summary()["to_send"], 0)
        retry = plan(retry_context_rejections=True)
        self.assertEqual(retry.summary()["to_send"], 1)
        self.assertEqual(send_plan(retry, sleep=lambda _: None)["queued"], 1)
        self.assertEqual(plan(retry_context_rejections=True).summary()["to_send"], 0)

    def test_send_queues_one_new_delivery_with_the_note_and_a_second_run_sends_nothing(self):
        user = User.objects.create_user(username="a", email="a@example.com", password="x")
        original = course_mail(
            "a@example.com",
            recipient_user=user,
            sender_id="courses",
            transport_options={"reply_to": "hello@datatalks.club"},
        )
        pauses: list[float] = []

        outcome = send_plan(plan(), per_minute=12, sleep=pauses.append)

        self.assertEqual(outcome["queued"], 1)
        self.assertEqual(pauses, [5.0])
        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        self.assertEqual(resent.purpose, "course-registered")
        self.assertEqual(resent.recipient_email, "a@example.com")
        self.assertEqual(resent.recipient_user, user)
        self.assertEqual(resent.sender_id, "courses")
        self.assertEqual(resent.transport_options, {"reply_to": ["hello@datatalks.club"]})
        self.assertEqual(resent.context_data["resend_note"], note_for("course-registered"))
        self.assertEqual(resent.context_data["course_url"], COURSE_URL)

        again = plan()
        self.assertEqual(decisions(again)[str(original.pk)], "already_resent")
        self.assertEqual(send_plan(again, sleep=pauses.append)["queued"], 0)
        self.assertEqual(
            EmailDelivery.objects.filter(idempotency_key__startswith="resend:").count(), 1
        )

    def test_an_older_duplicate_does_not_go_out_on_the_next_run(self):
        course_mail("a@example.com", at=DIED)
        course_mail("a@example.com", at=DIED + timedelta(hours=1))
        send_plan(plan(), sleep=lambda _: None)
        self.assertEqual(plan().summary()["to_send"], 0)

    def test_limit_leaves_the_rest_for_the_next_run(self):
        for index in range(3):
            course_mail(f"p{index}@example.com")
        outcome = send_plan(plan(), limit=2, sleep=lambda _: None)
        self.assertEqual((outcome["queued"], outcome["left_for_next_run"]), (2, 1))
        self.assertEqual(send_plan(plan(), limit=2, sleep=lambda _: None)["queued"], 1)

    def test_test_send_goes_to_the_test_address_only_and_carries_no_personal_link(self):
        original = delivery(
            "homework-submission-confirmation",
            "learner@example.com",
            {
                "homework_title": "Module 1",
                "intro_text": "Your homework is saved.",
                "update_text": "You can change it until the deadline.",
                "update_link_text": "Update your submission",
                "update_url": "https://datatalks.club/courses/x/homework/1?token=private",
                "submitted_answers_text": "my private answer",
            },
            transport_options={"calendar_alternative": {"content": "ATTENDEE:learner@example.com"}},
        )

        sent = send_tests(plan(), to="ops-test@example.com", nonce="n1", sleep=lambda _: None)

        key = sent["homework-submission-confirmation"]
        self.assertEqual(key, f"resend-test:{original.pk}:n1")
        sample = EmailDelivery.objects.get(idempotency_key=key)
        self.assertEqual(sample.recipient_email, "ops-test@example.com")
        self.assertEqual(sample.context_data["update_url"], TEST_LINK)
        self.assertNotIn("private", json.dumps(sample.context_data))
        self.assertEqual(sample.transport_options, {})
        self.assertIn(APOLOGY, sample.context_data["resend_note"])
        # The person is still owed the real mail.
        self.assertEqual(decisions(plan())[str(original.pk)], "send")
        self.assertFalse(
            EmailDelivery.objects.filter(idempotency_key__startswith="resend:").exists()
        )


class StoredContextTests(TestCase):
    """A stored context was written for the template of its day.

    On 19 December 2026 the first run sent 838 mails again and Relay refused
    46 (HTTP 400) whose stored context lacked a key today's template requires.
    """

    def test_every_queued_resend_carries_what_todays_template_requires(self):
        course_mail("new@example.com")
        # What ``send_registered_mail`` stored on 9 December 2026: no slack_url.
        delivery(
            "course-registered",
            "old@example.com",
            {"course_title": "DE Zoomcamp", "course_url": COURSE_URL + "-old", "start_date": ""},
        )

        self.assertEqual(send_plan(plan(), sleep=lambda _: None)["queued"], 2)

        for resent in EmailDelivery.objects.filter(idempotency_key__startswith="resend:"):
            self.assertEqual(missing_required(resent.purpose, resent.context_data), [], resent)

    def test_a_context_no_builder_can_complete_is_skipped_and_counted_not_queued(self):
        bare = delivery("application-approved", "b@example.com", {"course_title": "DE"})
        short = delivery("series-registration-confirmed", "s@example.com", {"series_name": "S"})

        built = plan()

        self.assertEqual(decisions(built)[str(bare.pk)], "context_misses_required_key")
        self.assertEqual(decisions(built)[str(short.pk)], "context_misses_required_key")
        self.assertEqual(built.summary()["to_send"], 0)
        self.assertEqual(send_plan(built, sleep=lambda _: None)["queued"], 0)
        self.assertFalse(
            EmailDelivery.objects.filter(idempotency_key__startswith="resend:").exists()
        )


class EventConfirmationTests(TestCase):
    def setUp(self):
        self.upcoming = make_event("Pre-Course Q&A 2", days=10)
        self.over = make_event("Pre-Course Q&A 1", days=-3)

    def seat(self, event, email: str, status=EventRegistration.Status.CONFIRMED, **fields):
        return EventRegistration.objects.create(
            event=event,
            original_email=email,
            normalized_email=email,
            status=status,
            verified_at=timezone.now(),
            **fields,
        )

    def dead_confirmation(self, event, email: str, **kwargs):
        from event_registrants.registrant_mail import event_page_url

        context = {"event_title": event.title, "event_url": event_page_url(event)}
        return delivery("event-registration-confirmed", email, context, **kwargs)

    def test_confirmation_is_rebuilt_from_the_seat_with_everything_the_template_requires(self):
        self.seat(self.upcoming, "a@example.com")
        original = self.dead_confirmation(self.upcoming, "a@example.com")

        send_plan(plan(), sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        template = next(
            item for item in load_templates() if item.key == "event-registration-confirmed"
        )
        self.assertEqual(set(template.required_context) - set(resent.context_data), set())
        self.assertTrue(resent.context_data["slack_url"])
        self.assertIn("nothing more you need to do", resent.context_data["resend_note"])

    def test_event_over_cancelled_seat_and_later_confirmation_are_skipped(self):
        self.seat(self.over, "past@example.com")
        past = self.dead_confirmation(self.over, "past@example.com")
        self.seat(self.upcoming, "gone@example.com", status=EventRegistration.Status.CANCELLED)
        cancelled = self.dead_confirmation(self.upcoming, "gone@example.com")
        result = decisions(plan())
        self.assertEqual(result[str(past.pk)], "event_over")
        self.assertEqual(result[str(cancelled.pk)], "seat_not_confirmed")

    def test_next_seat_of_a_course_signup_is_confirmed_only_when_asked(self):
        meta = {"source": "course-signup", "course_registration_id": 77}
        self.seat(self.over, "a@example.com", acquisition_metadata=meta)
        self.seat(self.upcoming, "a@example.com", acquisition_metadata=meta)
        original = self.dead_confirmation(
            self.over, "a@example.com", key="cohort-signup-event-confirmed:77"
        )
        self.assertEqual(decisions(plan())[str(original.pk)], "event_over")

        asked = plan(include_next_seat=True)
        self.assertEqual(decisions(asked)[str(original.pk)], "send")
        send_plan(asked, sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        self.assertEqual(resent.context_data["event_title"], "Pre-Course Q&A 2")

    def test_next_seat_is_not_sent_when_its_own_confirmation_arrived(self):
        meta = {"source": "course-signup", "course_registration_id": 78}
        self.seat(self.over, "a@example.com", acquisition_metadata=meta)
        self.seat(self.upcoming, "a@example.com", acquisition_metadata=meta)
        original = self.dead_confirmation(
            self.over, "a@example.com", key="cohort-signup-event-confirmed:78"
        )
        self.dead_confirmation(
            self.upcoming,
            "a@example.com",
            state=EmailDelivery.State.PROVIDER_ACCEPTED,
            at=DIED + timedelta(days=2),
        )
        self.assertEqual(
            decisions(plan(include_next_seat=True))[str(original.pk)], "received_later"
        )


class FreshLinkTests(TestCase):
    def test_newsletter_confirmation_gets_a_new_signed_link_only_while_pending(self):
        pending = User.objects.create_user(username="p", email="p@example.com", password="x")
        pending.newsletter_confirmation_sent_at = DIED
        pending.save()
        done = User.objects.create_user(username="d", email="d@example.com", password="x")
        done.newsletter_subscribed = True
        done.save()
        old = "https://datatalks.club/accounts/newsletter/confirm/?token=old"
        owed = delivery(
            "newsletter-confirm", "p@example.com", {"confirm_url": old}, recipient_user=pending
        )
        settled = delivery(
            "newsletter-confirm", "d@example.com", {"confirm_url": old}, recipient_user=done
        )

        built = plan()
        self.assertEqual(decisions(built)[str(settled.pk)], "step_already_done_or_gone")
        send_plan(built, sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{owed.pk}")
        token = resent.context_data["confirm_url"].split("token=", 1)[1]
        self.assertNotEqual(resent.context_data["confirm_url"], old)
        from urllib.parse import unquote

        self.assertEqual(newsletter_consent.confirm_from_token(unquote(token)).pk, pending.pk)

    def test_course_interest_gets_a_new_working_token_and_a_dry_run_issues_none(self):
        row = CourseInterestSignup.objects.create(
            normalized_email="i@example.com",
            course_slug="de-zoomcamp",
            download_slug="roadmap",
            consent_version="v1",
            confirmation_token_digest=course_interest.digest("expired-token"),
            confirmation_sent_at=DIED,
        )
        original = delivery(
            "course-interest-confirm",
            "i@example.com",
            {"confirm_url": "https://datatalks.club/x?token=expired-token", "course_title": "DE"},
            key=f"course-interest-confirm:{row.pk}:abcd",
        )

        download = course_interest.CourseDownload(
            slug="roadmap",
            title="Data Engineering Roadmap",
            lead="",
            pdf_path="/downloads/roadmap.pdf",
            course_slug=row.course_slug,
            course_title="DE",
        )
        self.assertEqual(decisions(plan())[str(original.pk)], "source_download_unavailable")
        with patch.object(course_interest, "resolve_download", return_value=download):
            built = plan()
            row.refresh_from_db()
            self.assertEqual(row.confirmation_token_digest, course_interest.digest("expired-token"))
            send_plan(built, sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        self.assertEqual(resent.context_data["download_title"], download.title)
        token = resent.context_data["confirm_url"].split("token=", 1)[1]
        self.assertEqual(course_interest.pending_row(token).pk, row.pk)

        row.confirmed_at = timezone.now()
        row.save()
        later = delivery(
            "course-interest-confirm",
            "i@example.com",
            {"course_title": "Other"},
            key=f"course-interest-confirm:{row.pk}:efgh",
        )
        self.assertEqual(decisions(plan())[str(later.pk)], "step_already_done_or_gone")

    def test_academy_request_gets_a_new_working_token(self):
        from academy import signups
        from academy.models import AcademySignup

        row = AcademySignup.objects.create(
            kind=AcademySignup.Kind.WAITLIST,
            original_email="w@example.com",
            normalized_email="w@example.com",
            name="Wanda",
            confirmation_token_digest=signups.digest("expired-token"),
            confirmation_sent_at=DIED,
        )
        original = delivery(
            "academy-signup-confirm",
            "w@example.com",
            {"user_name": "Wanda", "request_title": "the waitlist", "confirm_url": "old"},
            key=f"academy-signup-confirm:{row.pk}:abcd",
        )

        send_plan(plan(), sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
        token = resent.context_data["confirm_url"].split("token=", 1)[1]
        self.assertEqual(resent.context_data["request_title"], "the waitlist")
        self.assertTrue(signups.confirm(token).ok)
        row.refresh_from_db()
        self.assertIsNotNone(row.confirmed_at)
        self.assertEqual(decisions(plan())[str(original.pk)], "already_resent")

    def test_onboarding_signup_gets_a_new_working_token_only_while_open(self):
        from onboarding import services
        from onboarding.models import PendingIntent

        def intent(email: str, **fields: Any) -> PendingIntent:
            return PendingIntent.objects.create(
                action="newsletter",
                email=email,
                email_normalized=email,
                token_hash=services._token_hash(f"old-{email}"),
                expires_at=DIED + timedelta(days=7),
                **fields,
            )

        open_intent = intent("o@example.com")
        done_intent = intent("v@example.com", verified_at=DIED)
        context = {"action_title": "subscribe", "confirm_url": "old"}
        owed = delivery(
            "onboarding-verify",
            "o@example.com",
            context,
            key=f"onboarding-verify:{open_intent.pk}:abcd",
        )
        settled = delivery(
            "onboarding-verify",
            "v@example.com",
            context,
            key=f"onboarding-verify:{done_intent.pk}:abcd",
        )

        built = plan()
        self.assertEqual(decisions(built)[str(settled.pk)], "step_already_done_or_gone")
        send_plan(built, sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{owed.pk}")
        token = resent.context_data["confirm_url"].rstrip("/").rsplit("/", 1)[1]
        open_intent.refresh_from_db()
        self.assertEqual(open_intent.token_hash, services._token_hash(token))
        self.assertGreater(open_intent.expires_at, timezone.now() + timedelta(days=6))

    def test_event_seat_verification_gets_a_new_link_only_while_the_seat_waits(self):
        from event_registrants.registrant_mail import event_page_url

        event = make_event("Forward Deployed Engineering", days=5)
        waiting = EventRegistration.objects.create(
            event=event,
            original_email="s@example.com",
            normalized_email="s@example.com",
            status=EventRegistration.Status.PENDING_VERIFICATION,
            verification_expires_at=timezone.now() + timedelta(hours=1),
        )
        EventRegistration.objects.create(
            event=event,
            original_email="c@example.com",
            normalized_email="c@example.com",
            status=EventRegistration.Status.CONFIRMED,
            verified_at=timezone.now(),
        )
        context = {
            "event_title": event.title,
            "event_url": event_page_url(event),
            "verify_url": "https://datatalks.club/events/registration/verify?token=old",
        }
        owed = delivery("event-registration-verify", "s@example.com", context)
        settled = delivery("event-registration-verify", "c@example.com", context)

        built = plan()
        self.assertEqual(decisions(built)[str(settled.pk)], "step_already_done_or_gone")
        send_plan(built, sleep=lambda _: None)

        resent = EmailDelivery.objects.get(idempotency_key=f"resend:{owed.pk}")
        self.assertNotIn("token=old", resent.context_data["verify_url"])
        self.assertIn("/events/registration/verify?token=", resent.context_data["verify_url"])
        waiting.refresh_from_db()
        self.assertEqual(waiting.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertGreater(waiting.verification_expires_at, timezone.now() + timedelta(hours=23))


class WordingTests(TestCase):
    def test_every_resendable_purpose_has_a_builder_a_note_and_the_note_in_its_template(self):
        self.assertEqual(set(BUILDERS), set(RESEND_PURPOSES))
        self.assertEqual(set(NEXT_STEP), set(RESEND_PURPOSES))
        for template in load_templates():
            carries = template.body.startswith(RESEND_NOTE)
            self.assertEqual(carries, template.key in RESEND_PURPOSES, template.key)
            self.assertNotIn("resend_note", template.required_context)

    def test_notes_share_one_apology_and_stay_plain(self):
        for purpose in RESEND_PURPOSES:
            note = note_for(purpose)
            self.assertTrue(note.startswith(APOLOGY), purpose)
            self.assertNotIn("!", note)
            self.assertLess(len(note), 330)


class CommandTests(TestCase):
    def run_command(self, *args: str) -> dict[str, Any]:
        out = StringIO()
        call_command("resend_dead_mail", *args, stdout=out)
        self.assertNotIn("example.com", out.getvalue())
        return json.loads(out.getvalue())

    def test_default_is_a_plan_that_queues_nothing(self):
        course_mail("a@example.com")
        result = self.run_command()
        self.assertEqual(result["mode"], "plan")
        self.assertEqual(
            result["by_purpose"], {"course-registered": {"template_with_note_not_published_yet": 1}}
        )
        self.assertFalse(
            EmailDelivery.objects.filter(idempotency_key__startswith="resend").exists()
        )

    def test_context_retry_flag_keeps_the_command_a_dry_run(self):
        template = next(item for item in load_templates() if item.key == "course-registered")
        MailTemplatePublication.objects.create(
            key=template.key, version=13, source_digest=template.source_digest()
        )
        original = course_mail("legacy@example.com")
        failed = course_mail(
            "legacy@example.com", key=f"resend:{original.pk}", at=DIED + timedelta(days=1)
        )
        RelayRequestFailure.objects.create(
            method="POST",
            path="/api/transactional/send",
            status=400,
            relay_code="validation_error",
            detail="context.slack_url=required",
            idempotency_key=failed.idempotency_key,
        )

        result = self.run_command("--retry-context-rejections")

        self.assertEqual(result["mode"], "plan")
        self.assertEqual(result["to_send"], 1)
        self.assertEqual(EmailDelivery.objects.count(), 2)

    def test_notes_are_listed_per_purpose(self):
        notes = self.run_command("--notes")
        self.assertEqual(set(notes), set(RESEND_PURPOSES))
