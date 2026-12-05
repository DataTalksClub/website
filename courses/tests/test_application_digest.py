"""The daily operator digest that replaced the per-application notice.

Mirror of CMP's ``registration-digest-operator``: a new application sends
operators nothing; once per Berlin day from 09:00 every operator gets one
email grouping the new pending applications by course, with counts and one
review link per course. Empty periods send nothing, and re-runs never resend.
"""

from datetime import UTC, datetime, timedelta
from io import StringIO

from community_base.jobs.registry import registered_schedules
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from community_base.mail.service import MailError
from django.core.management import call_command
from django.test import override_settings

from accounts.models import User
from courses.application_digest_jobs import APPLICATION_DIGEST_SCHEDULE
from courses.models import ApplicationDigest, Cohort, CourseRegistration, RegistrationCampaign
from courses.services.application_notifications import (
    send_application_digest,
    send_scheduled_application_digest,
)
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from courses.tests.test_application_notifications import (
    application_payload,
    enable_approval,
)

DIGEST_PURPOSE = "application-digest-operator"
#: 09:30 Berlin (CET, UTC+1) on a winter day.
MORNING = datetime(2026, 12, 5, 8, 30, tzinfo=UTC)


def digest_deliveries():
    return EmailDelivery.objects.filter(purpose=DIGEST_PURPOSE)


