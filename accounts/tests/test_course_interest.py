"""The optional DataTalks.Club Weekly signup beside a course download (intake c2cfa8fb)."""

from __future__ import annotations

import threading
from datetime import timedelta
from unittest import skipUnless
from unittest.mock import Mock, patch

import yaml
from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.media import media_store
from community_base.content_sync.parsers import get_parser
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from accounts.models import CourseInterestSignup
from accounts.services import course_interest
from accounts.tests.relay_fixtures import (
    CONTACTS_URL,
    NEWSLETTER_KEY,
    NO_OPT_OUT,
    RELAY_SETTINGS,
    relay_reply,
)
from content.models import SyncedDocument
from content.tests.test_download_worksheets import _worksheet
from content.tests.test_sync_parsers import _source, _write_tree
from courses.models import Course
from test_support.course_catalog import make_cohort

TRANSPORT = "community_base.mail.relay.RequestsTransport.request"
BATCH_URL = f"{CONTACTS_URL}/preferences/batch"
READER = "Reader@Learners.example.org.uk"
SEND = "accounts.services.course_interest.send_confirmation_mail"


def publish(trees: dict[str, dict]) -> None:
    """Sync ``downloads/<slug>.yaml`` worksheets the way Content Sync does."""

    SyncedDocument.objects.filter(content_kind="download_worksheet").delete()
    source = _source("dtc-content")
    parser = get_parser("download_worksheet")
    tree = {
        f"downloads/{slug}.yaml": yaml.safe_dump(data, sort_keys=False).encode()
        for slug, data in trees.items()
    }
    with ImmutableCheckout(_write_tree(tree), commit_sha="c" * 40) as checkout:
        for item in parser.discover(checkout, source):
            parser.upsert(item, source, media_store())


def resolved(slug: str = "ml-zoomcamp-roadmap-tracker") -> course_interest.CourseDownload:
    download = course_interest.resolve_download(slug)
    assert download is not None
    return download


def relay(opt_out: dict | None = None, fail: bool = False):
    """A Relay that answers the batch preference read and the contact upsert."""

    def reply(method, url, **kwargs):
        if url != BATCH_URL:
            response = relay_reply(method, url, **kwargs)
            response.status_code = 503 if fail else 200
            return response
        response = Mock(status_code=503 if fail else 200)
        if url == BATCH_URL:
            response.json.return_value = {
                "results": [
                    {
                        **NO_OPT_OUT,
                        "email": email,
                        "audience": "dtc",
                        "client": "dtc-newsletter",
                        "categories": [{"tag": "newsletter", "enabled": True}],
                        **(opt_out or {}),
                    }
                    for email in kwargs["json"]["emails"]
                ]
            }
        return response

    return reply


class CourseInterestBase(TestCase):
    def setUp(self):
        super().setUp()
        self.family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        make_cohort(self.family, 2026, project_count=1)
        Course.objects.create(slug="hidden-zoomcamp", title="Hidden", visible=False)
        publish(
            {
                "ml-zoomcamp-roadmap-tracker": _worksheet(
                    title="ML Roadmap Tracker", course_slug="ml-zoomcamp"
                ),
                "orphan-roadmap-tracker": _worksheet(
                    title="Orphan Tracker", course_slug="no-such-zoomcamp"
                ),
                "hidden-zoomcamp-roadmap-tracker": _worksheet(course_slug="hidden-zoomcamp"),
                "data-engineering-roadmap-tracker": _worksheet(title="DE Tracker"),
            }
        )

    def post(self, slug="ml-zoomcamp-roadmap-tracker", **data):
        payload = {"email": READER, "consent": "yes", "company": "", **data}
        return self.client.post(f"/resources/{slug}/subscribe", payload)


