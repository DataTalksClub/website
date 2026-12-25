"""A registration made under one address is claimed by the account signed in with another.

The learner registered (and was approved) as ``a@``; they sign in as ``b@``
and hit the approval wall.  The claim sends a link to ``a@``; opening it
while signed in as ``b@`` moves the registration, with its review state, to
that account.  Rules: ``_docs/runbooks/registration-claim.md``.
"""

from __future__ import annotations

import re
from datetime import timedelta

from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from core.models import AuditEvent
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Enrollment,
    Homework,
    HomeworkState,
    RegistrationCampaign,
    Submission,
)
from courses.models.registration_claim import RegistrationClaim
from courses.registration_wall import (
    registration_wall_blocks_user,
    registration_wall_status_for_user,
)
from courses.services import registration_claim as claims

A = "first@example.com"
B = "second@example.com"
APPROVED = CourseRegistration.Status.APPROVED
PENDING = CourseRegistration.Status.PENDING


class RegistrationClaimBase(TestCase):
    def setUp(self):
        self.family = Course.objects.create(slug="claim-zoomcamp", title="Claim Zoomcamp")
        self.cohort = Cohort.objects.create(
            course=self.family,
            slug="claim-zoomcamp-2027",
            title="Claim Zoomcamp 2027",
            description="x",
            year=2027,
            requires_registration_approval=True,
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="claim-zoomcamp",
            title="Claim Zoomcamp",
            current_course=self.cohort,
            requires_approval=True,
            is_active=True,
        )
        self.account = self.make_account(B)
        self.form_url = reverse("registration_claim")

    def make_account(self, email: str, **extra) -> User:
        user = User.objects.create_user(username=email, email=email, password="pw", **extra)
        EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)
        return user

    def register(self, email: str, *, status=APPROVED, user=None, campaign=None, **extra):
        return CourseRegistration.objects.create(
            campaign=campaign or self.campaign,
            user=user,
            email=email,
            name="Learner",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=status,
            email_confirmed=True,
            **extra,
        )

    def request_link(self, email: str = A, user: User | None = None) -> str:
        """Ask for the link as ``user`` and return the token from the email sent to ``email``."""

        user = user or self.account
        self.assertEqual(claims.request_claim(user, email), claims.ACCEPTED)
        url = (
            EmailDelivery.objects.filter(template_key=claims.CLAIM_PURPOSE, recipient_email=email)
            .order_by("-pk")
            .values_list("context_data__confirm_url", flat=True)
            .first()
        )
        self.assertIsNotNone(url)
        return url.rstrip("/").rsplit("/", 1)[1]

    def claim_mails(self, email: str = A) -> int:
        return EmailDelivery.objects.filter(
            template_key=claims.CLAIM_PURPOSE, recipient_email=email
        ).count()