@override_settings(
    APPLICATION_NOTIFICATION_OPERATORS=["ops@example.com"],
    PUBLIC_BASE_URL="https://courses.example.com",
)
class ApplicationDigestTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
        enable_approval(self.campaign)
        self.media_course = Cohort.objects.create(
            slug="media-agents-2027",
            title="Media Agents 2027",
            description="Media course",
        )
        self.media_campaign = RegistrationCampaign.objects.create(
            slug="media-agents",
            title="Media Agents",
            edition_label="2027 cohort",
            current_course=self.media_course,
            requires_approval=True,
        )
        self.open_course = Cohort.objects.create(
            slug="open-course-2027", title="Open Course 2027", description="Open"
        )
        self.open_campaign = RegistrationCampaign.objects.create(
            slug="open-course",
            title="Open Course",
            edition_label="2027 cohort",
            current_course=self.open_course,
        )
        self.counter = 0

    def application(self, campaign, created_at, *, status=None, confirmed=True):
        self.counter += 1
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            course=campaign.current_course,
            email=f"applicant{self.counter}@example.com",
            name=f"Applicant {self.counter}",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.ML_ENGINEER,
            status=status or CourseRegistration.Status.PENDING,
            email_confirmed=confirmed,
        )
        CourseRegistration.objects.filter(pk=registration.pk).update(created_at=created_at)
        return registration

    def test_new_application_sends_operators_no_email(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.campaign_url(), application_payload())
        self.assertEqual(response.status_code, 200)

        self.assertEqual(CourseRegistration.objects.get().status, CourseRegistration.Status.PENDING)
        self.assertFalse(
            EmailDelivery.objects.filter(
                recipient_email__in=["alexey@datatalks.club", "ops@example.com"]
            ).exists()
        )
        self.assertFalse(digest_deliveries().exists())

    def test_digest_groups_new_pending_applications_by_course(self):
        hour_ago = MORNING - timedelta(hours=1)
        self.application(self.campaign, hour_ago, confirmed=False)
        self.application(self.media_campaign, hour_ago)
        self.application(self.campaign, MORNING - timedelta(hours=3))
        # Left out: an older pending application, an already-decided one, and
        # a registration on an open campaign.
        old = self.application(self.campaign, MORNING - timedelta(days=3))
        self.application(self.campaign, hour_ago, status=CourseRegistration.Status.APPROVED)
        self.application(self.open_campaign, hour_ago, status=CourseRegistration.Status.APPROVED)

        digest = send_application_digest(now=MORNING)

        self.assertEqual(digest.status, ApplicationDigest.Status.SENT)
        self.assertEqual(digest.application_count, 3)
        self.assertEqual(digest.course_count, 2)
        self.assertNotIn(old.pk, digest.application_ids)
        deliveries = list(digest_deliveries().order_by("recipient_email"))
        self.assertEqual(
            [delivery.recipient_email for delivery in deliveries],
            ["alexey@datatalks.club", "ops@example.com"],
        )
        context = deliveries[0].context_data
        self.assertEqual(context["application_count_label"], "3 new applications")
        self.assertEqual(context["period_label"], "Dec 4, 09:30 to Dec 5, 09:30")
        courses = context["digest_courses"]
        self.assertEqual(
            [course["title"] for course in courses], ["LLM Zoomcamp 2026", "Media Agents 2027"]
        )
        llm, media = courses
        self.assertEqual(llm["new_label"], "2 new applications")
        # The queue total includes the older pending application.
        self.assertEqual(llm["pending_label"], "3 applications")
        self.assertEqual(llm["unconfirmed_label"], "1 applicant has not confirmed their email yet")
        self.assertEqual(
            llm["review_url"],
            "https://courses.example.com/studio/courses/registrations/llm-zoomcamp/?status=pending",
        )
        self.assertEqual(media["new_label"], "1 new application")
        self.assertEqual(media["unconfirmed_label"], "")
        # No applicant personal data in the operator mail.
        self.assertNotIn("@example.com", str(context))
        self.assertNotIn("Applicant 1", str(context))

    def test_rendered_digest_greets_by_name_and_names_each_course_once(self):
        User.objects.create_user(
            username="ops",
            email="ops@example.com",
            password="unused-password",
            first_name="Ada",
            last_name="Operator",
        )
        self.application(self.campaign, MORNING - timedelta(hours=1))
        self.application(self.campaign, MORNING - timedelta(hours=2))

        send_application_digest(now=MORNING)

        named = digest_deliveries().get(recipient_email="ops@example.com")
        unnamed = digest_deliveries().get(recipient_email="alexey@datatalks.club")
        rendered = render_delivery(named, named.context_data)
        self.assertEqual(rendered.subject, "2 new applications to review")
        self.assertIn("Hi Ada Operator,", rendered.body_html)
        self.assertEqual(rendered.body_html.count("LLM Zoomcamp"), 1)
        self.assertEqual(rendered.body_html.count("Review applications"), 1)
        self.assertIn("registrations/llm-zoomcamp/?status=pending", rendered.html)
        plain = render_delivery(unnamed, unnamed.context_data).body_html
        self.assertIn("<p>Hi,</p>", plain)
        self.assertNotIn("Hi ,", plain)

    def test_empty_period_sends_nothing(self):
        self.application(self.campaign, MORNING - timedelta(days=2))

        digest = send_application_digest(now=MORNING)

        self.assertEqual(digest.status, ApplicationDigest.Status.SKIPPED_EMPTY)
        self.assertEqual(digest.application_count, 0)
        self.assertFalse(digest_deliveries().exists())

    def test_rerun_on_the_same_day_sends_nothing_new(self):
        self.application(self.campaign, MORNING - timedelta(hours=1))
        send_application_digest(now=MORNING)
        before = list(digest_deliveries().values_list("pk", flat=True))
        self.application(self.campaign, MORNING + timedelta(minutes=5))

        self.assertIsNone(send_application_digest(now=MORNING + timedelta(hours=2)))

        self.assertEqual(list(digest_deliveries().values_list("pk", flat=True)), before)
        self.assertEqual(ApplicationDigest.objects.count(), 1)

    def test_next_digest_covers_only_applications_since_the_last_one(self):
        first = self.application(self.campaign, MORNING - timedelta(hours=1))
        send_application_digest(now=MORNING)
        # Committed just before the first digest read the table but not seen
        # by it, then a regular next-day application.
        late = self.application(self.campaign, MORNING - timedelta(minutes=10))
        ApplicationDigest.objects.filter(date=MORNING.date()).update(application_ids=[first.pk])
        later = self.application(self.media_campaign, MORNING + timedelta(hours=5))
        next_morning = MORNING + timedelta(days=1)

        digest = send_application_digest(now=next_morning)

        self.assertEqual(sorted(digest.application_ids), sorted([late.pk, later.pk]))
        self.assertEqual(digest.window_start, MORNING - timedelta(minutes=30))
        self.assertEqual(digest_deliveries().count(), 4)

    def test_scheduled_run_waits_for_nine_berlin_and_sends_once(self):
        self.application(self.campaign, MORNING - timedelta(hours=1))
        # 08:00 UTC is 09:00 Berlin in winter; 07:00 UTC is still 08:00.
        self.assertIsNone(send_scheduled_application_digest(now=MORNING.replace(hour=7, minute=0)))
        self.assertFalse(ApplicationDigest.objects.exists())

        sent = send_scheduled_application_digest(now=MORNING.replace(hour=8, minute=0))
        self.assertEqual(sent.status, ApplicationDigest.Status.SENT)
        self.assertIsNone(send_scheduled_application_digest(now=MORNING.replace(hour=9, minute=0)))
        self.assertEqual(digest_deliveries().count(), 2)

    def test_digest_is_registered_on_the_durable_scheduler(self):
        schedules = {item.name: item for item in registered_schedules()}
        definition = schedules[APPLICATION_DIGEST_SCHEDULE]
        self.assertEqual(definition.handler, "courses.application-digest")
        self.assertEqual(definition.cron, "0 7,8,9,10,11 * * *")

    @override_settings(APPLICATION_NOTIFICATION_OPERATORS=["not-an-email"])
    def test_invalid_operator_fails_loudly_and_records_nothing(self):
        self.application(self.campaign, MORNING - timedelta(hours=1))

        with self.assertRaises(MailError):
            send_application_digest(now=MORNING)

        self.assertFalse(ApplicationDigest.objects.exists())
        self.assertFalse(digest_deliveries().exists())

    def test_dry_run_command_records_and_sends_nothing(self):
        self.application(self.campaign, datetime.now(UTC) - timedelta(hours=1))
        output = StringIO()

        call_command("send_application_digest", "--dry-run", stdout=output)

        self.assertIn("New applications: 1", output.getvalue())
        self.assertIn("LLM Zoomcamp 2026: 1 new application", output.getvalue())
        self.assertFalse(ApplicationDigest.objects.exists())
        self.assertFalse(digest_deliveries().exists())
