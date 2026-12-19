"""Self-paced registration between cohorts and the rollover into the next one.

Owner decision 2026-12-09 (``courses.services.self_paced``): with no live
cohort the registration form asks one box (checked by default); a self-paced
start enrolls the learner in the family's self-paced edition; opening the next
cohort moves every confirmed, opted-in registration into it once; "Stay
self-paced" undoes that; self-paced learners never submit graded work.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from allauth.account.models import EmailAddress
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Enrollment,
    Homework,
    HomeworkState,
    Question,
    QuestionTypes,
    RegistrationCampaign,
    Submission,
)
from courses.models.cohort import DeliveryMode
from courses.models.learner_profile import LearnerProfile
from courses.models.project import Project, ProjectState, ProjectSubmission
from courses.services import email_verification, self_paced
from courses.services.registration_campaigns import open_new_cohort
from onboarding.tests.helpers import answered_member

WELCOME = "course-registered-self-paced"
ANNOUNCED = "course-cohort-announced"


@override_settings(REGISTRATION_REQUIRES_ACCOUNT=True)
class SelfPacedBase(TestCase):
    def setUp(self):
        mx = patch(
            "courses.email_validation._mx_records_for_domain",
            return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
        )
        mx.start()
        self.addCleanup(mx.stop)
        today = timezone.localdate()
        self.family = Course.objects.create(slug="pace-zoomcamp", title="Pace Zoomcamp")
        self.past = Cohort.objects.create(
            course=self.family,
            slug="pace-zoomcamp-2026",
            identifier="2026",
            title="Pace Zoomcamp 2026",
            description="x",
            year=2026,
            start_date=today - timedelta(days=200),
            end_date=today - timedelta(days=60),
            finished=True,
            registration_url="https://courses.datatalks.club/register/pace-zoomcamp/",
        )
        self.self_paced = Cohort.objects.create(
            course=self.family,
            slug="pace-zoomcamp-self-paced",
            identifier="self-paced",
            title="Pace Zoomcamp self-paced",
            description="x",
            year=2025,
            delivery_mode=DeliveryMode.SELF_PACED,
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="pace-zoomcamp", title="Pace Zoomcamp", current_course=None, is_active=True
        )
        self.page = reverse("course_family", args=[self.family.slug])
        self.action = reverse("registration_campaign", args=[self.campaign.slug])

    def member(self, email="member@example.com", *, course_email_proof=True):
        account = User.objects.create_user(username=email, email=email, password="pw")
        EmailAddress.objects.create(user=account, email=email, verified=True, primary=True)
        LearnerProfile.objects.update_or_create(
            user=account,
            defaults={
                "certificate_name": "Member Person",
                "country": "Canada",
                "region": "North America",
                "registration_role": CourseRegistration.Role.DATA_SCIENTIST,
                "profile_confirmed_at": timezone.now() - timedelta(days=1),
            },
        )
        if course_email_proof:
            email_verification.confirm_address(email, method="registration_link")
        return account

    def next_cohort(self, **extra):
        return Cohort.objects.create(
            course=self.family,
            slug="pace-zoomcamp-2027",
            identifier="2027",
            title="Pace Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=30),
            **extra,
        )

    def registration(self, email, *, confirmed=True, rollover=True, user=None, course=None):
        return CourseRegistration.objects.create(
            campaign=self.campaign,
            course=course,
            user=user,
            email=email,
            name="Someone",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.OTHER,
            email_confirmed=confirmed,
            rollover=rollover,
            status=CourseRegistration.Status.APPROVED,
        )

    def open_next(self, cohort):
        with self.captureOnCommitCallbacks(execute=True):
            open_new_cohort(self.campaign, cohort, actor_ref="system:test")


class RegistrationFormTests(SelfPacedBase):
    def test_form_asks_the_next_cohort_box_checked_by_default(self):
        self.client.force_login(answered_member(self.member()))
        page = self.client.get(self.page).content.decode()
        self.assertIn('name="rollover"', page)
        self.assertIn("Do you want to be enrolled in the next cohort?", page)
        box = page[page.index('name="rollover"') - 200 : page.index('name="rollover"') + 200]
        self.assertIn("checked", box)
        self.assertIn('name="intent" value="self_paced"', page)

    def test_new_visitor_form_asks_it_too(self):
        page = self.client.get(self.page).content.decode()
        self.assertIn('name="rollover"', page)

    def test_open_cohort_form_has_no_box(self):
        self.campaign.current_course = self.next_cohort()
        self.campaign.save()
        self.client.force_login(answered_member(self.member()))
        page = self.client.get(self.page).content.decode()
        self.assertNotIn('name="rollover"', page)

    def test_ctas_name_their_intent(self):
        page = self.client.get(self.page).content.decode()
        self.assertIn('href="#register-self_paced"', page)
        self.assertIn('href="#register-notify"', page)
        self.assertIn('id="register-self_paced"', page)
        self.assertIn('id="register-notify"', page)
        # Off the page, the campaign link keeps the intent through its 301.
        response = self.client.get(f"{self.action}?intent=notify")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], f"{self.page}?intent=notify#register")
        notify = self.client.get(f"{self.page}?intent=notify").content.decode()
        self.assertIn('name="intent" value="notify"', notify)
        self.assertIn("Notify me about the next cohort", notify)

    def test_notify_cta_registers_without_self_paced_enrollment(self):
        account = self.member()
        self.client.force_login(answered_member(account))
        page = self.client.get(f"{self.page}?intent=notify").content.decode()
        self.assertIn('name="intent" value="notify"', page)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                self.action,
                {
                    "page": self.page,
                    "intent": "notify",
                    "rollover": "on",
                    "accepted_newsletter": "on",
                },
            )
        registration = CourseRegistration.objects.get()
        self.assertTrue(registration.rollover)
        self.assertFalse(Enrollment.objects.filter(student=account).exists())

    def test_self_paced_only_family_asks_to_be_told(self):
        self.past.delete()
        self.assertEqual(
            self_paced.rollover_label(self.campaign), "Tell me if a live cohort is announced"
        )


class SelfPacedRegistrationTests(SelfPacedBase):
    def test_member_starts_self_paced(self):
        account = self.member()
        self.client.force_login(answered_member(account))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.action,
                {
                    "page": self.page,
                    "rollover": "on",
                    "intent": "self_paced",
                    "accepted_newsletter": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get()
        self.assertIsNone(registration.course)
        self.assertTrue(registration.rollover)
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())
        delivery = EmailDelivery.objects.get(template_key=WELCOME)
        self.assertEqual(delivery.recipient_email, "member@example.com")
        self.assertFalse(EmailDelivery.objects.filter(template_key="course-registered").exists())
        done = self.client.get(self.page).content.decode()
        self.assertIn("Start module 1", done)

    def test_notify_only_has_no_enrollment(self):
        account = self.member()
        self.client.force_login(answered_member(account))
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                self.action, {"page": self.page, "intent": "notify", "accepted_newsletter": "on"}
            )
        registration = CourseRegistration.objects.get()
        self.assertFalse(registration.rollover)  # the box was left unticked
        self.assertFalse(Enrollment.objects.filter(student=account).exists())
        self.assertTrue(EmailDelivery.objects.filter(template_key="course-registered").exists())

    def test_reregistering_resets_a_past_cohort_row(self):
        account = self.member()
        old = self.registration("member@example.com", user=account, course=self.past)
        self.client.force_login(answered_member(account))
        page = self.client.get(self.page).content.decode()
        self.assertIn('name="rollover"', page)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.action,
                {
                    "page": self.page,
                    "rollover": "on",
                    "intent": "self_paced",
                    "accepted_newsletter": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(CourseRegistration.objects.count(), 1)
        old.refresh_from_db()
        self.assertIsNone(old.course)
        self.assertTrue(old.rollover)
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())
        self.assertTrue(EmailDelivery.objects.filter(template_key=WELCOME).exists())

    def test_finished_card_continues_self_paced(self):
        account = self.member(course_email_proof=False)
        Enrollment.objects.create(student=account, course=self.past)
        self.client.force_login(answered_member(account))
        home = self.client.get("/").content.decode()
        self.assertIn("Continue self-paced and join the next cohort", home)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("continue_self_paced", args=[self.past.pk]), {"next": "/"}
            )
        self.assertEqual(response.status_code, 302)
        registration = CourseRegistration.objects.get()
        self.assertIsNone(registration.course)
        self.assertTrue(registration.rollover)
        self.assertTrue(registration.email_confirmed)
        self.assertFalse(registration.email_confirmation_token)
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key__in=["course-registration-confirmation", "onboarding-verify"]
            ).exists()
        )
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())
        home = self.client.get("/").content.decode()
        self.assertIn("Pace Zoomcamp · Self-paced", home)
        self.assertIn("On the list for the next cohort", home)

    def test_finished_card_resolves_an_existing_pending_registration_for_verified_member(self):
        from courses.registration_confirmation import issue_confirmation_token

        account = self.member(course_email_proof=False)
        pending = self.registration(account.email, user=account, confirmed=False, rollover=False)
        issue_confirmation_token(pending)
        Enrollment.objects.create(student=account, course=self.past)
        self.client.force_login(answered_member(account))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                reverse("continue_self_paced", args=[self.past.pk]), {"next": "/"}
            )

        self.assertEqual(response.status_code, 302)
        pending.refresh_from_db()
        self.assertTrue(pending.email_confirmed)
        self.assertTrue(pending.rollover)
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())
        self.assertFalse(
            EmailDelivery.objects.filter(
                template_key__in=["course-registration-confirmation", "onboarding-verify"]
            ).exists()
        )


class RolloverTests(SelfPacedBase):
    def test_rollover_moves_confirmed_rows_once(self):
        account = self.member("in@example.com")
        moved = self.registration("in@example.com", user=account)
        unconfirmed = self.registration("unconfirmed@example.com", confirmed=False)
        opted_out = self.registration("out@example.com", rollover=False)
        cohort = self.next_cohort()
        self.open_next(cohort)

        moved.refresh_from_db()
        self.assertEqual(moved.course, cohort)
        self.assertIsNotNone(moved.rolled_over_at)
        self.assertTrue(Enrollment.objects.filter(student=account, course=cohort).exists())
        unconfirmed.refresh_from_db()
        opted_out.refresh_from_db()
        # An unconfirmed row is attached as before, but never rolled over.
        self.assertIsNone(unconfirmed.rolled_over_at)
        self.assertIsNone(opted_out.course)
        mails = EmailDelivery.objects.filter(template_key=ANNOUNCED)
        self.assertEqual([m.recipient_email for m in mails], ["in@example.com"])
        context = mails.get().context_data
        self.assertEqual(context["cohort_year"], "2027")
        self.assertIn("/courses/self-paced/stay/", context["stay_self_paced_url"])

        # Idempotent: a second run creates and sends nothing new.
        with self.captureOnCommitCallbacks(execute=True):
            self_paced.run_rollover(self.campaign.pk, cohort.pk)
        self.assertEqual(EmailDelivery.objects.filter(template_key=ANNOUNCED).count(), 1)
        self.assertEqual(Enrollment.objects.filter(course=cohort).count(), 1)

    def test_a_later_rerun_with_a_newly_signed_opt_out_link_sends_nothing(self):
        # The opt-out token is timestamped, so a rerun in a later second signs
        # a different link; the stored delivery must still answer for the key.
        self.registration("in@example.com", user=self.member("in@example.com"))
        cohort = self.next_cohort()
        self.open_next(cohort)
        with (
            patch.object(self_paced, "opt_out_token", return_value="signed-a-second-later"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self_paced.run_rollover(self.campaign.pk, cohort.pk)
        self.assertEqual(EmailDelivery.objects.filter(template_key=ANNOUNCED).count(), 1)

    def test_excluded_campaign_is_never_rolled_over(self):
        self.campaign.slug = "production-ai-agents-generative-media"
        self.campaign.save()
        self.registration("in@example.com", user=self.member("in@example.com"))
        cohort = self.next_cohort()
        self.open_next(cohort)
        self.assertFalse(Enrollment.objects.filter(course=cohort).exists())
        self.assertFalse(EmailDelivery.objects.filter(template_key=ANNOUNCED).exists())

    def test_application_campaign_files_a_pending_application(self):
        self.campaign.requires_approval = True
        self.campaign.save()
        account = self.member("applicant@example.com")
        row = self.registration("applicant@example.com", user=account)
        cohort = self.next_cohort()
        self.open_next(cohort)
        row.refresh_from_db()
        self.assertEqual(row.course, cohort)
        self.assertEqual(row.status, CourseRegistration.Status.PENDING)
        self.assertFalse(Enrollment.objects.filter(course=cohort).exists())
        delivery = EmailDelivery.objects.get(template_key=ANNOUNCED)
        self.assertTrue(delivery.context_data["requires_approval"])

    def test_stay_self_paced_link(self):
        account = self.member("in@example.com")
        row = self.registration("in@example.com", user=account)
        Enrollment.objects.create(student=account, course=self.self_paced)
        cohort = self.next_cohort()
        self.open_next(cohort)
        url = EmailDelivery.objects.get(template_key=ANNOUNCED).context_data["stay_self_paced_url"]
        path = url[url.index("/courses/") :]
        # A mail scanner's GET changes nothing.
        self.assertContains(self.client.get(path), "Stay self-paced")
        self.assertTrue(Enrollment.objects.filter(student=account, course=cohort).exists())
        self.assertContains(self.client.post(path), "You're self-paced")
        row.refresh_from_db()
        self.assertIsNone(row.course)
        self.assertFalse(row.rollover)
        self.assertFalse(Enrollment.objects.filter(student=account, course=cohort).exists())
        self.assertTrue(Enrollment.objects.filter(student=account, course=self.self_paced).exists())

    def test_my_course_toggle(self):
        account = self.member("in@example.com")
        row = self.registration("in@example.com", user=account)
        self.client.force_login(answered_member(account))
        response = self.client.post(
            reverse("self_paced_rollover", args=[row.pk]), {"action": "off", "next": "/"}
        )
        self.assertEqual(response.status_code, 302)
        row.refresh_from_db()
        self.assertFalse(row.rollover)
        other = self.member("other@example.com")
        self.client.force_login(answered_member(other))
        response = self.client.post(reverse("self_paced_rollover", args=[row.pk]), {"action": "on"})
        self.assertEqual(response.status_code, 404)


class PracticeModeTests(SelfPacedBase):
    def setUp(self):
        super().setUp()
        self.account = self.member()
        Enrollment.objects.create(student=self.account, course=self.self_paced)
        self.live = self.next_cohort()
        self.live.start_date = timezone.localdate() - timedelta(days=1)
        self.live.save()
        self.homework = Homework.objects.create(
            course=self.live,
            title="Homework 1",
            description="x",
            due_date=timezone.now() + timedelta(days=7),
            state=HomeworkState.OPEN.value,
            slug="hw1",
        )
        self.question = Question.objects.create(
            homework=self.homework,
            text="Anything?",
            question_type=QuestionTypes.FREE_FORM.value,
        )
        self.client.force_login(answered_member(self.account))

    def homework_url(self):
        return reverse("cohort_homework", args=[self.family.slug, self.live.identifier, "hw1"])

    def test_self_paced_learner_cannot_submit_homework(self):
        page = self.client.get(self.homework_url())
        self.assertContains(page, "Practice mode. Graded submissions open when the next cohort")
        self.assertNotContains(page, "Save submission")
        response = self.client.post(self.homework_url(), {f"answer_{self.question.pk}": "x"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(Submission.objects.exists())
        self.assertFalse(Enrollment.objects.filter(course=self.live).exists())

    def test_self_paced_learner_cannot_submit_a_project(self):
        project = Project.objects.create(
            course=self.live,
            slug="project-1",
            title="Project 1",
            submission_due_date=timezone.now() + timedelta(days=7),
            peer_review_due_date=timezone.now() + timedelta(days=14),
            state=ProjectState.COLLECTING_SUBMISSIONS.value,
        )
        url = reverse("cohort_project", args=[self.family.slug, self.live.identifier, project.slug])
        page = self.client.get(url)
        self.assertContains(page, "Practice mode.")
        response = self.client.post(url, {"github_link": "https://github.com/a/b"})
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProjectSubmission.objects.exists())
        self.assertFalse(Enrollment.objects.filter(course=self.live).exists())

    def test_rolled_over_learner_is_told_when_submissions_open(self):
        upcoming = Cohort.objects.create(
            course=self.family,
            slug="pace-zoomcamp-2028",
            identifier="2028",
            title="Pace Zoomcamp 2028",
            description="x",
            year=2028,
            start_date=timezone.localdate() + timedelta(days=20),
        )
        Enrollment.objects.create(student=self.account, course=upcoming)
        notice = self_paced.practice_notice(self.account, self.self_paced)
        self.assertTrue(notice.startswith("You're in the 2028 cohort. Submissions open "))

    def test_live_learner_submits_as_usual(self):
        Enrollment.objects.create(student=self.account, course=self.live)
        self.assertEqual(self_paced.practice_notice(self.account, self.live), "")


class EmailRenderTests(TestCase):
    def test_both_emails_render_their_copy(self):
        welcome = render_delivery(
            EmailDelivery(template_key=WELCOME, recipient_email="a@example.com"),
            {
                "user_name": "Ada",
                "course_title": "LLM Zoomcamp",
                "start_url": "https://datatalks.club/courses/llm-zoomcamp/intro",
                "rollover": True,
            },
        )
        self.assertIn("Start module 1", welcome.body_html)
        self.assertIn("we&#x27;ll move you into it", welcome.body_html.replace("'", "&#x27;"))
        announced = render_delivery(
            EmailDelivery(template_key=ANNOUNCED, recipient_email="a@example.com"),
            {
                "user_name": "Ada",
                "course_title": "LLM Zoomcamp",
                "cohort_year": "2027",
                "start_date": "June 1, 2027",
                "course_url": "https://datatalks.club/courses/llm-zoomcamp/2027",
                "stay_self_paced_url": "https://datatalks.club/courses/self-paced/stay/x/",
                "requires_approval": False,
            },
        )
        self.assertIn("2027", announced.subject)
        self.assertIn("Stay self-paced", announced.body_html)
        self.assertIn("June 1, 2027", announced.body_html)