class ClaimHappyPathTests(RegistrationClaimBase):
    def test_wall_blocks_the_other_account_until_the_claim_moves_the_approval(self) -> None:
        registration = self.register(A)
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.account))

        token = self.request_link()
        result = claims.complete_claim(token, self.account)

        self.assertEqual(result.state, claims.COMPLETED)
        registration.refresh_from_db()
        self.assertEqual(registration.email_normalized, B)
        self.assertEqual(registration.user_id, self.account.pk)
        self.assertEqual(registration.status, APPROVED)
        self.assertEqual(registration.course_id, self.cohort.pk)
        self.assertFalse(registration_wall_blocks_user(self.cohort, self.account))
        self.assertEqual(registration_wall_status_for_user(self.cohort, self.account), APPROVED)

    def test_browser_flow_from_the_form_to_an_open_homework(self) -> None:
        self.register(A)
        homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            description="x",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
        )
        homework_url = reverse("homework", args=[self.cohort.slug, homework.slug])
        self.client.force_login(self.account)
        walled = self.client.get(homework_url, follow=True)
        self.assertContains(walled, "Approval required to enroll")
        self.assertContains(walled, self.form_url)

        with self.captureOnCommitCallbacks(execute=True):
            sent = self.client.post(self.form_url, {"email": "First@Example.com "})
        self.assertContains(sent, "Check your inbox")
        url = EmailDelivery.objects.get(
            template_key=claims.CLAIM_PURPOSE, recipient_email=A
        ).context_data["confirm_url"]
        path = "/" + url.split("/", 3)[3]

        preview = self.client.get(path)
        self.assertContains(preview, "Move to this account")
        self.assertContains(preview, "Claim Zoomcamp")
        # Opening the link alone moves nothing (mail scanners follow links).
        self.assertTrue(CourseRegistration.objects.filter(email_normalized=A).exists())

        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(path)
        self.assertContains(done, "Your registration is on this account")
        self.assertContains(done, "Claim Zoomcamp: approved")

        opened = self.client.get(homework_url, follow=True)
        self.assertEqual(opened.status_code, 200)
        self.assertNotContains(opened, "Approval required to enroll")
        self.assertNotContains(opened, "Application pending review")

    def test_every_registration_under_the_address_moves_with_its_own_status(self) -> None:
        other = RegistrationCampaign.objects.create(slug="other", title="Other", is_active=True)
        approved = self.register(A)
        pending = self.register(A, status=PENDING, campaign=other)

        result = claims.complete_claim(self.request_link(), self.account)

        self.assertEqual({row.pk for row in result.registrations}, {approved.pk, pending.pk})
        pending.refresh_from_db()
        self.assertEqual((pending.email_normalized, pending.status), (B, PENDING))

    def test_an_empty_account_made_by_the_registration_does_not_stop_the_claim(self) -> None:
        shell = self.make_account(A)
        registration = self.register(A, user=shell)

        result = claims.complete_claim(self.request_link(), self.account)

        self.assertEqual(result.state, claims.COMPLETED)
        registration.refresh_from_db()
        self.assertEqual(registration.user_id, self.account.pk)
        self.assertTrue(User.objects.filter(pk=shell.pk).exists())

    def test_completion_is_audited_without_addresses(self) -> None:
        registration = self.register(A)
        claims.complete_claim(self.request_link(), self.account)

        event = AuditEvent.objects.get(action="courses.registration_claim.completed")
        self.assertEqual(event.actor_id, self.account.pk)
        self.assertEqual(event.outcome, AuditEvent.Outcome.SUCCEEDED)
        self.assertEqual(event.changes["moved_registration_ids"], [registration.pk])
        self.assertNotIn("example.com", str(event.changes) + event.target_label)
        claim = RegistrationClaim.objects.get()
        self.assertEqual(claim.outcome, RegistrationClaim.Outcome.COMPLETED)
        self.assertEqual(claim.moved_registration_ids, [registration.pk])


class ClaimTokenTests(RegistrationClaimBase):
    def test_wrong_token_moves_nothing(self) -> None:
        registration = self.register(A)
        self.request_link()

        result = claims.complete_claim("not-the-token", self.account)

        self.assertEqual(result.state, claims.INVALID)
        registration.refresh_from_db()
        self.assertEqual(registration.email_normalized, A)
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.account))

    def test_expired_token_moves_nothing(self) -> None:
        registration = self.register(A)
        token = self.request_link()

        later = timezone.now() + claims.CLAIM_TTL + timedelta(minutes=1)
        result = claims.complete_claim(token, self.account, now=later)

        self.assertEqual(result.state, claims.EXPIRED)
        registration.refresh_from_db()
        self.assertEqual(registration.email_normalized, A)

    def test_link_works_once(self) -> None:
        self.register(A)
        token = self.request_link()
        claims.complete_claim(token, self.account)
        again = self.register(A, status=PENDING)

        result = claims.complete_claim(token, self.account)

        self.assertEqual(result.state, claims.COMPLETED)
        self.assertEqual(result.registrations, [])
        self.assertFalse(result.just_completed)
        self.client.force_login(self.account)
        page = self.client.post(reverse("registration_claim_confirm", args=[token]))
        self.assertContains(page, "This link was already used")
        again.refresh_from_db()
        self.assertEqual(again.email_normalized, A)

    def test_link_is_bound_to_the_account_that_asked(self) -> None:
        registration = self.register(A)
        token = self.request_link()
        thief = self.make_account("third@example.com")

        result = claims.complete_claim(token, thief)

        self.assertEqual(result.state, claims.WRONG_ACCOUNT)
        registration.refresh_from_db()
        self.assertEqual(registration.email_normalized, A)
        self.assertTrue(registration_wall_blocks_user(self.cohort, thief))

    def test_confirm_page_needs_a_signed_in_account(self) -> None:
        registration = self.register(A)
        path = reverse("registration_claim_confirm", args=[self.request_link()])

        for response in (self.client.get(path), self.client.post(path)):
            self.assertEqual(response.status_code, 302)
            self.assertIn("/accounts/login/", response["Location"])
        registration.refresh_from_db()
        self.assertEqual(registration.email_normalized, A)

    def test_confirm_page_states(self) -> None:
        self.register(A)
        token = self.request_link()
        thief = self.make_account("third@example.com")
        self.client.force_login(thief)
        other = self.client.get(reverse("registration_claim_confirm", args=[token]))
        self.assertContains(other, "This link is for another account")
        self.assertNotContains(other, A)
        self.client.force_login(self.account)
        bad = self.client.get(reverse("registration_claim_confirm", args=["nope"]))
        self.assertContains(bad, "This link does not work")


