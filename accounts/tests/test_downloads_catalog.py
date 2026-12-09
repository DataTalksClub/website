"""The Resources catalogue and its form (intakes 97facc21, a4b29400)."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from accounts.models import CourseInterestSignup
from accounts.services import course_interest, downloads_catalog
from accounts.tests.relay_fixtures import NEWSLETTER_KEY, RELAY_SETTINGS
from accounts.tests.test_course_interest import BATCH_URL, TRANSPORT, publish, relay
from content.models import ResourcePageSettings
from content.sync_parsers.downloads import worksheet_record
from content.tests.test_download_worksheets import REJECTED, _worksheet
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration

MX = "courses.email_validation.email_domain_has_mx"
DE = "data-engineering-roadmap-tracker"
STANDALONE = "standalone-checklist"
READER = "reader@example.com"


class DownloadsBase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        patcher = patch(MX, return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="de-zoomcamp-2027",
            title="Data Engineering Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=40),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="Data Engineering Zoomcamp",
            current_course=self.cohort,
            is_active=True,
        )
        Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        publish(
            {
                DE: _worksheet(
                    title="Data Engineering Roadmap Tracker",
                    course_slug="de-zoomcamp",
                    category="Data engineering",
                ),
                # A course from a different category, and no eligible cohort.
                "ml-zoomcamp-roadmap-tracker": _worksheet(
                    title="ML Zoomcamp Roadmap Tracker",
                    course_slug="ml-zoomcamp",
                    category="Machine learning",
                ),
                # No course at all, and no category.
                STANDALONE: _worksheet(title="Standalone Checklist"),
            }
        )

    def course_payload(self, **extra) -> dict:
        return {
            "email": READER,
            "name": "Reader Person",
            "country": "Germany",
            "role": CourseRegistration.Role.DATA_ENGINEER,
            "enroll": "on",
            "newsletter": "on",
            "company": "",
            **extra,
        }

    def post(self, slug: str, payload: dict):
        return self.client.post(f"/resources/{slug}", payload)


class ParserTests(TestCase):
    def test_page_lead_and_inside_are_optional_website_copy(self) -> None:
        record = worksheet_record(_worksheet(), slug="a", source_path="a")
        self.assertEqual((record["page_lead"], record["inside"]), ("", []))
        record = worksheet_record(
            _worksheet(page_lead=" A lede. ", inside=["One.", "Two."]), slug="a", source_path="a"
        )
        self.assertEqual((record["page_lead"], record["inside"]), ("A lede.", ["One.", "Two."]))
        bad_changes: tuple[dict[str, object], ...] = (
            {"page_lead": "x" * 401},
            {"page_lead": 3},
            {"inside": []},
            {"inside": "x"},
        )
        for bad in bad_changes:
            with self.subTest(bad=bad), self.assertRaises(REJECTED):
                worksheet_record(_worksheet(**bad), slug="a", source_path="a")

    def test_category_is_optional_plain_text(self) -> None:
        self.assertEqual(worksheet_record(_worksheet(), slug="a", source_path="a")["category"], "")
        record = worksheet_record(
            _worksheet(category=" Data engineering "), slug="a", source_path="a"
        )
        self.assertEqual(record["category"], "Data engineering")
        for bad in ({"x": 1}, 3, "x" * 61, ""):
            with self.subTest(bad=bad), self.assertRaises(REJECTED):
                worksheet_record(_worksheet(category=bad), slug="a", source_path="a")


class FlagTests(DownloadsBase):
    @override_settings(DOWNLOADS_CATALOG_ENABLED=False)
    def test_catalogue_and_ungated_routes_are_off_with_the_pdf_gate_on(self) -> None:
        from core.navigation import reset_public_navigation_cache

        reset_public_navigation_cache()
        self.addCleanup(reset_public_navigation_cache)
        token = downloads_catalog.file_token(DE, 1)
        for path in (
            "/resources",
            f"/resources/{DE}",
            f"/resources/{DE}/file?token={token}",
            f"/resources/{DE}.pdf",
        ):
            with self.subTest(path):
                self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.post(DE, self.course_payload()).status_code, 404)
        self.assertNotIn('href="/resources"', self.client.get("/newsletter").content.decode())
        self.assertNotIn("/resources", self.client.get("/sitemaps/main.xml").content.decode())
        self.assertEqual(self.client.post(f"/resources/{DE}/subscribe").status_code, 404)

    def test_footer_and_sitemap_list_the_catalogue_while_it_is_on(self) -> None:
        self.assertIn('href="/resources"', self.client.get("/newsletter").content.decode())
        sitemap = self.client.get("/sitemaps/main.xml").content.decode()
        for path in ("/resources<", f"/resources/{DE}<", f"/resources/{STANDALONE}<"):
            self.assertIn(f"https://datatalks.club{path}", sitemap)


class IndexTests(DownloadsBase):
    def test_categories_group_the_resources_and_uncategorized_comes_last(self) -> None:
        labels = [category.label for category in downloads_catalog.categories()]
        self.assertEqual(labels, ["Data engineering", "Machine learning", "Other resources"])
        page = self.client.get("/resources").content.decode()
        self.assertIn('<h1 class="page-title">Resources</h1>', page)
        self.assertIn('<link rel="canonical" href="https://datatalks.club/resources">', page)
        self.assertIn(f'href="/resources/{DE}"', page)
        self.assertNotIn("Goes with", page)
        # The index never hands out the file.
        self.assertNotIn(".pdf", page)
        self.assertNotIn("/file?", page)


class DetailTests(DownloadsBase):
    def test_an_eligible_cohort_draws_the_course_fields_and_a_ticked_box(self) -> None:
        page = self.client.get(f"/resources/{DE}").content.decode()
        for name in ("email", "name", "country", "role", "company_name"):
            self.assertIn(f'name="{name}"', page)
        self.assertIn("Add me to the next cohort of Data Engineering Zoomcamp", page)
        enroll = page.split('name="enroll"')[1].split(">")[0]
        newsletter = page.split('name="newsletter"')[1].split(">")[0]
        self.assertIn("checked", enroll)
        self.assertNotIn("checked", newsletter)
        self.assertIn("required", newsletter)
        self.assertIn("Subscribe to the newsletter", page)
        self.assertNotIn("csrfmiddlewaretoken", page)
        self.assertNotIn('name="accepted_newsletter"', page)
        self.assertIn(f'<link rel="canonical" href="https://datatalks.club/resources/{DE}">', page)
        self.assertRegex(page, r'<button\s+class="cta cta-primary')
        # The shared signup form, not one-off markup (owner, 2026-12-09).
        self.assertIn("data-signup-form", page)
        # One cohort question: the campaign's "Do you want to be enrolled in
        # the next cohort?" (rollover) is never drawn beside the enroll box.
        self.assertNotIn('name="rollover"', page)

    def test_a_campaign_with_no_cohort_yet_asks_the_cohort_question_once(self) -> None:
        # Alexey 2026-12-09 ("remove these extra ticks"): with "the next
        # cohort" open, the course form's own "Do you want to be enrolled in
        # the next cohort?" (rollover) duplicated the enroll box.
        self.cohort.registration_url = "https://courses.datatalks.club/register/de-zoomcamp/"
        self.cohort.save()
        self.campaign.current_course = None
        self.campaign.save()
        page = self.client.get(f"/resources/{DE}").content.decode()
        self.assertIn('name="enroll"', page)
        self.assertNotIn('name="rollover"', page)
        self.assertNotIn("Do you want to be enrolled in the next cohort?", page)
        self.assertNotIn('name="intent"', page)

    def test_no_course_or_no_eligible_cohort_still_asks_for_contact_fields(self) -> None:
        for slug in (STANDALONE, "ml-zoomcamp-roadmap-tracker"):
            with self.subTest(slug):
                page = self.client.get(f"/resources/{slug}").content.decode()
                for name in ("email", "name", "company_name", "country", "role", "newsletter"):
                    self.assertIn(f'name="{name}"', page)
                self.assertNotIn('name="enroll"', page)
                self.assertNotIn("As it should appear on your certificate.", page)

    def test_a_stale_inactive_or_application_cohort_is_never_offered(self) -> None:
        item = downloads_catalog.resource(DE)
        assert item is not None
        self.assertIsNotNone(downloads_catalog.next_cohort_offer(item))
        cases = {
            "started": ("start_date", timezone.localdate() - timedelta(days=1)),
            "finished": ("finished", True),
        }
        for label, (field, value) in cases.items():
            with self.subTest(label):
                original = getattr(self.cohort, field)
                setattr(self.cohort, field, value)
                self.cohort.save()
                self.assertIsNone(downloads_catalog.next_cohort_offer(item))
                setattr(self.cohort, field, original)
                self.cohort.save()
        self.campaign.requires_approval = True
        self.campaign.save()
        self.assertIsNone(downloads_catalog.next_cohort_offer(item))
        self.campaign.requires_approval = False
        self.campaign.is_active = False
        self.campaign.save()
        self.assertIsNone(downloads_catalog.next_cohort_offer(item))


class SubmitTests(DownloadsBase):
    def test_the_newsletter_box_is_required_and_nothing_is_stored_without_it(self) -> None:
        response = self.post(DE, self.course_payload(newsletter=""))
        self.assertEqual(response.status_code, 400)
        page = response.content.decode()
        self.assertIn(downloads_catalog.NEWSLETTER_REQUIRED, page)
        # One error for the one box: the course form's own copy stays silent.
        self.assertNotIn("I agree to be added", page)
        self.assertIn("private", response["Cache-Control"])
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertFalse(CourseInterestSignup.objects.exists())
        self.assertNotIn("/file?token=", response.content.decode())

    def test_course_fields_are_validated_by_the_registration_form(self) -> None:
        response = self.post(DE, self.course_payload(country="Atlantis", name=""))
        self.assertEqual(response.status_code, 400)
        page = response.content.decode()
        self.assertIn("Select a valid country.", page)
        self.assertFalse(PendingCourseRegistration.objects.exists())

    def test_a_kept_cohort_box_registers_through_the_course_service(self) -> None:
        response = self.post(DE, self.course_payload())
        self.assertEqual(response.status_code, 200)
        self.assertIn("private", response["Cache-Control"])
        pending = PendingCourseRegistration.objects.get()
        self.assertEqual(pending.campaign, self.campaign)
        self.assertEqual(pending.email_normalized, READER)
        self.assertIs(pending.payload["accepted_newsletter"], True)
        self.assertIsNone(pending.completed_at)
        # The registration's own confirmation carries the newsletter: one email.
        self.assertFalse(CourseInterestSignup.objects.exists())
        self.assertFalse(CourseRegistration.objects.exists())
        page = response.content.decode()
        self.assertIn("Confirm your email to download", page)
        self.assertIn("confirms your registration for the next cohort", page)
        # First touch (intake 223bd9d8): the reply never carries the file.
        self.assertNotIn("/file?token=", page)
        self.assertEqual(pending.payload["download_slug"], DE)
        # A retry reuses the pending row.
        self.post(DE, self.course_payload())
        self.assertEqual(PendingCourseRegistration.objects.count(), 1)

    def test_a_cleared_cohort_box_registers_nobody_and_asks_for_the_newsletter(self) -> None:
        response = self.post(DE, self.course_payload(enroll="", company_name="Reader Company"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertFalse(CourseRegistration.objects.exists())
        signup = CourseInterestSignup.objects.get()
        self.assertEqual(
            (signup.normalized_email, signup.course_slug, signup.download_slug),
            (READER, "de-zoomcamp", DE),
        )
        self.assertIsNone(signup.confirmed_at)
        self.assertEqual(
            signup.contact_details,
            {
                "name": "Reader Person",
                "country": "Germany",
                "role": CourseRegistration.Role.DATA_ENGINEER,
                "company_name": "Reader Company",
            },
        )
        page = response.content.decode()
        self.assertIn("confirms your newsletter subscription", page)
        self.assertIn("Confirm your email to download", page)
        self.assertNotIn("/file?token=", page)

    def test_forged_course_fields_never_register_where_no_box_was_drawn(self) -> None:
        forged = self.course_payload(
            campaign="de-zoomcamp", course_slug="de-zoomcamp", company_name="Reader Company"
        )
        for slug in (STANDALONE, "ml-zoomcamp-roadmap-tracker"):
            with self.subTest(slug):
                self.assertEqual(self.post(slug, forged).status_code, 200)
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertEqual(
            sorted(CourseInterestSignup.objects.values_list("course_slug", flat=True)),
            ["", "ml-zoomcamp"],
        )
        self.assertTrue(
            all(
                signup.contact_details["company_name"] == "Reader Company"
                for signup in CourseInterestSignup.objects.all()
            )
        )

    def test_an_address_already_registered_still_gets_the_file(self) -> None:
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            email=READER,
            name="Reader",
            country="Germany",
            role=CourseRegistration.Role.DATA_ENGINEER,
        )
        response = self.post(DE, self.course_payload())
        self.assertEqual(response.status_code, 200)
        self.assertIn("already registered for Data Engineering Zoomcamp", response.content.decode())
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertEqual(CourseInterestSignup.objects.get().course_slug, "de-zoomcamp")

    def test_the_honeypot_stores_nothing_and_hands_out_no_file(self) -> None:
        response = self.post(DE, self.course_payload(company="Bot Inc"))
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("/file?token=", response.content.decode())
        self.assertFalse(PendingCourseRegistration.objects.exists())
        self.assertFalse(CourseInterestSignup.objects.exists())

    def test_a_rate_limited_address_gets_no_file(self) -> None:
        with patch(
            "accounts.services.course_interest._admit",
            side_effect=course_interest.SignupRefused("rate_limited"),
        ):
            response = self.post(DE, self.course_payload(enroll=""))
        self.assertEqual(response.status_code, 429)
        self.assertNotIn("/file?token=", response.content.decode())


class FileTests(DownloadsBase):
    def test_the_file_needs_a_fresh_token_for_that_resource(self) -> None:
        from courses.models.email_verification import EmailVerification

        address = EmailVerification.objects.create(
            email_normalized=READER, confirmed_at=timezone.now()
        )
        other = downloads_catalog.file_token(STANDALONE, address.pk)
        for query in ("", "?token=", "?token=forged", f"?token={other}"):
            with self.subTest(query):
                self.assertEqual(self.client.get(f"/resources/{DE}/file{query}").status_code, 404)
        token = downloads_catalog.file_token(DE, address.pk)
        later = timezone.now() + timedelta(seconds=downloads_catalog.FILE_TOKEN_MAX_AGE + 5)
        with patch("django.core.signing.time.time", return_value=later.timestamp()):
            self.assertEqual(downloads_catalog.file_token_payload(token), ("", None))
        self.assertEqual(downloads_catalog.file_token_payload(token), (DE, address.pk))
        self.assertEqual(self.client.get(f"/resources/{DE}/file?token={token}").status_code, 200)

    @override_settings(DOWNLOADS_GATE_LEGACY_PDF=False)
    def test_public_pdf_stays_unavailable_while_the_catalogue_is_on(self) -> None:
        response = self.client.get(f"/resources/{DE}.pdf")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("Location", response)


class LegacyAddressTests(DownloadsBase):
    """Public migration routes are retired. Existing signed links still work."""

    def test_old_public_paths_are_gone(self) -> None:
        for path in (
            "/downloads",
            f"/downloads/{DE}",
            f"/downloads/{DE}?utm_medium=email",
            f"/downloads/{DE}.pdf",
            f"/downloads/{DE}/subscribe",
        ):
            with self.subTest(path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response)

    def test_old_public_form_paths_reject_submissions(self) -> None:
        for path in (f"/downloads/{DE}", f"/downloads/{DE}/subscribe"):
            with self.subTest(path):
                response = self.client.post(path, self.course_payload())
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("Location", response)
        self.assertFalse(PendingCourseRegistration.objects.exists())

    def test_an_old_file_link_still_needs_its_token(self) -> None:
        from courses.models.email_verification import EmailVerification

        address = EmailVerification.objects.create(
            email_normalized=READER, confirmed_at=timezone.now()
        )
        token = downloads_catalog.file_token(DE, address.pk)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file").status_code, 404)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file?token=x").status_code, 404)
        self.assertEqual(self.client.get(f"/downloads/{DE}/file?token={token}").status_code, 200)

    def test_the_page_is_one_column_with_one_action_and_the_owner_copy(self) -> None:
        page = self.client.get(f"/resources/{DE}").content.decode()
        body = page.split('id="main-content"')[-1].split("site-footer")[0]
        self.assertEqual(body.count('class="cta cta-primary'), 1)
        self.assertIn(">Send confirmation email</button>", page)
        self.assertIn("Confirm your email to get the PDF.", page)
        for gone in (
            "Free PDF ·",
            " modules",
            "goes with",
            "As it should appear on your certificate",
            "These are the course registration details",
            "Nothing starts until you click it",
        ):
            with self.subTest(gone):
                self.assertNotIn(gone, body)
        # The breadcrumb leads back to the catalogue.
        self.assertIn('href="/resources"', page)

    def test_page_lead_is_the_website_lede_and_the_printed_lead_its_fallback(self) -> None:
        item = downloads_catalog.resource(STANDALONE)
        assert item is not None
        self.assertEqual(item.page_lead, item.lead)
        publish(
            {
                DE: _worksheet(
                    title="Data Engineering Roadmap Tracker",
                    course_slug="de-zoomcamp",
                    page_lead="Know which data engineering skills you still miss.",
                ),
            }
        )
        page = self.client.get(f"/resources/{DE}").content.decode()
        self.assertIn("Know which data engineering skills you still miss.", page)
        self.assertNotIn("A synthetic lead.", page)

    def test_resources_sits_under_learn_in_the_masthead(self) -> None:
        from core.navigation import (
            group_primary_navigation,
            public_primary_navigation,
            reset_public_navigation_cache,
        )

        reset_public_navigation_cache()
        self.addCleanup(reset_public_navigation_cache)

        groups, _loose = group_primary_navigation(public_primary_navigation(), "resources")
        learn = next(group for group in groups if group["key"] == "learn")
        links = [(item["label"], item["href"]) for item in learn["items"]]
        self.assertIn(("Resources", "/resources"), links)
        self.assertTrue(learn["current"])
        page = self.client.get("/resources").content.decode()
        self.assertIn('href="/resources"', page)


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class CourselessNewsletterTests(DownloadsBase):
    def test_a_download_without_a_course_subscribes_without_an_interest_tag(self) -> None:
        item = downloads_catalog.resource(STANDALONE)
        assert item is not None
        download = downloads_catalog._interest_download(item)
        token = course_interest.submit(download, email=READER, consent=True)
        assert token
        asked = self.client.get(f"/downloads/subscribe/confirm?token={token}")
        self.assertContains(asked, "You'll get DataTalks.Club Weekly. If you already get it")
        with patch(TRANSPORT, side_effect=relay()) as transport:
            outcome = course_interest.confirm(token)
        self.assertEqual(outcome.state, "confirmed")
        [write] = [call for call in transport.call_args_list if call.args[1] != BATCH_URL]
        tags = write.kwargs["json"]["tags"]
        self.assertIn("consent-course-download", tags)
        self.assertFalse([tag for tag in tags if tag.startswith("course-interest-")])


MAILED = "reader@learners.example.org.uk"


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class FirstTouchReleaseTests(DownloadsBase):
    """The download's own confirmation link releases the file (intake 223bd9d8)."""

    # Not a reserved test domain, so the confirmation mail is built (and
    # captured by the patch; nothing is sent).

    def test_the_newsletter_link_confirms_the_address_and_hands_over_the_file(self) -> None:
        from accounts.tests.test_course_interest import SEND
        from courses.models.email_verification import EmailVerification
        from courses.services import email_verification

        with patch(SEND) as send, self.captureOnCommitCallbacks(execute=True):
            response = self.post(DE, self.course_payload(enroll="", email=MAILED))
            # Retry: still one email (cooldown), still no file.
            self.post(DE, self.course_payload(enroll="", email=MAILED))
        self.assertEqual(send.call_count, 1)
        self.assertNotIn("/file?token=", response.content.decode())
        self.assertFalse(email_verification.is_confirmed(MAILED))

        with patch(TRANSPORT, side_effect=relay()):
            confirmed = self.client.post(
                "/downloads/subscribe/confirm", {"token": send.call_args.args[2]}
            )
            replay = self.client.post(
                "/downloads/subscribe/confirm", {"token": send.call_args.args[2]}
            )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        body = confirmed.content.decode()
        self.assertIn("Download the PDF", body)
        link = body.split(f'href="/resources/{DE}/file?')[1].split('"')[0]
        self.assertEqual(self.client.get(f"/resources/{DE}/file?{link}").status_code, 200)
        # The address is confirmed for every other first touch.
        self.assertEqual(
            EmailVerification.objects.get(email_normalized=MAILED).confirmed_by,
            EmailVerification.Method.DOWNLOAD_LINK,
        )


