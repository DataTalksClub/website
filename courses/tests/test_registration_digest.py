"""The daily operator digest of new registrations that replaced CMP's digest.

Mirror of CMP's ``registration-digest-operator``: a new registration sends
operators nothing; once per Berlin day from 09:00 every operator gets one
counts-only email of the registrations since the previous digest, grouped by
course, confirmed vs unconfirmed. Open campaigns count like application
campaigns; an application campaign keeps its review link. Empty periods send
nothing, re-runs never resend, and a sign-up is counted once across its
pending -> confirmed lifecycle.
"""

from datetime import UTC, datetime, timedelta
from io import StringIO

from community_base.jobs.registry import registered_schedules
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from community_base.mail.service import MailError
from django.core.management import call_command
from django.test import SimpleTestCase, override_settings

from accounts.models import User
from core.tests import test_bootstrap_context
from courses.genmedia_policy import CAMPAIGN_SLUG
from courses.models import (
    Cohort,
    CourseRegistration,
    PendingCourseRegistration,
    RegistrationCampaign,
    RegistrationDigest,
)
from courses.registration_digest_jobs import REGISTRATION_DIGEST_SCHEDULE
from courses.services.registration_digest import (
    send_registration_digest,
    send_scheduled_registration_digest,
)
from courses.services.registration_flow import (
    complete_pending_registration,
    start_pending_registration,
)
from courses.tests.registration_campaign_base import RegistrationCampaignBase
from courses.tests.test_application_notifications import (
    application_payload,
    enable_approval,
)
from onboarding.models import PendingIntent
from onboarding.services import complete_intent, start_intent

DIGEST_PURPOSE = "registration-digest-operator"
#: 09:30 Berlin (CET, UTC+1) on a winter day.
MORNING = datetime(2026, 12, 5, 8, 30, tzinfo=UTC)


def digest_deliveries():
    return EmailDelivery.objects.filter(purpose=DIGEST_PURPOSE)


