from __future__ import annotations

import uuid
from datetime import timedelta

from community_base.events.models import Event, EventRegistration, EventSeries
from community_base.mail.models import EmailDelivery, ServiceAnnouncement
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from courses.models import Cohort, Course, CourseRegistration, Enrollment, RegistrationCampaign

User = get_user_model()


class DtcServiceAnnouncementAdapterTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user(
            username="staff_dtc", email="staff@dtc.test", password="pw", is_staff=True
        )
        self.user_a = User.objects.create_user(username="user_a", email="a@dtc.test", password="pw")
        self.user_b = User.objects.create_user(username="user_b", email="b@dtc.test", password="pw")
        self.user_other = User.objects.create_user(
            username="user_other", email="other@dtc.test", password="pw"
        )

        now = timezone.now()
        self.series = EventSeries.objects.create(name="DTC Series", slug="dtc-series")
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=901,
            slug="dtc-qa",
            title="DTC Q&A",
            start_datetime=now + timedelta(days=1),
            status="upcoming",
            event_series=self.series,
        )
        self.other_event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=902,
            slug="other-dtc-event",
            title="Other Event",
            start_datetime=now + timedelta(days=2),
            status="upcoming",
        )
        EventRegistration.objects.create(
            event=self.event,
            user=self.user_a,
            normalized_email="a@dtc.test",
            status=EventRegistration.Status.ATTENDED,
        )
        EventRegistration.objects.create(
            event=self.event,
            user=self.user_b,
            normalized_email="b@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
        )
        EventRegistration.objects.create(
            event=self.other_event,
            user=self.user_other,
            normalized_email="other@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
        )

        self.course = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")
        self.cohort_1 = Cohort.objects.create(
            course=self.course,
            identifier="2026",
            year=2026,
            slug="ml-zoomcamp-2026",
            title="ML Zoomcamp 2026",
        )
        self.cohort_2 = Cohort.objects.create(
            course=self.course,
            identifier="2025",
            year=2025,
            slug="ml-zoomcamp-2025",
            title="ML Zoomcamp 2025",
        )
        Enrollment.objects.create(course=self.cohort_1, student=self.user_a)
        Enrollment.objects.create(course=self.cohort_2, student=self.user_other)

    @override_settings(
        COMMUNITY_BASE={
            "SITE_KEY": "dtc",
            "MAIL_BACKEND": "memory",
            "JOBS_BACKEND": "sync",
            "SERVICE_ANNOUNCEMENT_ADAPTER": ("studio.announcement_adapter.DtcAnnouncementAdapter"),
            "MAIL_PREFERENCE_RESOLVER": (
                "community_base.accounts.preferences.resolve_mail_preference"
            ),
        }
    )
    def test_cohort_and_event_recipient_isolation(self):
        self.client.force_login(self.staff)
        cohort_url = reverse(
            "community_base_mail_announcement_compose",
            kwargs={"scope_type": "course_cohort", "scope_id": str(self.cohort_1.pk)},
        )
        resp = self.client.get(cohort_url)
        self.assertEqual(resp.status_code, 200)
        # The cohort title already names the course, so the label is not doubled.
        self.assertContains(resp, "ML Zoomcamp 2026")
        self.assertNotContains(resp, "ML Zoomcamp - ML Zoomcamp 2026")
        # DTC renders the page on its own design system, not the package's
        # Tailwind template (DTC does not load the package Studio stylesheet).
        self.assertTemplateUsed(resp, "studio/base.html")
        self.assertContains(resp, 'class="field-input" id="announcement-subject"')
        self.assertContains(
            resp, 'class="cta cta-compact cta-primary" data-testid="announcement-preview-submit"'
        )

        with self.captureOnCommitCallbacks(execute=True):
            send_resp = self.client.post(
                cohort_url,
                {
                    "audience_mode": "enrolled_cohort",
                    "subject": "Cohort 2026 update",
                    "body": "Hello 2026!",
                    "action": "send",
                },
            )
        self.assertEqual(send_resp.status_code, 302)
        ann = ServiceAnnouncement.objects.get()
        self.assertEqual(ann.recipient_count, 1)
        listing = self.client.get(reverse("community_base_mail_announcements"))
        self.assertEqual(listing.status_code, 200)
        self.assertTemplateUsed(listing, "studio/base.html")
        self.assertContains(listing, 'data-testid="announcement-history-row"')
        detail = self.client.get(send_resp["Location"])
        self.assertEqual(detail.status_code, 200)
        self.assertTemplateUsed(detail, "studio/base.html")
        self.assertContains(detail, 'data-testid="announcement-count-recipients">1<')
        # Relay holding a message is queued, not sent (community-base 87c442d).
        self.assertContains(detail, 'data-testid="announcement-count-queued"')
        self.assertTrue(EmailDelivery.objects.filter(recipient_email="a@dtc.test").exists())
        self.assertFalse(EmailDelivery.objects.filter(recipient_email="other@dtc.test").exists())

        event_url = reverse(
            "community_base_mail_announcement_compose",
            kwargs={"scope_type": "event", "scope_id": str(self.event.content_id)},
        )
        preview = self.client.post(
            event_url,
            {
                "audience_mode": "attended",
                "subject": "Slides",
                "body": "Here are the slides.",
                "action": "preview",
            },
        )
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Send to 1 recipient")

        # A draft is sent only through the preview's explicit confirm.
        saved = self.client.post(
            event_url,
            {
                "audience_mode": "attended",
                "subject": "Slides draft",
                "body": "Draft body.",
                "action": "draft",
            },
        )
        self.assertEqual(saved.status_code, 302)
        draft_page = self.client.get(saved["Location"])
        self.assertEqual(draft_page.status_code, 200)
        self.assertContains(draft_page, 'data-testid="announcement-review-draft"')
        self.assertNotContains(draft_page, 'value="send"')
        self.assertNotContains(draft_page, 'data-testid="announcement-count-recipients"')

    @override_settings(
        COMMUNITY_BASE={
            "SITE_KEY": "dtc",
            "MAIL_BACKEND": "memory",
            "JOBS_BACKEND": "sync",
            "SERVICE_ANNOUNCEMENT_ADAPTER": ("studio.announcement_adapter.DtcAnnouncementAdapter"),
            "MAIL_PREFERENCE_RESOLVER": (
                "community_base.accounts.preferences.resolve_mail_preference"
            ),
        }
    )
    def test_cohort_includes_verified_approved_course_registrations_without_enrollment(self):
        campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp",
            title="ML Zoomcamp",
            current_course=self.cohort_1,
        )
        # Approved + email_confirmed via campaign.current_course, without Enrollment.
        CourseRegistration.objects.create(
            campaign=campaign,
            course=None,
            email="approved_campaign@dtc.test",
            name="Approved Campaign",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        # Approved + email_confirmed directly on cohort_1, without Enrollment.
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            email="approved_direct@dtc.test",
            name="Approved Direct",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        # Duplicate of enrolled user_a -> must be deduplicated.
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            user=self.user_a,
            email="a@dtc.test",
            name="User A",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        # Excluded: pending, rejected, unconfirmed email, and other cohort.
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            email="pending@dtc.test",
            name="Pending",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.PENDING,
            email_confirmed=True,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            email="rejected@dtc.test",
            name="Rejected",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.REJECTED,
            email_confirmed=True,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            email="unconfirmed@dtc.test",
            name="Unconfirmed",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=False,
        )
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_2,
            email="other_cohort@dtc.test",
            name="Other Cohort",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )

        self.client.force_login(self.staff)
        cohort_url = reverse(
            "community_base_mail_announcement_compose",
            kwargs={"scope_type": "course_cohort", "scope_id": str(self.cohort_1.pk)},
        )
        with self.captureOnCommitCallbacks(execute=True):
            send_resp = self.client.post(
                cohort_url,
                {
                    "audience_mode": "enrolled_cohort",
                    "subject": "MediaGen cohort update",
                    "body": "Welcome!",
                    "action": "send",
                },
            )
        self.assertEqual(send_resp.status_code, 302)
        ann = ServiceAnnouncement.objects.get()
        self.assertEqual(ann.recipient_count, 3)
        delivered = set(EmailDelivery.objects.values_list("recipient_email", flat=True))
        self.assertEqual(
            delivered,
            {"a@dtc.test", "approved_campaign@dtc.test", "approved_direct@dtc.test"},
        )

    def test_cohort_skips_deactivated_accounts_like_aisl(self):
        campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=self.cohort_1
        )
        # user_a is enrolled and also has a userless registration row with the
        # same address; deactivating the account removes both.
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            email="a@dtc.test",
            name="User A",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        gone = User.objects.create_user(username="gone", email="gone@dtc.test", is_active=False)
        CourseRegistration.objects.create(
            campaign=campaign,
            course=self.cohort_1,
            user=gone,
            email="gone@dtc.test",
            name="Gone",
            country="DE",
            region="EU",
            role=CourseRegistration.Role.DATA_ENGINEER,
            status=CourseRegistration.Status.APPROVED,
            email_confirmed=True,
        )
        from studio.announcement_adapter import DtcAnnouncementAdapter

        before = DtcAnnouncementAdapter().resolve_audience("course_cohort", str(self.cohort_1.pk))
        self.assertEqual([r.email for r in before.recipients], ["a@dtc.test"])
        User.objects.filter(pk=self.user_a.pk).update(is_active=False)
        after = DtcAnnouncementAdapter().resolve_audience("course_cohort", str(self.cohort_1.pk))
        self.assertEqual(after.recipients, ())