PENDING_MAIL = "courses.services.registration_flow._send_pending_mail"
REGISTERED_MAIL = "courses.services.registration_flow.dispatch_registration_created"


@override_settings(COMMUNITY_BASE=RELAY_SETTINGS, RELAY_NEWSLETTER_API_KEY=NEWSLETTER_KEY)
class DownloadGateTests(DownloadsBase):
    """No file for a typed address alone (intake 223bd9d8, operator notes 17/20/36)."""

    def _confirmed(self, email: str = MAILED):
        from courses.models.email_verification import EmailVerification

        return EmailVerification.objects.create(email_normalized=email, confirmed_at=timezone.now())

    def test_an_anonymous_submit_for_a_confirmed_address_gets_only_the_pending_page(self) -> None:
        from accounts.tests.test_course_interest import SEND

        self._confirmed()
        with patch(SEND) as send, self.captureOnCommitCallbacks(execute=True):
            response = self.post(DE, self.course_payload(enroll="", email=MAILED))
        page = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("Confirm your email to download", page)
        self.assertNotIn("Your download is ready", page)
        self.assertNotIn("/file?token=", page)
        # Exactly the newsletter's link, whose click hands over the file.
        self.assertEqual(send.call_count, 1)

    def test_an_anonymous_cohort_submit_for_a_confirmed_address_sends_one_link(self) -> None:
        from accounts.tests.test_course_interest import SEND

        self._confirmed()
        with (
            patch(SEND) as interest_mail,
            patch(PENDING_MAIL) as pending_mail,
            patch(REGISTERED_MAIL) as registered,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.post(DE, self.course_payload(email=MAILED))
            # Retry: the same row and a fresh link, still nothing else.
            self.post(DE, self.course_payload(email=MAILED))
        page = response.content.decode()
        self.assertNotIn("/file?token=", page)
        self.assertIn("Confirm your email to download", page)
        pending = PendingCourseRegistration.objects.get()
        self.assertIsNone(pending.completed_at)
        self.assertFalse(CourseRegistration.objects.exists())
        registered.assert_not_called()
        interest_mail.assert_not_called()
        self.assertEqual(pending_mail.call_count, 2)

    def test_the_cohort_link_confirms_registers_and_hands_over_the_file(self) -> None:
        from courses.models.email_verification import EmailVerification

        with patch(PENDING_MAIL) as pending_mail, self.captureOnCommitCallbacks(execute=True):
            self.post(DE, self.course_payload(email=MAILED))
        from django.urls import reverse

        token = pending_mail.call_args.args[1]

        confirm_path = reverse("registration_pending_confirm", args=[token])
        asked = self.client.get(confirm_path)
        self.assertEqual(asked.status_code, 200)
        self.assertNotIn("/file?token=", asked.content.decode())
        done = self.client.post(confirm_path)
        self.assertEqual(done.status_code, 200)
        body = done.content.decode()
        self.assertIn("Download the PDF", body)
        link = body.split(f'href="/resources/{DE}/file?')[1].split('"')[0]
        pdf = self.client.get(f"/resources/{DE}/file?{link}")
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertIn("no-store", pdf["Cache-Control"])
        self.assertIn("noindex", pdf["X-Robots-Tag"])
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.accepted_newsletter)
        self.assertEqual(
            EmailVerification.objects.get(email_normalized=MAILED).confirmed_by,
            EmailVerification.Method.PENDING_LINK,
        )
        # Replay on another device: the emailed link still hands over the file.
        self.client.logout()
        replay = self.client.get(confirm_path)
        self.assertEqual(replay.status_code, 200)
        self.assertIn("Download the PDF", replay.content.decode())
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_a_signed_in_member_with_their_confirmed_address_gets_the_file_at_once(self) -> None:
        from django.contrib.auth import get_user_model

        self._confirmed()
        member = get_user_model().objects.create_user(
            username="member", email=MAILED, password="x-unused-123"
        )
        self.client.force_login(member)
        response = self.post(DE, self.course_payload(enroll="", email=MAILED))
        page = response.content.decode()
        self.assertIn("Your download is ready", page)
        token = page.split("/file?token=")[1].split('"')[0]
        self.assertEqual(self.client.get(f"/resources/{DE}/file?token={token}").status_code, 200)

    def test_a_signed_in_member_typing_another_or_unconfirmed_address_waits(self) -> None:
        from django.contrib.auth import get_user_model

        self._confirmed()
        member = get_user_model().objects.create_user(
            username="member", email="member@example.com", password="x-unused-123"
        )
        self.client.force_login(member)
        # Someone else's confirmed address, and their own unconfirmed one.
        for email in (MAILED, "member@example.com"):
            with self.subTest(email):
                response = self.post(STANDALONE, self.course_payload(email=email))
                self.assertNotIn("/file?token=", response.content.decode())

    def test_old_form_reply_links_no_longer_work(self) -> None:
        from django.core import signing

        address = self._confirmed()
        old = signing.dumps({"s": DE, "a": address.pk}, salt="dtc.downloads.file.v2", compress=True)
        self.assertEqual(self.client.get(f"/resources/{DE}/file?token={old}").status_code, 404)