class AssociationTests(CourseInterestBase):
    def test_only_a_visible_family_resolves(self):
        download = resolved()
        self.assertEqual(
            (download.course_slug, download.course_title, download.interest_tag),
            ("ml-zoomcamp", "Machine Learning Zoomcamp", "course-interest-ml-zoomcamp"),
        )
        self.assertEqual(download.pdf_path, "/resources/ml-zoomcamp-roadmap-tracker.pdf")
        for orphan in (
            "orphan-roadmap-tracker",
            "hidden-zoomcamp-roadmap-tracker",
            "data-engineering-roadmap-tracker",
            "no-such-sheet",
        ):
            with self.subTest(orphan):
                self.assertIsNone(course_interest.resolve_download(orphan))

    def test_no_course_page_draws_a_tracker_chapter_but_the_association_stays(self):
        # Owner 2026-12-09: "please remove that from the course pages" (the
        # "<Course> Roadmap Tracker" card).  Intake 49497d1f had already pulled
        # the DE one.  The worksheets keep their course for /resources.
        de = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        make_cohort(de, 2026, project_count=1)
        publish(
            {
                "ml-zoomcamp-roadmap-tracker": _worksheet(
                    title="ML Roadmap Tracker", course_slug="ml-zoomcamp"
                ),
                "data-engineering-roadmap-tracker": _worksheet(
                    title="Data Engineering Roadmap Tracker", course_slug="de-zoomcamp"
                ),
            }
        )
        for slug, title, worksheet in (
            ("ml-zoomcamp", "ML Roadmap Tracker", "ml-zoomcamp-roadmap-tracker"),
            ("de-zoomcamp", "Data Engineering Roadmap Tracker", "data-engineering-roadmap-tracker"),
        ):
            with self.subTest(slug):
                response = self.client.get(f"/courses/{slug}")
                self.assertEqual(response.status_code, 200)
                page = response.content.decode()
                for absent in (
                    "family-download",
                    'id="download"',
                    title,
                    f"/resources/{worksheet}",
                    "Get the tracker",
                    "Get DataTalks.Club Weekly",
                    "/subscribe",
                    "course-download",
                ):
                    self.assertNotIn(absent, page)
        self.assertEqual(
            [d.slug for d in course_interest.downloads_for_course("de-zoomcamp", de.title)],
            ["data-engineering-roadmap-tracker"],
        )
        de_download = course_interest.resolve_download("data-engineering-roadmap-tracker")
        assert de_download is not None
        self.assertEqual(de_download.course_slug, "de-zoomcamp")
        self.assertEqual(
            self.client.get("/resources/data-engineering-roadmap-tracker").status_code, 200
        )

    @override_settings(DOWNLOADS_CATALOG_ENABLED=False, DOWNLOADS_GATE_LEGACY_PDF=False)
    def test_each_pdf_downloads_directly_when_the_legacy_gate_is_disabled(self):
        for slug in (
            "ml-zoomcamp-roadmap-tracker",
            "orphan-roadmap-tracker",
            "data-engineering-roadmap-tracker",
        ):
            with self.subTest(slug):
                response = self.client.get(f"/resources/{slug}.pdf")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "application/pdf")