class EventBlastExcludesUnverifiedSeatsTests(TestCase):
    """No blast mode reaches an address that never confirmed its seat."""

    def test_pending_verification_is_in_no_event_mode(self):
        from studio.announcement_adapter import DtcAnnouncementAdapter

        event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=931,
            slug="blast-audience-event",
            title="Blast Audience Event",
            start_datetime=timezone.now() + timedelta(days=1),
            status="upcoming",
        )
        for email, status in (
            ("pending@dtc.test", EventRegistration.Status.PENDING_VERIFICATION),
            ("confirmed@dtc.test", EventRegistration.Status.CONFIRMED),
            ("attended@dtc.test", EventRegistration.Status.ATTENDED),
            ("noshow@dtc.test", EventRegistration.Status.NO_SHOW),
            ("cancelled@dtc.test", EventRegistration.Status.CANCELLED),
        ):
            EventRegistration.objects.create(event=event, normalized_email=email, status=status)

        adapter = DtcAnnouncementAdapter()
        expected = {
            "confirmed": {"confirmed@dtc.test", "attended@dtc.test"},
            "attended": {"attended@dtc.test"},
            "all_active": {"confirmed@dtc.test", "attended@dtc.test", "noshow@dtc.test"},
        }
        for mode, emails in expected.items():
            with self.subTest(mode=mode):
                resolved = adapter.resolve_audience(
                    scope_type="event", scope_id=str(event.content_id), audience_mode=mode
                )
                self.assertEqual({r.email for r in resolved.recipients}, emails)
        resolved = adapter.resolve_audience(
            scope_type="event", scope_id=str(event.content_id), audience_mode="all_active"
        )
        self.assertEqual(resolved.audience_label, "All verified registrants")
        self.assertTrue(all(option.count <= 3 for option in resolved.options))