class ClaimOwnershipTests(RegistrationClaimBase):
    def test_address_with_an_account_that_has_coursework_is_refused(self) -> None:
        owner = self.make_account(A)
        registration = self.register(A, user=owner)
        homework = Homework.objects.create(
            course=self.cohort,
            slug="hw1",
            title="Homework 1",
            description="x",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
        )
        enrollment = Enrollment.objects.create(student=owner, course=self.cohort)
        Submission.objects.create(homework=homework, student=owner, enrollment=enrollment)
        token = self.request_link()

        result = claims.complete_claim(token, self.account)

        self.assertEqual(result.state, claims.REFUSED)
        registration.refresh_from_db()
        self.assertEqual((registration.email_normalized, registration.user_id), (A, owner.pk))
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.account))
        self.assertFalse(registration_wall_blocks_user(self.cohort, owner))
        event = AuditEvent.objects.get(action="courses.registration_claim.refused")
        self.assertEqual(event.outcome, AuditEvent.Outcome.DENIED)
        self.client.force_login(self.account)
        page = self.client.post(reverse("registration_claim_confirm", args=[token]))
        self.assertContains(page, "That address has its own account")

    def test_staff_account_registrations_are_never_moved(self) -> None:
        staff = self.make_account(A, is_staff=True)
        registration = self.register(A, user=staff)

        result = claims.complete_claim(self.request_link(), self.account)

        self.assertEqual(result.state, claims.REFUSED)
        registration.refresh_from_db()
        self.assertEqual(registration.user_id, staff.pk)

    def test_account_that_applied_again_takes_the_first_approval(self) -> None:
        first = self.register(A)
        second = self.register(B, status=PENDING, user=self.account, course=None)
        CourseRegistration.objects.filter(pk=second.pk).update(course=None)

        result = claims.complete_claim(self.request_link(), self.account)

        self.assertEqual(result.state, claims.COMPLETED)
        second.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((second.status, second.course_id), (APPROVED, self.cohort.pk))
        self.assertEqual((first.email_normalized, first.status), (A, APPROVED))
        self.assertFalse(registration_wall_blocks_user(self.cohort, self.account))

    def test_account_already_registered_keeps_its_row_and_gains_nothing(self) -> None:
        self.register(A, status=PENDING)
        own = self.register(B, status=CourseRegistration.Status.REJECTED, user=self.account)

        result = claims.complete_claim(self.request_link(), self.account)

        self.assertEqual(result.registrations, [])
        self.assertEqual(result.already_registered, ["Claim Zoomcamp"])
        own.refresh_from_db()
        self.assertEqual(own.status, CourseRegistration.Status.REJECTED)
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.account))