@override_settings(
    APPLICATION_NOTIFICATION_OPERATORS=["ops@example.com"],
    PUBLIC_BASE_URL="https://courses.example.com",
)
class RegistrationDigestTests(RegistrationCampaignBase):
    def setUp(self):
        super().setUp()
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
        self.counter = 0

    def registration(self, campaign, created_at, *, status=None, confirmed=True, email=""):
        self.counter += 1
        registration = CourseRegistration.objects.create(
            campaign=campaign,
            course=campaign.current_course,
            email=email or f"learner{self.counter}@example.com",
            name=f"Learner {self.counter}",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.ML_ENGINEER,
            status=status or CourseRegistration.Status.APPROVED,
            email_confirmed=confirmed,
        )
        CourseRegistration.objects.filter(pk=registration.pk).update(created_at=created_at)
        return registration

    def signup(self, campaign, created_at, email=""):
        """A new visitor's sign-up still waiting for its first email click."""

        self.counter += 1
        pending = PendingCourseRegistration.objects.create(
            campaign=campaign,
            email=email or f"visitor{self.counter}@example.com",
            email_normalized=(email or f"visitor{self.counter}@example.com").lower(),
            token_hash=f"{self.counter:064d}",
            expires_at=created_at + timedelta(days=7),
        )
        PendingCourseRegistration.objects.filter(pk=pending.pk).update(created_at=created_at)
        return pending

    def intent_signup(self, campaign, created_at, *, email="", action="course", context=None):
        """An onboarding PendingIntent waiting for its confirmation click."""

        self.counter += 1
        address = email or f"intent{self.counter}@example.com"
        intent = PendingIntent.objects.create(
            action=action,
            context=context if context is not None else {"campaign": campaign.slug},
            email=address,
            email_normalized=address.strip().lower(),
            token_hash=f"intent-{self.counter:057d}",
            expires_at=created_at + timedelta(days=7),
        )
        PendingIntent.objects.filter(pk=intent.pk).update(created_at=created_at)
        return intent

    def test_new_registration_sends_operators_no_email(self):
        enable_approval(self.campaign)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(self.campaign_url(), application_payload())
        self.assertEqual(response.status_code, 200)

        self.assertFalse(
            EmailDelivery.objects.filter(
                recipient_email__in=["alexey@datatalks.club", "ops@example.com"]
            ).exists()
        )
        self.assertFalse(digest_deliveries().exists())

    def test_digest_counts_open_and_application_campaigns_confirmed_and_unconfirmed(self):
        hour_ago = MORNING - timedelta(hours=1)
        # Open campaign: two confirmed, one member still to click, one visitor
        # sign-up waiting for its link.
        self.registration(self.campaign, hour_ago)
        self.registration(self.campaign, MORNING - timedelta(hours=3))
        self.registration(self.campaign, hour_ago, confirmed=False)
        self.signup(self.campaign, hour_ago)
        # Application campaign: one confirmed application waiting for review.
        self.registration(self.media_campaign, hour_ago, status=CourseRegistration.Status.PENDING)
        # Older ones belong to an earlier digest, but still wait for review.
        old = self.registration(
            self.media_campaign,
            MORNING - timedelta(days=3),
            status=CourseRegistration.Status.PENDING,
        )
        self.signup(self.campaign, MORNING - timedelta(days=2))

        digest = send_registration_digest(now=MORNING)

        self.assertEqual(digest.status, RegistrationDigest.Status.SENT)
        self.assertEqual(
            (digest.total_count, digest.confirmed_count, digest.unconfirmed_count),
            (5, 3, 2),
        )
        self.assertEqual(digest.course_count, 2)
        self.assertNotIn(old.pk, digest.registration_ids)
        self.assertEqual(len(digest.pending_ids), 1)
        deliveries = list(digest_deliveries().order_by("recipient_email"))
        self.assertEqual(
            [delivery.recipient_email for delivery in deliveries],
            ["alexey@datatalks.club", "ops@example.com"],
        )
        context = deliveries[0].context_data
        self.assertEqual(context["digest_date"], "2026-12-05")
        self.assertEqual(context["registration_count_label"], "5 new registrations")
        self.assertEqual(context["period_label"], "Dec 4, 09:30 to Dec 5, 09:30")
        llm, media = context["digest_courses"]
        self.assertEqual(
            (llm["title"], llm["total_count"], llm["confirmed_count"], llm["unconfirmed_count"]),
            ("LLM Zoomcamp 2026", 4, 2, 2),
        )
        # An open campaign has no review queue.
        self.assertEqual(llm["review_url"], "")
        self.assertEqual(
            (media["title"], media["total_count"], media["confirmed_count"]),
            ("Media Agents 2027", 1, 1),
        )
        # The approval workflow keeps its link; the queue total includes the
        # older pending application.
        self.assertEqual(media["pending_review_label"], "2 applications")
        self.assertEqual(
            media["review_url"],
            "https://courses.example.com/studio/courses/registrations/media-agents?status=pending",
        )
        # Counts only: no registrant personal data in the operator mail.
        self.assertNotIn("@example.com", str(context))
        self.assertNotIn("Learner", str(context))

    def test_overdue_applications_send_the_digest_on_a_day_without_new_signups(self):
        self.media_campaign.slug = CAMPAIGN_SLUG
        self.media_campaign.save(update_fields=["slug"])
        pending = CourseRegistration.Status.PENDING
        old = MORNING - timedelta(days=3)
        self.registration(self.media_campaign, old, status=pending)
        self.registration(self.media_campaign, MORNING - timedelta(days=2), status=pending)
        self.registration(self.media_campaign, old, status=CourseRegistration.Status.REJECTED)
        unbound = self.registration(self.media_campaign, old, status=pending)
        CourseRegistration.objects.filter(pk=unbound.pk).update(course=None)
        self.media_campaign.current_course = None
        self.media_campaign.save(update_fields=["current_course"])

        # A cohort can require approval even when its campaign does not.
        self.course.requires_registration_approval = True
        self.course.save(update_fields=["requires_registration_approval"])
        self.registration(self.campaign, old, status=pending)

        digest = send_registration_digest(now=MORNING)
        self.assertEqual(digest.status, RegistrationDigest.Status.SENT)
        self.assertEqual(digest.total_count, 0)
        self.assertEqual(digest.recipient_count, 2)
        delivery = digest_deliveries().first()
        context = delivery.context_data
        self.assertEqual(context["digest_courses"], [])
        self.assertEqual(
            [queue["count_label"] for queue in context["overdue_applications"]],
            ["1 application", "1 application"],
        )
        self.assertEqual(
            {queue["review_url"].split("/")[-1] for queue in context["overdue_applications"]},
            {f"{CAMPAIGN_SLUG}?status=pending", "llm-zoomcamp?status=pending"},
        )
        body = render_delivery(delivery, context).body_html
        self.assertIn("Applications pending for more than 2 days", body)
        self.assertIn("Oldest: 3 days.", body)
        self.assertIsNone(send_registration_digest(now=MORNING))
        self.assertEqual(digest_deliveries().count(), 2)

    def test_repeat_signups_count_once_and_never_beside_a_registration(self):
        hour_ago = MORNING - timedelta(hours=1)
        self.signup(self.campaign, hour_ago, email="same@example.com")
        self.signup(self.campaign, hour_ago, email="Same@example.com")
        # Already registered: the sign-up is the same person, not a new one.
        self.registration(self.campaign, MORNING - timedelta(days=5), email="member@example.com")
        self.signup(self.campaign, hour_ago, email="member@example.com")
        # The same address on another course is another registration.
        self.signup(self.media_campaign, hour_ago, email="same@example.com")

        digest = send_registration_digest(now=MORNING)

        self.assertEqual((digest.total_count, digest.unconfirmed_count), (2, 2))

    def test_a_signup_counted_as_unconfirmed_is_not_counted_again_when_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            pending = start_pending_registration(
                self.campaign,
                "visitor@example.com",
                {"name": "Visitor", "country": "Germany", "role": "ml_engineer"},
            )
        PendingCourseRegistration.objects.filter(pk=pending.pk).update(
            created_at=MORNING - timedelta(hours=1)
        )
        first = send_registration_digest(now=MORNING)
        self.assertEqual((first.total_count, first.unconfirmed_count), (1, 1))

        # The confirm click the next day creates the (confirmed) registration.
        with self.captureOnCommitCallbacks(execute=True):
            done = complete_pending_registration(pending)
        CourseRegistration.objects.filter(pk=done.registration.pk).update(
            created_at=MORNING + timedelta(hours=3)
        )
        fresh = self.registration(self.campaign, MORNING + timedelta(hours=4))

        second = send_registration_digest(now=MORNING + timedelta(days=1))

        self.assertEqual(second.registration_ids, [fresh.pk])
        self.assertEqual((second.total_count, second.confirmed_count), (1, 1))

    def test_a_signup_confirmed_within_the_window_counts_once_as_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            pending = start_pending_registration(
                self.campaign,
                "visitor@example.com",
                {"name": "Visitor", "country": "Germany", "role": "ml_engineer"},
            )
            done = complete_pending_registration(pending)
        PendingCourseRegistration.objects.filter(pk=pending.pk).update(
            created_at=MORNING - timedelta(hours=2)
        )
        CourseRegistration.objects.filter(pk=done.registration.pk).update(
            created_at=MORNING - timedelta(hours=1)
        )

        digest = send_registration_digest(now=MORNING)

        self.assertEqual(
            (digest.total_count, digest.confirmed_count, digest.unconfirmed_count), (1, 1, 0)
        )
        self.assertEqual(digest.pending_ids, [])

    def test_onboarding_course_intents_count_as_unconfirmed_per_campaign(self):
        hour_ago = MORNING - timedelta(hours=1)
        self.registration(self.campaign, hour_ago)
        llm_intent = self.intent_signup(self.campaign, hour_ago)
        media_intent = self.intent_signup(self.media_campaign, hour_ago)
        # Non-course intents and unknown campaigns are ignored.
        self.intent_signup(self.campaign, hour_ago, action="slack", context={})
        self.intent_signup(self.campaign, hour_ago, context={"campaign": "nonexistent-course"})
        # Older intent belongs to an earlier digest.
        self.intent_signup(self.campaign, MORNING - timedelta(days=2))

        digest = send_registration_digest(now=MORNING)

        self.assertEqual(digest.status, RegistrationDigest.Status.SENT)
        self.assertEqual(
            (digest.total_count, digest.confirmed_count, digest.unconfirmed_count),
            (3, 1, 2),
        )
        self.assertEqual(sorted(digest.intent_ids), sorted([llm_intent.pk, media_intent.pk]))
        context = digest_deliveries().first().context_data
        by_title = {item["title"]: item for item in context["digest_courses"]}
        self.assertEqual(
            (
                by_title["LLM Zoomcamp 2026"]["total_count"],
                by_title["LLM Zoomcamp 2026"]["confirmed_count"],
                by_title["LLM Zoomcamp 2026"]["unconfirmed_count"],
            ),
            (2, 1, 1),
        )
        self.assertEqual(
            (
                by_title["Media Agents 2027"]["total_count"],
                by_title["Media Agents 2027"]["confirmed_count"],
                by_title["Media Agents 2027"]["unconfirmed_count"],
            ),
            (1, 0, 1),
        )

    def test_repeat_onboarding_intents_count_once_and_never_beside_a_registration(self):
        hour_ago = MORNING - timedelta(hours=1)
        self.intent_signup(self.campaign, hour_ago, email="same@example.com")
        self.intent_signup(
            self.campaign,
            hour_ago,
            email="Same@example.com",
            context={"campaign": self.campaign.slug, "source": "cross_sell"},
        )
        # Already registered: the unconfirmed intent is not a new person.
        self.registration(self.campaign, MORNING - timedelta(days=5), email="member@example.com")
        self.intent_signup(self.campaign, hour_ago, email="member@example.com")
        # Legacy pending + onboarding intent for the same address count once.
        self.signup(self.campaign, hour_ago, email="both@example.com")
        self.intent_signup(self.campaign, hour_ago, email="both@example.com")
        # The same address on another course counts separately.
        self.intent_signup(self.media_campaign, hour_ago, email="same@example.com")

        digest = send_registration_digest(now=MORNING)

        self.assertEqual((digest.total_count, digest.unconfirmed_count), (3, 3))

    def test_onboarding_intent_confirmed_within_the_window_counts_once_as_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            started = start_intent(
                action="course",
                email="visitor@example.com",
                answers={"name": "Visitor", "country": "Germany", "role": "ml_engineer"},
                context={"campaign": self.campaign.slug},
                now=MORNING - timedelta(hours=2),
            )
            complete_intent(started.intent, now=MORNING - timedelta(hours=1))
        PendingIntent.objects.filter(pk=started.intent.pk).update(
            created_at=MORNING - timedelta(hours=2)
        )
        CourseRegistration.objects.filter(
            campaign=self.campaign, email_normalized="visitor@example.com"
        ).update(created_at=MORNING - timedelta(hours=1))

        digest = send_registration_digest(now=MORNING)

        self.assertEqual(
            (digest.total_count, digest.confirmed_count, digest.unconfirmed_count), (1, 1, 0)
        )
        self.assertEqual(digest.intent_ids, [])

    def test_onboarding_intent_counted_as_unconfirmed_is_not_counted_again_when_confirmed(self):
        with self.captureOnCommitCallbacks(execute=True):
            started = start_intent(
                action="course",
                email="visitor@example.com",
                answers={"name": "Visitor", "country": "Germany", "role": "ml_engineer"},
                context={"campaign": self.campaign.slug},
                now=MORNING - timedelta(hours=1),
            )
        PendingIntent.objects.filter(pk=started.intent.pk).update(
            created_at=MORNING - timedelta(hours=1)
        )
        first = send_registration_digest(now=MORNING)
        self.assertEqual((first.total_count, first.unconfirmed_count), (1, 1))
        self.assertEqual(first.intent_ids, [started.intent.pk])

        # The confirm click the next day creates the (confirmed) registration.
        with self.captureOnCommitCallbacks(execute=True):
            complete_intent(started.intent, now=MORNING + timedelta(hours=3))
        CourseRegistration.objects.filter(
            campaign=self.campaign, email_normalized="visitor@example.com"
        ).update(created_at=MORNING + timedelta(hours=3))
        fresh = self.registration(self.campaign, MORNING + timedelta(hours=4))

        second = send_registration_digest(now=MORNING + timedelta(days=1))

        self.assertEqual(second.registration_ids, [fresh.pk])
        self.assertEqual(second.intent_ids, [])
        self.assertEqual(
            (second.total_count, second.confirmed_count, second.unconfirmed_count), (1, 1, 0)
        )

    def test_next_digest_handles_overlap_window_for_onboarding_intents(self):
        first_intent = self.intent_signup(self.campaign, MORNING - timedelta(hours=1))
        send_registration_digest(now=MORNING)
        # Committed inside the 30-minute overlap window, not seen by the first digest.
        late_intent = self.intent_signup(self.campaign, MORNING - timedelta(minutes=10))
        RegistrationDigest.objects.filter(date=MORNING.date()).update(intent_ids=[first_intent.pk])
        later_intent = self.intent_signup(self.media_campaign, MORNING + timedelta(hours=5))

        second = send_registration_digest(now=MORNING + timedelta(days=1))

        self.assertEqual(sorted(second.intent_ids), sorted([late_intent.pk, later_intent.pk]))
        self.assertEqual((second.total_count, second.unconfirmed_count), (2, 2))

    def test_rendered_digest_matches_the_cmp_subject_and_greets_by_name(self):
        User.objects.create_user(
            username="ops",
            email="ops@example.com",
            password="unused-password",
            first_name="Ada",
            last_name="Operator",
        )
        self.registration(self.campaign, MORNING - timedelta(hours=1))
        self.registration(self.campaign, MORNING - timedelta(hours=2), confirmed=False)
        self.registration(
            self.media_campaign,
            MORNING - timedelta(hours=1),
            status=CourseRegistration.Status.PENDING,
        )

        send_registration_digest(now=MORNING)

        named = digest_deliveries().get(recipient_email="ops@example.com")
        unnamed = digest_deliveries().get(recipient_email="alexey@datatalks.club")
        rendered = render_delivery(named, named.context_data)
        self.assertEqual(rendered.subject, "Daily registration digest: 3 new (2026-12-05)")
        self.assertIn("Hi Ada Operator,", rendered.body_html)
        self.assertIn("2 confirmed, 1 unconfirmed", rendered.body_html)
        self.assertEqual(rendered.body_html.count("LLM Zoomcamp"), 1)
        self.assertIn("2 new (1 confirmed, 1 unconfirmed)", rendered.body_html)
        self.assertEqual(rendered.body_html.count("Review applications"), 1)
        self.assertIn("registrations/media-agents?status=pending", rendered.html)
        plain = render_delivery(unnamed, unnamed.context_data).body_html
        self.assertIn("<p>Hi,</p>", plain)
        self.assertNotIn("Hi ,", plain)

    def test_empty_period_sends_nothing(self):
        self.registration(self.campaign, MORNING - timedelta(days=2))

        digest = send_registration_digest(now=MORNING)

        self.assertEqual(digest.status, RegistrationDigest.Status.SKIPPED_EMPTY)
        self.assertEqual(digest.total_count, 0)
        self.assertFalse(digest_deliveries().exists())

    def test_rerun_on_the_same_day_sends_nothing_new(self):
        self.registration(self.campaign, MORNING - timedelta(hours=1))
        send_registration_digest(now=MORNING)
        before = list(digest_deliveries().values_list("pk", flat=True))
        self.registration(self.campaign, MORNING + timedelta(minutes=5))

        self.assertIsNone(send_registration_digest(now=MORNING + timedelta(hours=2)))

        self.assertEqual(list(digest_deliveries().values_list("pk", flat=True)), before)
        self.assertEqual(RegistrationDigest.objects.count(), 1)

    def test_next_digest_covers_only_registrations_since_the_last_one(self):
        first = self.registration(self.campaign, MORNING - timedelta(hours=1))
        first_signup = self.signup(self.campaign, MORNING - timedelta(hours=1))
        send_registration_digest(now=MORNING)
        # Committed just before the first digest read the table but not seen
        # by it, then regular next-day ones.
        late = self.registration(self.campaign, MORNING - timedelta(minutes=10))
        RegistrationDigest.objects.filter(date=MORNING.date()).update(
            registration_ids=[first.pk], pending_ids=[first_signup.pk]
        )
        later = self.registration(self.media_campaign, MORNING + timedelta(hours=5))
        later_signup = self.signup(self.media_campaign, MORNING + timedelta(hours=5))
        next_morning = MORNING + timedelta(days=1)

        digest = send_registration_digest(now=next_morning)

        self.assertEqual(sorted(digest.registration_ids), sorted([late.pk, later.pk]))
        self.assertEqual(digest.pending_ids, [later_signup.pk])
        self.assertEqual(digest.window_start, MORNING - timedelta(minutes=30))
        self.assertEqual(digest_deliveries().count(), 4)

    def test_scheduled_run_waits_for_nine_berlin_and_sends_once(self):
        self.registration(self.campaign, MORNING - timedelta(hours=1))
        # 08:00 UTC is 09:00 Berlin in winter; 07:00 UTC is still 08:00.
        self.assertIsNone(send_scheduled_registration_digest(now=MORNING.replace(hour=7, minute=0)))
        self.assertFalse(RegistrationDigest.objects.exists())

        sent = send_scheduled_registration_digest(now=MORNING.replace(hour=8, minute=0))
        self.assertEqual(sent.status, RegistrationDigest.Status.SENT)
        # Every later hourly fire that day is a no-op.
        self.assertIsNone(send_scheduled_registration_digest(now=MORNING.replace(hour=9, minute=0)))
        self.assertIsNone(
            send_scheduled_registration_digest(now=MORNING.replace(hour=22, minute=0))
        )
        self.assertEqual(digest_deliveries().count(), 2)

    def test_a_missed_morning_is_caught_up_later_the_same_day(self):
        self.registration(self.campaign, MORNING - timedelta(hours=1))

        sent = send_scheduled_registration_digest(now=MORNING.replace(hour=14, minute=0))

        self.assertEqual(sent.date, MORNING.date())
        self.assertEqual(digest_deliveries().count(), 2)

    @override_settings(APPLICATION_NOTIFICATION_OPERATORS=["not-an-email"])
    def test_invalid_operator_fails_loudly_and_records_nothing(self):
        self.registration(self.campaign, MORNING - timedelta(hours=1))

        with self.assertRaises(MailError):
            send_registration_digest(now=MORNING)

        self.assertFalse(RegistrationDigest.objects.exists())
        self.assertFalse(digest_deliveries().exists())

    def test_dry_run_command_records_and_sends_nothing(self):
        self.registration(self.campaign, datetime.now(UTC) - timedelta(hours=1))
        self.signup(self.campaign, datetime.now(UTC) - timedelta(hours=1))
        output = StringIO()

        call_command("send_registration_digest", "--dry-run", stdout=output)

        self.assertIn("New registrations: 2 (1 confirmed, 1 unconfirmed)", output.getvalue())
        self.assertIn("LLM Zoomcamp 2026: 2 new (1 confirmed, 1 unconfirmed)", output.getvalue())
        self.assertFalse(RegistrationDigest.objects.exists())
        self.assertFalse(digest_deliveries().exists())


class RegistrationDigestScheduleTests(SimpleTestCase):
    def test_digest_fires_hourly_on_the_durable_scheduler(self):
        schedules = {item.name: item for item in registered_schedules()}
        definition = schedules[REGISTRATION_DIGEST_SCHEDULE]
        self.assertEqual(definition.handler, "courses.registration-digest")
        self.assertEqual(definition.cron, "0 * * * *")

    def test_production_worker_fires_the_digest(self):
        # Production does not host schedules on Relay; the worker fires only
        # its allowlist, so the digest must be on it (it was not, and CMP's
        # digest kept reporting a fraction of the registrations).
        result = test_bootstrap_context.BootstrapParserTests().import_deployed_settings(
            "production",
            command=(
                "from website.settings import worker; "
                f"assert {REGISTRATION_DIGEST_SCHEDULE!r} in worker.WORKER_LOCAL_SCHEDULES"
            ),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
