"""The Academy forms on the site: store, double opt-in, then send."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from io import StringIO
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from community_base.mail.models import EmailDelivery
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from academy import signups
from academy.models import AcademySignup
from academy.tests import content as fixture
from content.models import SyncedDocument

ORIGIN = "http://testserver"
READER = "Reader@Example.invalid"


def _clear_academy() -> None:
    SyncedDocument.objects.filter(content_kind__in=("academy_page", "academy_shared")).delete()


class SignupTestCase(TestCase):
    def setUp(self) -> None:
        _clear_academy()
        fixture.publish()

    def post(self, path: str, body: dict, *, origin: str | None = ORIGIN, **extra):
        headers = {"HTTP_ORIGIN": origin} if origin else {}
        return self.client.post(
            path, json.dumps(body), content_type="application/json", **headers, **extra
        )

    def signup(self, body: dict, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return self.post("/academy/api/signup", body, **extra)

    def confirm(self, token: str):
        with self.captureOnCommitCallbacks(execute=True):
            return self.post("/academy/api/confirm", {"token": token})

    def deliveries(self, purpose: str):
        return EmailDelivery.objects.filter(purpose=purpose).order_by("created_at")

    def token_of(self, delivery: EmailDelivery) -> str:
        url = delivery.context_data["confirm_url"]
        self.assertTrue(url.startswith("https://") or url.startswith("http://"))
        self.assertIn("/academy/confirm/?token=", url)
        return parse_qs(urlsplit(url).query)["token"][0]


class WaitlistTests(SignupTestCase):
    def test_a_signup_is_stored_and_only_the_confirmation_is_sent(self) -> None:
        response = self.signup(
            {
                "email": READER,
                "name": "Reader",
                "track": "ai-engineering",
                "payment_plan": "Self-funded",
                "utm_source": "newsletter",
                "referrer": "https://chatgpt.com/c/1",
                "page": "/ai-engineering/",
                "lang": "en-GB",
                "consent_version": "2026-11-13.v1",
                "website": "",
            }
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        row = AcademySignup.objects.get()
        self.assertEqual(
            (row.kind, row.program, row.normalized_email, row.original_email),
            ("waitlist", "ai-engineering", "reader@example.invalid", READER),
        )
        self.assertEqual(row.payment_plan, "Self-funded")
        self.assertEqual(row.consent_version, "2026-11-13.v1")
        self.assertEqual(row.attribution["first_utm"], {"utm_source": "newsletter"})
        self.assertEqual(row.attribution["source_tag"], "ai")
        self.assertIsNone(row.confirmed_at)
        self.assertEqual(len(row.confirmation_token_digest), 64)
        (delivery,) = self.deliveries(signups.CONFIRM_PURPOSE)
        self.assertEqual(delivery.recipient_email, "reader@example.invalid")
        self.assertEqual(delivery.sender_id, "courses")
        self.assertIn("AI Engineering", delivery.context_data["request_title"])
        token = self.token_of(delivery)
        # The token is never stored in the clear.
        self.assertNotEqual(row.confirmation_token_digest, token)
        self.assertEqual(EmailDelivery.objects.count(), 1)

        confirmed = self.confirm(token)
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(
            confirmed.json(),
            {
                "ok": True,
                "state": "confirmed",
                "kind": "waitlist",
                "back": "/academy/ai-engineering/",
            },
        )
        row.refresh_from_db()
        self.assertIsNotNone(row.confirmed_at)
        # A second click is fine and sends nothing.
        self.assertTrue(self.confirm(token).json()["ok"])
        self.assertEqual(EmailDelivery.objects.count(), 1)

    def test_a_repeat_signup_updates_the_row_and_respects_the_cooldown(self) -> None:
        body = {"email": READER, "track": "ai-engineering"}
        self.signup(body)
        self.signup({**body, "name": "Later"})
        row = AcademySignup.objects.get()
        self.assertEqual((row.submissions, row.name), (2, "Later"))
        self.assertEqual(self.deliveries(signups.CONFIRM_PURPOSE).count(), 1)
        later = timezone.now() + timedelta(minutes=2)
        with mock.patch("academy.signups.timezone.now", return_value=later):
            self.signup(body)
        self.assertEqual(self.deliveries(signups.CONFIRM_PURPOSE).count(), 2)
        # A confirmed waitlist row gets nothing more.
        newest = self.deliveries(signups.CONFIRM_PURPOSE).last()
        with mock.patch("academy.signups.timezone.now", return_value=later):
            self.confirm(self.token_of(newest))
        with mock.patch("academy.signups.timezone.now", return_value=later + timedelta(minutes=5)):
            self.signup(body)
        self.assertEqual(self.deliveries(signups.CONFIRM_PURPOSE).count(), 2)

    def test_the_quick_answers_join_the_existing_row_only(self) -> None:
        self.signup({"email": READER, "track": "ai-engineering"})
        self.signup({"email": READER, "track": "ai-engineering", "answers": {"timing": "soon"}})
        self.signup(
            {"email": "other@example.invalid", "track": "ai-engineering", "answers": {"a": "b"}}
        )
        row = AcademySignup.objects.get()
        self.assertEqual(row.answers, {"timing": "soon"})
        self.assertEqual(row.submissions, 1)

    def test_refusals_and_the_honeypot(self) -> None:
        cases = {
            "invalid_email": {"email": "not-an-address", "track": "ai-engineering"},
            "invalid_track": {"email": READER, "track": "data-engineering"},
            "invalid_payment_plan": {
                "email": READER,
                "track": "ai-engineering",
                "payment_plan": "Crypto",
            },
            "invalid_lang": {"email": READER, "source": "syllabus-ai-engineering", "lang": "fr"},
            "invalid_session": {"email": READER, "source": "layoff_proof", "form": "qr"},
        }
        for error, body in cases.items():
            with self.subTest(error=error):
                response = self.signup(body)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json(), {"ok": False, "error": error})
        honeypot = self.signup({"email": READER, "track": "ai-engineering", "website": "x"})
        self.assertEqual(honeypot.json(), {"ok": True})
        self.assertFalse(AcademySignup.objects.exists())
        self.assertFalse(EmailDelivery.objects.exists())

    def test_only_this_site_may_post_json(self) -> None:
        body = {"email": READER, "track": "ai-engineering"}
        self.assertEqual(self.signup(body, origin=None).status_code, 403)
        self.assertEqual(self.signup(body, origin="https://evil.example").status_code, 403)
        form = self.client.post("/academy/api/signup", body, HTTP_ORIGIN=ORIGIN)
        self.assertEqual(form.status_code, 400)
        self.assertEqual(self.client.get("/academy/api/signup").status_code, 405)
        huge = self.signup({**body, "name": "x" * 9000})
        self.assertEqual(huge.json(), {"ok": False, "error": "invalid_body"})
        self.assertFalse(AcademySignup.objects.exists())

    def test_example_addresses_are_test_rows_and_get_no_mail(self) -> None:
        self.signup({"email": "someone@example.com", "track": "ai-engineering"})
        self.assertTrue(AcademySignup.objects.get().is_test)
        self.assertFalse(EmailDelivery.objects.exists())

    def test_an_expired_or_unknown_token_confirms_nothing(self) -> None:
        self.signup({"email": READER, "track": "ai-engineering"})
        token = self.token_of(self.deliveries(signups.CONFIRM_PURPOSE).get())
        later = timezone.now() + timedelta(days=8)
        with mock.patch("academy.signups.timezone.now", return_value=later):
            response = self.confirm(token)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["state"], "invalid")
        self.assertEqual(self.confirm("nope").json(), {"ok": False, "state": "invalid", "kind": ""})
        self.assertEqual(self.confirm("").json()["state"], "missing")
        self.assertIsNone(AcademySignup.objects.get().confirmed_at)


class SyllabusTests(SignupTestCase):
    def test_the_syllabus_is_sent_only_after_confirmation_and_the_link_works(self) -> None:
        self.signup({"email": READER, "source": "syllabus-agentic-engineering", "lang": "de"})
        row = AcademySignup.objects.get()
        self.assertEqual(
            (row.kind, row.program, row.pdf_lang), ("syllabus", "agentic-engineering", "de")
        )
        self.assertFalse(self.deliveries(signups.SYLLABUS_PURPOSE).exists())
        token = self.token_of(self.deliveries(signups.CONFIRM_PURPOSE).get())
        self.assertEqual(self.confirm(token).json()["back"], "/academy/agentic-engineering/")
        (delivery,) = self.deliveries(signups.SYLLABUS_PURPOSE)
        self.assertEqual(delivery.context_data["lang"], "de")
        self.assertEqual(delivery.sender_id, "courses")
        # A double click does not mail it twice.
        self.confirm(token)
        self.assertEqual(self.deliveries(signups.SYLLABUS_PURPOSE).count(), 1)

        link = urlsplit(delivery.context_data["syllabus_url"])
        self.assertEqual(link.path, "/academy/syllabus/agentic-engineering-de.pdf")
        response = self.client.get(f"{link.path}?{link.query}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")
        self.assertIn("no-store", response["Cache-Control"])
        # The token names one file; without it, or for another file, nothing.
        self.assertEqual(self.client.get(link.path).status_code, 404)
        other = "/academy/syllabus/ai-engineering-de.pdf"
        self.assertEqual(self.client.get(f"{other}?{link.query}").status_code, 404)
        later = datetime.now(UTC) + timedelta(days=8)
        with mock.patch("django.core.signing.time.time", return_value=later.timestamp()):
            self.assertEqual(self.client.get(f"{link.path}?{link.query}").status_code, 410)

    def test_asking_again_after_confirming_needs_a_new_confirmation(self) -> None:
        body = {"email": READER, "source": "syllabus-ai-engineering", "lang": "en"}
        self.signup(body)
        self.confirm(self.token_of(self.deliveries(signups.CONFIRM_PURPOSE).get()))
        later = timezone.now() + timedelta(minutes=2)
        with mock.patch("academy.signups.timezone.now", return_value=later):
            self.signup(body)
            self.assertEqual(self.deliveries(signups.SYLLABUS_PURPOSE).count(), 1)
            self.confirm(self.token_of(self.deliveries(signups.CONFIRM_PURPOSE).last()))
        self.assertEqual(self.deliveries(signups.SYLLABUS_PURPOSE).count(), 2)


class RecordingTests(SignupTestCase):
    def test_the_qr_form_stores_a_recording_request_from_alexey(self) -> None:
        response = self.signup(
            {
                "source": "layoff_proof",
                "form": "qr",
                "session": "session-2",
                "email": READER,
                "name": "Reader",
                "status": "job_hunting",
                "academy_optin": "yes",
            }
        )
        self.assertEqual(response.json(), {"ok": True})
        row = AcademySignup.objects.get()
        self.assertEqual(
            (row.kind, row.session, row.status), ("recording", "session-2", "job_hunting")
        )
        self.assertTrue(row.academy_optin)
        (delivery,) = self.deliveries(signups.CONFIRM_PURPOSE)
        self.assertEqual(delivery.sender_id, "alexey")
        self.assertEqual(delivery.transport_options.get("reply_to"), ["alexey@datatalks.club"])
        result = self.confirm(self.token_of(delivery)).json()
        self.assertEqual(result["back"], "/academy/sessions/")

    def test_the_recording_mail_reaches_confirmed_requests_and_seats_once(self) -> None:
        from community_base.events.models import Event, EventRegistration, EventSeries

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        series = EventSeries.objects.create(
            name="Synthetic Series", slug="synthetic-series", cadence="none"
        )
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Synthetic Series #2: Session 2",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2026, 11, 22, 16, tzinfo=UTC),
        )
        Event.objects.filter(pk=event.pk).update(event_series=series, series_position=2)
        for email, status in (
            ("seat@example.invalid", EventRegistration.Status.CONFIRMED),
            ("both@example.invalid", EventRegistration.Status.CONFIRMED),
            ("pending@example.invalid", EventRegistration.Status.PENDING_VERIFICATION),
        ):
            EventRegistration.objects.create(
                event=event, original_email=email, normalized_email=email, status=status
            )
        now = timezone.now()
        for email, confirmed in (
            ("both@example.invalid", now),
            ("qr@example.invalid", now),
            ("unconfirmed@example.invalid", None),
            ("dev+check@dtcdev.click", now),
        ):
            AcademySignup.objects.create(
                kind="recording",
                session="session-2",
                original_email=email,
                normalized_email=email,
                confirmed_at=confirmed,
                is_test=signups.is_test_address(email),
            )

        def run(*extra: str) -> dict:
            out = StringIO()
            call_command(
                "send_academy_recording",
                "--session",
                "session-2",
                "--recording-url",
                "https://www.youtube.com/watch?v=synthetic",
                *extra,
                stdout=out,
            )
            return json.loads(out.getvalue())

        dry = run()
        self.assertEqual((dry["applied"], dry["recipients"], dry["queued"]), (False, 3, 0))
        self.assertFalse(EmailDelivery.objects.exists())
        self.assertEqual(run("--apply")["queued"], 3)
        sent = set(
            self.deliveries(signups.RECORDING_PURPOSE).values_list("recipient_email", flat=True)
        )
        self.assertEqual(
            sent, {"seat@example.invalid", "both@example.invalid", "qr@example.invalid"}
        )
        run("--apply")
        self.assertEqual(self.deliveries(signups.RECORDING_PURPOSE).count(), 3)
        self.assertEqual(run("--only-test")["recipients"], 1)


@override_settings(ALLOWED_HOSTS=["datatalks.club"], NOINDEX=True, APEX_CUTOVER_ENABLED=True)
class FormPagesTests(SignupTestCase):
    def test_the_forms_post_to_the_site_and_the_pages_admit_no_backend(self) -> None:
        response = self.client.get("/academy/", HTTP_HOST="datatalks.club", secure=True)
        body = response.content.decode()
        self.assertIn('data-api="/academy/api"', body)
        self.assertNotIn("lambda-url", body)
        self.assertNotIn("on.aws", response["Content-Security-Policy"])
        self.assertIn("connect-src 'self'", response["Content-Security-Policy"])