class ClaimNoApprovalLeakTests(RegistrationClaimBase):
    def test_asking_alone_grants_nothing(self) -> None:
        registration = self.register(A)

        self.request_link()

        registration.refresh_from_db()
        self.assertEqual((registration.email_normalized, registration.user_id), (A, None))
        self.assertTrue(registration_wall_blocks_user(self.cohort, self.account))

    def test_answer_is_the_same_with_and_without_a_registration(self) -> None:
        self.register(A)
        self.client.force_login(self.account)

        with self.captureOnCommitCallbacks(execute=True):
            known = self.client.post(self.form_url, {"email": A})
            unknown = self.client.post(self.form_url, {"email": "nobody@example.com"})

        def page(response, email: str) -> str:
            html = response.content.decode().replace(email, "X")
            return re.sub(r'value="[A-Za-z0-9]{64}"', "", html)

        self.assertEqual(known.status_code, unknown.status_code)
        self.assertEqual(page(known, A), page(unknown, "nobody@example.com"))
        self.assertEqual(self.claim_mails(A), 1)
        self.assertEqual(self.claim_mails("nobody@example.com"), 0)
        self.assertEqual(
            RegistrationClaim.objects.get(email_normalized="nobody@example.com").outcome,
            RegistrationClaim.Outcome.NOT_SENT,
        )

    def test_a_not_sent_claim_has_no_usable_link(self) -> None:
        claims.request_claim(self.account, A)
        claim = RegistrationClaim.objects.get()
        self.assertEqual(claim.outcome, RegistrationClaim.Outcome.NOT_SENT)
        self.assertEqual(claims.link_state(claim, self.account), claims.INVALID)

    def test_own_address_is_not_a_claim(self) -> None:
        self.assertEqual(
            claims.request_claim(self.account, " Second@Example.com"), claims.OWN_ADDRESS
        )
        self.assertFalse(RegistrationClaim.objects.exists())

    def test_form_needs_a_signed_in_account(self) -> None:
        response = self.client.post(self.form_url, {"email": A})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(RegistrationClaim.objects.exists())

    def test_account_request_limit(self) -> None:
        self.register(A)
        for index in range(claims.ACCOUNT_HOURLY_LIMIT):
            self.assertEqual(
                claims.request_claim(self.account, f"try{index}@example.com"), claims.ACCEPTED
            )

        self.assertEqual(claims.request_claim(self.account, A), claims.RATE_LIMITED)
        self.assertEqual(self.claim_mails(A), 0)
        self.client.force_login(self.account)
        self.assertEqual(self.client.post(self.form_url, {"email": A}).status_code, 429)

    def test_one_address_gets_a_bounded_number_of_emails_a_day(self) -> None:
        self.register(A)
        for index in range(claims.ADDRESS_DAILY_LIMIT + 2):
            asker = self.make_account(f"asker{index}@example.com")
            self.assertEqual(claims.request_claim(asker, A), claims.ACCEPTED)

        self.assertEqual(self.claim_mails(A), claims.ADDRESS_DAILY_LIMIT)


class ClaimEntryPointTests(RegistrationClaimBase):
    def test_wall_and_account_settings_link_to_the_form(self) -> None:
        self.client.force_login(self.account)
        cohort_page = self.client.get(
            reverse(
                "cohort",
                kwargs={
                    "course_slug": self.family.slug,
                    "cohort_identifier": self.cohort.identifier,
                },
            )
        )
        self.assertContains(cohort_page, "Registered with a different email?")
        self.assertContains(cohort_page, self.form_url)
        settings_page = self.client.get(reverse("account_settings"))
        self.assertContains(settings_page, "data-registration-claim-link")
        self.assertContains(settings_page, self.form_url)

    def test_form_page_names_the_signed_in_account(self) -> None:
        self.client.force_login(self.account)
        page = self.client.get(self.form_url)
        self.assertContains(page, "Registered with a different email?")
        self.assertContains(page, B)
        self.assertContains(page, "Send me the link")


class ClaimReportTests(RegistrationClaimBase):
    def test_report_counts_approved_registrations_without_a_usable_account(self) -> None:
        from io import StringIO

        from django.core.management import call_command

        self.register("nobody@example.com")
        shell = User(username="shell", email="shell@example.com")
        shell.set_unusable_password()
        shell.save()
        self.register("shell@example.com", user=shell)
        self.register(B, user=self.account)
        self.register("waiting@example.com", status=PENDING)

        out = StringIO()
        call_command("registration_claim_report", stdout=out)
        report = out.getvalue()

        self.assertIn("  approved registrations: 3\n", report)
        self.assertIn("  address matches no account: 1\n", report)
        self.assertIn("  address matches only accounts with no sign-in method: 1\n", report)
        self.assertIn("  claim-zoomcamp: 3 / 1 / 1\n", report)
        self.assertNotIn("example.com", report)