@override_settings(DOWNLOADS_CATALOG_ENABLED=False, DOWNLOADS_GATE_LEGACY_PDF=False)
@patch(SEND)
class SubmitTests(CourseInterestBase):
    def test_a_valid_request_continues_to_the_onboarding_questionnaire(self, send):
        # Issue #670: the course page's signup is the onboarding ``download``
        # action; its one emailed link records the row (with the interest tag),
        # so the form itself stores nothing and sends nothing.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.post()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/onboarding/download/")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn(READER.lower(), response["Location"])
        carried = self.client.session["onboarding_carry"]["download"]
        self.assertEqual(carried["context"], {"download": "ml-zoomcamp-roadmap-tracker"})
        self.assertEqual(carried["email"], READER.lower())
        self.assertIs(carried["newsletter"], True)
        self.assertFalse(CourseInterestSignup.objects.exists())
        send.assert_not_called()

    def test_bad_input_is_refused_without_a_row(self, send):
        cases = {
            "no consent": ({"consent": ""}, 400, "Tick the box"),
            "wrong consent value": ({"consent": "on"}, 400, "Tick the box"),
            "empty email": ({"email": ""}, 400, "valid email"),
            "not an email": ({"email": "reader@"}, 400, "valid email"),
            "header injection": ({"email": "a@b.co\nBcc: x@y.co"}, 400, "valid email"),
        }
        for name, (data, status, text) in cases.items():
            with self.subTest(name):
                response = self.post(**data)
                self.assertContains(response, text, status_code=status)
                self.assertContains(
                    response, "Download the PDF without subscribing", status_code=status
                )
        self.assertFalse(CourseInterestSignup.objects.exists())
        send.assert_not_called()

    def test_orphan_unknown_and_unassociated_downloads_offer_no_signup(self, send):
        for slug in (
            "orphan-roadmap-tracker",
            "hidden-zoomcamp-roadmap-tracker",
            "data-engineering-roadmap-tracker",
            "no-such-sheet",
        ):
            with self.subTest(slug):
                self.assertEqual(self.post(slug=slug).status_code, 404)
        self.assertFalse(CourseInterestSignup.objects.exists())

    def test_only_post_is_accepted(self, send):
        url = "/resources/ml-zoomcamp-roadmap-tracker/subscribe"
        self.assertEqual(self.client.get(url).status_code, 405)

    def test_the_honeypot_answers_like_a_success_and_stores_nothing(self, send):
        self.assertContains(self.post(company="Acme"), "Check your inbox")
        self.assertFalse(CourseInterestSignup.objects.exists())
        send.assert_not_called()

    def test_an_address_is_rate_limited(self, send):
        statuses = [self.post().status_code for _ in range(3)]
        self.assertEqual(statuses, [302, 302, 429])

    def test_a_reserved_test_address_gets_no_mail(self, send):
        download = resolved()
        with self.captureOnCommitCallbacks(execute=True):
            token = course_interest.submit(download, email="probe@example.com", consent=True)
        self.assertTrue(token)
        send.assert_not_called()