class DownloadRetryReplayTests(DownloadsBase):
    """Cross-form retry and replay around the token's expiry (intake 223bd9d8)."""

    def _download_token(self, pending_mail) -> str:
        with self.captureOnCommitCallbacks(execute=True):
            self.post(DE, self.course_payload(email=MAILED))
        return pending_mail.call_args.args[1]

    @override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
    def test_a_course_form_retry_keeps_the_download_on_the_fresh_link(self) -> None:
        from django.urls import reverse

        with patch(PENDING_MAIL) as pending_mail, patch(REGISTERED_MAIL) as registered:
            first = self._download_token(pending_mail)
            # The same address then uses the regular course form.
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(
                    reverse("registration_campaign", args=[self.campaign.slug]),
                    {
                        "page": reverse("course_family", args=[self.family.slug]),
                        "email": MAILED,
                        "name": "Reader Person",
                        "country": "Germany",
                        "role": CourseRegistration.Role.DATA_ENGINEER,
                        "accepted_newsletter": "on",
                    },
                )
            self.assertEqual(pending_mail.call_count, 2)
            second = pending_mail.call_args.args[1]
            registered.assert_not_called()
        self.assertNotEqual(first, second)
        pending = PendingCourseRegistration.objects.get()
        self.assertEqual(pending.payload["download_slug"], DE)
        # The replaced link no longer works; the fresh one hands over the file.
        stale = self.client.get(reverse("registration_pending_confirm", args=[first]))
        self.assertEqual(stale.status_code, 404)
        done = self.client.post(reverse("registration_pending_confirm", args=[second]))
        self.assertEqual(done.status_code, 200)
        self.assertIn("Download the PDF", done.content.decode())
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_confirmed_custom_target_opens_without_a_pdf_download_attribute(self) -> None:
        from django.urls import reverse

        target = "/events"
        ResourcePageSettings.objects.create(slug=DE, values={"target_url": target})
        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        path = reverse("registration_pending_confirm", args=[token])
        asked = self.client.get(path)
        self.assertNotContains(asked, "Get the resource")
        with patch(REGISTERED_MAIL):
            done = self.client.post(path)
        self.assertContains(done, "Get the resource")
        self.assertNotContains(done, " download data-registration-download")
        url = done.context["download_url"]
        self.assertNotEqual(url, target)
        self.assertEqual(self.client.get(url)["Location"], target)

    def test_a_completed_link_hands_over_the_file_only_until_it_expires(self) -> None:
        from django.urls import reverse

        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        path = reverse("registration_pending_confirm", args=[token])
        with patch(REGISTERED_MAIL):
            self.assertEqual(self.client.post(path).status_code, 200)
        self.client.logout()
        pending = PendingCourseRegistration.objects.get()
        self.assertIsNotNone(pending.completed_at)
        # Before expiry: a replay still hands over the file.
        before = self.client.get(path)
        self.assertEqual(before.status_code, 200)
        self.assertIn("/file?token=", before.content.decode())
        # After expiry: no fresh file link, a way to ask again instead.
        PendingCourseRegistration.objects.filter(pk=pending.pk).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        after = self.client.get(path)
        body = after.content.decode()
        self.assertEqual(after.status_code, 410)
        self.assertNotIn("/file?token=", body)
        self.assertNotIn("Download the PDF", body)
        self.assertIn(f'href="/resources/{DE}"', body)
        self.assertEqual(CourseRegistration.objects.count(), 1)

    def test_an_unconfirmed_download_link_past_expiry_offers_the_download_page(self) -> None:
        from django.urls import reverse

        with patch(PENDING_MAIL) as pending_mail:
            token = self._download_token(pending_mail)
        PendingCourseRegistration.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        path = reverse("registration_pending_confirm", args=[token])
        expired = self.client.post(path)
        self.assertEqual(expired.status_code, 410)
        self.assertIn(f'href="/resources/{DE}"', expired.content.decode())
        self.assertFalse(CourseRegistration.objects.exists())