class EventScopeNeverResolvesToAnotherEventTests(TestCase):
    """A numeric scope id is a primary key only; public ids overlap that space."""

    def test_a_pk_that_equals_another_events_public_id_resolves_to_its_own_event(self):
        from studio.announcement_adapter import DtcAnnouncementAdapter

        start = timezone.now() + timedelta(days=1)
        target = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=99_101,
            slug="target",
            title="Target",
            start_datetime=start,
            status="upcoming",
        )
        # Another event whose public id is the target's primary key.
        decoy = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=target.pk,
            slug="decoy",
            title="Decoy",
            start_datetime=start,
            status="upcoming",
        )
        EventRegistration.objects.create(
            event=target,
            normalized_email="target@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
        )
        EventRegistration.objects.create(
            event=decoy,
            normalized_email="decoy@dtc.test",
            status=EventRegistration.Status.CONFIRMED,
        )
        adapter = DtcAnnouncementAdapter()
        for scope_id in (str(target.pk), str(target.content_id)):
            with self.subTest(scope_id=scope_id):
                resolved = adapter.resolve_audience(scope_type="event", scope_id=scope_id)
                self.assertEqual(resolved.scope_id, str(target.content_id))
                self.assertEqual([r.email for r in resolved.recipients], ["target@dtc.test"])


class SeriesAudienceTests(TestCase):
    def test_series_subscribers_by_account_email_once(self):
        from community_base.events.models import SeriesRegistration

        from studio.announcement_adapter import DtcAnnouncementAdapter

        series = EventSeries.objects.create(name="Weekly", slug="weekly-blast", cadence="none")
        for name in ("s1", "s2"):
            user = User.objects.create_user(username=name, email=f"{name}@DTC.test")
            SeriesRegistration.objects.create(series=series, user=user)
        resolved = DtcAnnouncementAdapter().resolve_audience(
            scope_type="event_series", scope_id=str(series.pk)
        )
        self.assertEqual([r.email for r in resolved.recipients], ["s1@dtc.test", "s2@dtc.test"])