class SubmitDurabilityTests(CourseInterestBase):
    """The request row never says "sent" without a delivery behind it."""

    def test_the_confirmation_is_recorded_in_the_request_transaction(self):
        from community_base.mail.models import EmailDelivery

        with self.captureOnCommitCallbacks(execute=False):
            course_interest.submit(resolved(), email=READER, consent=True, admit=False)

        # No on-commit callback has run: the delivery is already a row, so a
        # process that dies after the commit cannot lose the only link.
        row = CourseInterestSignup.objects.get()
        self.assertIsNotNone(row.confirmation_sent_at)
        delivery = EmailDelivery.objects.get(purpose=course_interest.CONFIRM_PURPOSE)
        self.assertEqual(delivery.recipient_email, READER.lower())
        self.assertEqual(delivery.job.handler, "cb_mail.deliver")

    def test_a_confirmation_that_cannot_be_recorded_leaves_no_row_marked_sent(self):
        with (
            patch(SEND, side_effect=RuntimeError("mail app refused")),
            self.assertRaises(RuntimeError),
        ):
            course_interest.submit(resolved(), email=READER, consent=True, admit=False)

        self.assertFalse(CourseInterestSignup.objects.exists())

        # The next submission is a first one: it is stamped and it is mailed.
        with patch(SEND) as send:
            course_interest.submit(resolved(), email=READER, consent=True, admit=False)
        send.assert_called_once()
        self.assertIsNotNone(CourseInterestSignup.objects.get().confirmation_sent_at)


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class ConfirmTests(CourseInterestBase):
    def setUp(self):
        super().setUp()
        download = resolved()
        with patch(SEND) as send, self.captureOnCommitCallbacks(execute=True):
            course_interest.submit(download, email=READER, consent=True)
        self.token = send.call_args.args[2]
        self.url = "/resources/subscribe/confirm"

    def writes(self, request):
        return [
            (call.args[1], call.kwargs.get("json"))
            for call in request.call_args_list
            if call.args[1] != BATCH_URL
        ]

    def test_opening_the_link_asks_and_touches_nothing(self):
        with patch(TRANSPORT) as request:
            response = self.client.get(self.url, {"token": self.token})
        request.assert_not_called()
        self.assertContains(response, "Confirm your subscription")
        self.assertContains(response, "Machine Learning Zoomcamp")
        self.assertNotContains(response, READER.lower())
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIsNone(CourseInterestSignup.objects.get().confirmed_at)

    def test_confirming_subscribes_with_the_exact_course_tag(self):
        with patch(TRANSPORT, side_effect=relay()) as request:
            response = self.client.post(self.url, {"token": self.token})
        self.assertContains(response, "You're subscribed")
        [(url, payload)] = self.writes(request)
        self.assertEqual(url, CONTACTS_URL)
        self.assertEqual(payload["email"], READER.lower())
        self.assertEqual((payload["audience"], payload["client"]), ("dtc", "dtc-newsletter"))
        self.assertEqual(payload["status"], "subscribed")
        self.assertEqual(
            payload["tags"],
            ["consent-site", "consent-course-download", "course-interest-ml-zoomcamp"],
        )
        keys = {call.kwargs["headers"]["Authorization"] for call in request.call_args_list}
        self.assertEqual(keys, {f"Bearer {NEWSLETTER_KEY}"})
        row = CourseInterestSignup.objects.get()
        self.assertEqual(row.outcome, CourseInterestSignup.Outcome.SYNCED)
        self.assertIsNotNone(row.confirmed_at)

    def test_a_replayed_confirmation_calls_relay_once(self):
        with patch(TRANSPORT, side_effect=relay()) as request:
            self.client.post(self.url, {"token": self.token})
            again = self.client.post(self.url, {"token": self.token})
        self.assertContains(again, "You're subscribed")
        self.assertEqual(len(self.writes(request)), 1)

    def test_an_already_subscribed_address_only_gains_the_tag_after_confirming(self):
        # The form itself never reads or writes Relay, so an anonymous post
        # cannot tag somebody else's subscribed address.
        download = resolved()
        with patch(TRANSPORT) as request, patch(SEND):
            course_interest.submit(download, email="other@learners.example.org.uk", consent=True)
        request.assert_not_called()

    def test_any_relay_opt_out_is_never_overridden(self):
        cases: dict[str, dict] = {
            "global_unsubscribe": {"global_unsubscribed": True},
            "audience_unsubscribe": {"audience_unsubscribed": True},
            "client_unsubscribe": {"client_unsubscribed": True},
            "hard_bounce": {"suppressed": True, "suppression_reasons": ["hard_bounce"]},
            "complaint": {"suppressed": True, "suppression_reasons": ["complaint"]},
            "newsletter_category_opt_out": {
                "categories": [{"tag": "newsletter", "enabled": False}]
            },
        }
        for reason, state in cases.items():
            with self.subTest(reason):
                CourseInterestSignup.objects.update(
                    confirmed_at=None, outcome="", opt_out_reason=""
                )
                with patch(TRANSPORT, side_effect=relay(state)) as request:
                    response = self.client.post(self.url, {"token": self.token})
                self.assertContains(response, "We didn't subscribe you")
                self.assertEqual(self.writes(request), [])
                row = CourseInterestSignup.objects.get()
                self.assertEqual((row.outcome, row.opt_out_reason), ("opted_out", reason))

    def test_a_relay_failure_leaves_it_unconfirmed_and_retryable(self):
        with patch(TRANSPORT, side_effect=relay(fail=True)):
            response = self.client.post(self.url, {"token": self.token})
        self.assertContains(response, "Try again", status_code=502)
        self.assertIsNone(CourseInterestSignup.objects.get().confirmed_at)
        with patch(TRANSPORT, side_effect=relay()):
            self.assertContains(
                self.client.post(self.url, {"token": self.token}), "You're subscribed"
            )

    def test_bad_expired_or_orphaned_links_do_nothing(self):
        with patch(TRANSPORT) as request:
            for token in ("", "nope", self.token + "x"):
                with self.subTest(token=token):
                    self.assertContains(
                        self.client.post(self.url, {"token": token}),
                        "doesn't work",
                        status_code=400,
                    )
            CourseInterestSignup.objects.update(
                confirmation_sent_at=timezone.now() - timedelta(days=8)
            )
            self.assertContains(
                self.client.post(self.url, {"token": self.token}), "doesn't work", status_code=400
            )
            CourseInterestSignup.objects.update(confirmation_sent_at=timezone.now())
            Course.objects.filter(slug="ml-zoomcamp").update(visible=False)
            self.assertContains(
                self.client.post(self.url, {"token": self.token}), "doesn't work", status_code=400
            )
        request.assert_not_called()


