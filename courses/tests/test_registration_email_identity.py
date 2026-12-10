"""Email is the course-registration verification identity (intake 196ce58e).

Across several courses an unconfirmed address gets one confirmation request;
its link confirms every registration waiting on the address; once confirmed,
later registrations do not ask again.  Confirming never signs anybody in, an
anonymous submit for a confirmed address is not newsletter consent, replays
change nothing, and links issued before the change keep working.
"""

from __future__ import annotations

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from allauth.account.models import EmailAddress
from allauth.account.signals import email_confirmed
from community_base.mail.models import EmailDelivery
from django.apps import apps as global_apps
from django.db import connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    EmailVerification,
    RegistrationCampaign,
)
from courses.models.pending_registration import PendingCourseRegistration
from courses.services import email_verification
from courses.tests.test_registration_flow import RegistrationFlowBase

CONFIRMATION = "course-registration-confirmation"
PENDING = "course-registration-pending"
REGISTERED = "course-registered"


class EmailIdentityBase(RegistrationFlowBase):
    def setUp(self):
        super().setUp()
        self.second = self.course("second-zoomcamp", "Second Zoomcamp")
        self.third = self.course("third-zoomcamp", "Third Zoomcamp")

    def course(self, slug, title):
        family = Course.objects.create(slug=slug, title=title)
        cohort = Cohort.objects.create(
            course=family,
            slug=f"{slug}-2027",
            title=f"{title} 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=50),
        )
        campaign = RegistrationCampaign.objects.create(
            slug=slug, title=title, current_course=cohort, is_active=True
        )
        return {
            "campaign": campaign,
            "page": reverse("course_family", args=[family.slug]),
            "action": reverse("registration_campaign", args=[campaign.slug]),
        }

    def mails(self, template_key, email):
        return EmailDelivery.objects.filter(template_key=template_key, recipient_email=email)

    def address(self, email):
        return EmailVerification.objects.filter(email_normalized=email).first()