@skipUnless(
    connection.vendor == "postgresql", "row locks need PostgreSQL; SQLite ignores FOR UPDATE"
)
@patch("accounts.services.course_interest._admit")
@patch(SEND)
class OverlappingSubmissionTests(TransactionTestCase):
    """Two submissions for one address and course at once issue one token and one email.

    Runs in the deploy gate's ``core-postgres`` job (``ci.core_test_gate``).  The first submission
    pauses while it holds the row (inside ``submit``'s transaction, just as it
    mints the token) until the second has finished or 3 s have passed.  With
    the row unlocked the second one finishes inside that pause: two tokens,
    two emails, one lost ``submissions`` increment.  With the row lock it
    waits for the first to commit, then lands inside the cooldown.
    """

    DOWNLOAD = course_interest.CourseDownload(
        slug="ml-zoomcamp-roadmap-tracker",
        title="ML Roadmap Tracker",
        lead="",
        pdf_path="/resources/ml-zoomcamp-roadmap-tracker.pdf",
        course_slug="ml-zoomcamp",
        course_title="Machine Learning Zoomcamp",
    )

    def overlap(self) -> None:
        first_holds_row = threading.Event()
        second_done = threading.Event()
        mint = course_interest.secrets.token_urlsafe
        errors: list[BaseException] = []

        def paused_mint(nbytes: int) -> str:
            if not first_holds_row.is_set():
                first_holds_row.set()
                second_done.wait(timeout=3)
            return mint(nbytes)

        def run(done: threading.Event | None) -> None:
            try:
                course_interest.submit(self.DOWNLOAD, email=READER, consent=True)
            except BaseException as error:  # surfaced by the assertion below
                errors.append(error)
            finally:
                connections.close_all()
                if done is not None:
                    done.set()

        with patch("accounts.services.course_interest.secrets.token_urlsafe", paused_mint):
            first = threading.Thread(target=run, args=(None,))
            first.start()
            self.assertTrue(first_holds_row.wait(timeout=10))
            second = threading.Thread(target=run, args=(second_done,))
            second.start()
            first.join(timeout=20)
            second.join(timeout=20)
        self.assertEqual(errors, [])

    def assert_one_confirmation(self, send, submissions: int) -> None:
        send.assert_called_once()
        row = CourseInterestSignup.objects.get()
        self.assertEqual(row.submissions, submissions)
        self.assertEqual(
            row.confirmation_token_digest, course_interest.digest(send.call_args.args[2])
        )

    def test_a_retry_after_the_cooldown_sends_one_confirmation(self, send, admit):
        CourseInterestSignup.objects.create(
            normalized_email=READER.lower(),
            course_slug="ml-zoomcamp",
            download_slug="ml-zoomcamp-roadmap-tracker",
            consent_version=course_interest.CONSENT_VERSION,
            confirmation_token_digest=course_interest.digest("expired-cooldown"),
            confirmation_sent_at=timezone.now() - 2 * course_interest.CONFIRMATION_COOLDOWN,
        )
        self.overlap()
        self.assert_one_confirmation(send, submissions=3)

    def test_two_first_submissions_store_one_row_and_send_one_confirmation(self, send, admit):
        self.overlap()
        self.assert_one_confirmation(send, submissions=2)