class MemberAcrossCoursesTests(EmailIdentityBase):
    def register(self, client, action, page):
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(action, {"page": page})

    def test_one_request_the_link_confirms_all_and_later_courses_do_not_ask(self):
        account = self.member("multi@example.com", newsletter_subscribed=True)
        self.client.force_login(account)

        self.register(self.client, self.action, self.page)
        self.register(self.client, self.second["action"], self.second["page"])
        first = CourseRegistration.objects.get(campaign=self.campaign)
        second = CourseRegistration.objects.get(campaign=self.second["campaign"])
        self.assertFalse(first.email_confirmed)
        self.assertFalse(second.email_confirmed)
        # One request for the address, not one per course.
        self.assertEqual(self.mails(CONFIRMATION, "multi@example.com").count(), 1)
        page = self.client.get(self.second["page"]).content.decode()
        self.assertIn("Check your inbox to finish registering", page)
        self.assertIn("One click confirms every course", page)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                reverse("registration_confirm", args=[first.email_confirmation_token])
            )
        self.assertContains(response, "Your email is confirmed")
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertTrue(first.email_confirmed)
        self.assertTrue(second.email_confirmed)
        address = self.address("multi@example.com")
        self.assertIsNotNone(address.confirmed_at)
        self.assertEqual(address.confirmed_by, "registration_link")

        self.register(self.client, self.third["action"], self.third["page"])
        third = CourseRegistration.objects.get(campaign=self.third["campaign"])
        self.assertTrue(third.email_confirmed)
        self.assertEqual(self.mails(CONFIRMATION, "multi@example.com").count(), 1)
        self.assertEqual(self.mails(REGISTERED, "multi@example.com").count(), 1)
        self.assertIn("Go to the course", self.client.get(self.third["page"]).content.decode())

    def test_replaying_the_link_changes_nothing(self):
        account = self.member("replay@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        self.register(self.client, self.second["action"], self.second["page"])
        token = CourseRegistration.objects.get(campaign=self.campaign).email_confirmation_token
        url = reverse("registration_confirm", args=[token])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(url)
        confirmed_at = self.address("replay@example.com").confirmed_at
        with self.captureOnCommitCallbacks(execute=True):
            again = self.client.get(url)
        self.assertContains(again, "already confirmed")
        self.assertEqual(self.address("replay@example.com").confirmed_at, confirmed_at)
        self.assertEqual(CourseRegistration.objects.filter(email_confirmed=True).count(), 2)
        # The waiting registration's own (never sent) token answers the same.
        other = CourseRegistration.objects.get(campaign=self.second["campaign"])
        self.assertContains(
            self.client.get(reverse("registration_confirm", args=[other.email_confirmation_token])),
            "already confirmed",
        )

    def test_a_request_older_than_a_day_sends_a_fresh_one(self):
        account = self.member("stale@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        EmailVerification.objects.filter(email_normalized="stale@example.com").update(
            requested_at=timezone.now() - timedelta(days=2)
        )
        self.register(self.client, self.second["action"], self.second["page"])
        self.assertEqual(self.mails(CONFIRMATION, "stale@example.com").count(), 2)

    def test_a_link_issued_before_the_change_confirms_and_records_the_address(self):
        account = self.member("legacy@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        # As if the registration predates the address rows.
        EmailVerification.objects.all().delete()
        registration = CourseRegistration.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertIsNotNone(self.address("legacy@example.com").confirmed_at)

    def test_an_abandoned_registration_past_its_token_ttl_is_left_alone(self):
        account = self.member("old@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        CourseRegistration.objects.filter(campaign=self.campaign).update(
            email_confirmation_sent_at=timezone.now() - timedelta(days=30)
        )
        EmailVerification.objects.all().update(requested_at=None)
        self.register(self.client, self.second["action"], self.second["page"])
        fresh = CourseRegistration.objects.get(campaign=self.second["campaign"])
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(reverse("registration_confirm", args=[fresh.email_confirmation_token]))
        self.assertFalse(CourseRegistration.objects.get(campaign=self.campaign).email_confirmed)

    def test_allauth_confirmation_link_counts_but_never_touches_the_account(self):
        account = self.member("allauth@example.com", newsletter_subscribed=True)
        address = EmailAddress.objects.get(user=account)
        EmailAddress.objects.filter(pk=address.pk).update(verified=False)
        address.refresh_from_db()
        email_confirmed.send(sender=EmailAddress, request=None, email_address=address)
        self.assertEqual(self.address("allauth@example.com").confirmed_by, "account_link")
        address.refresh_from_db()
        self.assertFalse(address.verified)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        self.assertTrue(CourseRegistration.objects.get().email_confirmed)
        self.assertFalse(self.mails(CONFIRMATION, "allauth@example.com").exists())

    def test_a_social_verified_account_without_a_click_is_still_asked_once(self):
        # allauth ``verified`` alone (a provider sign-in sets it) is no click.
        account = self.member("social@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        self.register(self.client, self.action, self.page)
        self.assertFalse(CourseRegistration.objects.get().email_confirmed)
        self.assertEqual(self.mails(CONFIRMATION, "social@example.com").count(), 1)


class NewVisitorAcrossCoursesTests(EmailIdentityBase):
    def submit(self, client, action, page, email, **extra):
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(
                action, {**self.new_visitor_payload(email=email), "page": page, **extra}
            )

    def test_one_pending_mail_one_click_registers_both_and_later_course_is_instant(self):
        browser = Client()
        self.submit(browser, self.action, self.page, "visitor@example.com")
        self.submit(browser, self.second["action"], self.second["page"], "visitor@example.com")
        self.assertEqual(self.mails(PENDING, "visitor@example.com").count(), 1)
        self.assertEqual(PendingCourseRegistration.objects.count(), 2)
        waiting = browser.get(self.second["page"]).content.decode()
        self.assertIn("Check your email", waiting)
        self.assertIn("data-awaiting-earlier-link", waiting)

        other_device = Client()
        with self.captureOnCommitCallbacks(execute=True):
            other_device.post(self.confirm_path("visitor@example.com"))
        account = User.objects.get(email="visitor@example.com")
        registrations = CourseRegistration.objects.filter(user=account)
        self.assertEqual(
            {r.campaign_id for r in registrations},
            {self.campaign.pk, self.second["campaign"].pk},
        )
        self.assertTrue(all(r.email_confirmed for r in registrations))
        self.assertFalse(
            PendingCourseRegistration.objects.filter(completed_at__isnull=True).exists()
        )
        self.assertEqual(self.address("visitor@example.com").confirmed_by, "pending_link")
        self.assertEqual(self.mails(REGISTERED, "visitor@example.com").count(), 2)

        # A later course, from a browser nobody signed in on: no email to
        # confirm, registered at once on the account, and nobody signed in.
        later = Client()
        self.submit(later, self.third["action"], self.third["page"], "visitor@example.com")
        third = CourseRegistration.objects.get(campaign=self.third["campaign"])
        self.assertTrue(third.email_confirmed)
        self.assertEqual(third.user, account)
        self.assertEqual(self.mails(PENDING, "visitor@example.com").count(), 1)
        self.assertEqual(self.mails(REGISTERED, "visitor@example.com").count(), 3)
        self.assertNotIn("_auth_user_id", later.session)
        self.assertIn("You&#x27;re registered for", later.get(self.third["page"]).content.decode())

    def test_an_unproven_submit_is_not_newsletter_consent(self):
        account = self.member("consent@example.com", newsletter_subscribed=False)
        EmailVerification.objects.create(
            email_normalized="consent@example.com", confirmed_at=timezone.now()
        )
        self.submit(Client(), self.action, self.page, "consent@example.com")
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.accepted_newsletter)
        account.refresh_from_db()
        self.assertFalse(account.newsletter_subscribed)
        # The existing profile is not overwritten either.
        self.assertEqual(account.learner_profile.country, "Canada")

    def test_application_stays_pending_review_when_registered_at_once(self):
        self.make_application()
        self.member("applicant@example.com", newsletter_subscribed=True)
        EmailVerification.objects.create(
            email_normalized="applicant@example.com", confirmed_at=timezone.now()
        )
        self.submit(
            Client(),
            self.action,
            self.page,
            "applicant@example.com",
            experience="Five years of Python.",
            motivation="Build agents.",
            prereq_python="on",
            accepted_nebius_sharing="on",
        )
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)

    def test_a_member_link_also_completes_a_waiting_new_visitor_signup(self):
        account = self.member("both@example.com", newsletter_subscribed=True)
        member = Client()
        member.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            member.post(self.action, {"page": self.page})
        self.submit(Client(), self.second["action"], self.second["page"], "both@example.com")
        self.assertFalse(self.mails(PENDING, "both@example.com").exists())
        registration = CourseRegistration.objects.get(campaign=self.campaign)
        with self.captureOnCommitCallbacks(execute=True):
            Client().get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        second = CourseRegistration.objects.get(campaign=self.second["campaign"])
        self.assertTrue(second.email_confirmed)
        self.assertEqual(second.user, account)

    def test_resend_on_a_waiting_signup_sends_its_own_link(self):
        browser = Client()
        self.submit(browser, self.action, self.page, "resend@example.com")
        self.submit(browser, self.second["action"], self.second["page"], "resend@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            browser.post(self.second["action"], {"page": self.second["page"], "action": "resend"})
        self.assertEqual(self.mails(PENDING, "resend@example.com").count(), 2)


class AddressLockTests(EmailIdentityBase):
    def test_claims_follow_the_address_state(self):
        from django.db import transaction

        now = timezone.now()
        claim = email_verification.claim
        with transaction.atomic():
            row, decision = claim(" Mixed@Example.com ", now)
            self.assertEqual(row.email_normalized, "mixed@example.com")
            self.assertEqual(decision, email_verification.REQUEST)
            self.assertEqual(row.requested_at, now)
            later = now + timedelta(hours=1)
            self.assertEqual(claim("mixed@example.com", later)[1], email_verification.AWAITING)
            next_day = now + timedelta(days=2)
            row, decision = claim("mixed@example.com", next_day)
            self.assertEqual(decision, email_verification.REQUEST)
            self.assertEqual(row.requested_at, next_day)
        email_verification.confirm_address("mixed@example.com", method="registration_link")
        with transaction.atomic():
            self.assertEqual(claim("mixed@example.com")[1], email_verification.CONFIRMED)
        self.assertEqual(EmailVerification.objects.count(), 1)

    def test_a_claim_is_one_statement_in_every_state(self):
        from django.db import transaction
        from django.test.utils import CaptureQueriesContext

        with transaction.atomic():
            with CaptureQueriesContext(connection) as queries:
                email_verification.claim("first@example.com")
        # One upsert (intake 921b7eb3): first contact, awaiting, confirmed.
        self.assertEqual(len(queries), 1, [q["sql"] for q in queries.captured_queries])
        for _state in ("awaiting", "confirmed"):
            with transaction.atomic():
                with CaptureQueriesContext(connection) as queries:
                    email_verification.claim("first@example.com")
            self.assertEqual(len(queries), 1, [q["sql"] for q in queries.captured_queries])
            EmailVerification.objects.filter(email_normalized="first@example.com").update(
                confirmed_at=timezone.now()
            )


class BackfillTests(EmailIdentityBase):
    def seed(self):
        migration = importlib.import_module("courses.migrations.0059_backfill_email_verification")

        EmailVerification.objects.all().delete()
        migration.seed_email_verifications(global_apps, SimpleNamespace(connection=connection))

    def registration(self, email, campaign=None, **fields):
        registration = CourseRegistration.objects.create(
            campaign=campaign or self.campaign,
            email=email,
            name="X",
            **fields,
        )
        created_at = fields.get("created_at")
        if created_at is not None:
            CourseRegistration.objects.filter(pk=registration.pk).update(created_at=created_at)
        return registration

    def test_only_real_clicks_count_and_outstanding_requests_are_kept(self):
        window = datetime(2026, 10, 24, 19, 0, tzinfo=UTC)
        later = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        now = timezone.now()
        self.registration(
            "backfill@example.com", email_confirmed=True, email_confirmation_confirmed_at=window
        )
        self.registration(
            "mailchimp@example.com",
            email_confirmed=True,
            email_confirmation_confirmed_at=later,
            source="mc-20261126",
        )
        at_once = self.registration(
            "social@example.com", email_confirmed=True, email_confirmation_confirmed_at=later
        )
        CourseRegistration.objects.filter(pk=at_once.pk).update(created_at=later)
        clicked = self.registration(
            "cmp-click@example.com", email_confirmed=True, email_confirmation_confirmed_at=later
        )
        CourseRegistration.objects.filter(pk=clicked.pk).update(
            created_at=later - timedelta(hours=3)
        )
        self.registration(
            "site-click@example.com",
            email_confirmed=True,
            email_confirmation_confirmed_at=later,
            email_confirmation_sent_at=later - timedelta(minutes=5),
        )
        CourseRegistration.objects.filter(email_normalized="site-click@example.com").update(
            created_at=later
        )
        PendingCourseRegistration.objects.create(
            campaign=self.campaign,
            email="pending@example.com",
            email_normalized="pending@example.com",
            token_hash="a" * 64,
            expires_at=later + timedelta(days=7),
            completed_at=later,
        )
        sent = now - timedelta(hours=2)
        self.registration(
            "waiting@example.com",
            email_confirmed=False,
            email_confirmation_token="t",
            email_confirmation_sent_at=sent,
        )

        self.seed()

        confirmed = set(
            EmailVerification.objects.filter(confirmed_at__isnull=False).values_list(
                "email_normalized", flat=True
            )
        )
        self.assertEqual(
            confirmed, {"cmp-click@example.com", "site-click@example.com", "pending@example.com"}
        )
        waiting = EmailVerification.objects.get(email_normalized="waiting@example.com")
        self.assertIsNone(waiting.confirmed_at)
        self.assertEqual(waiting.requested_at, sent)
        self.assertFalse(EmailDelivery.objects.exists())
