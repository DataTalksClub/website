"""Course signups join their cohort's kickoff and series events (intake 19573163).

Covers the signup variants (member email confirm, social sign-in account,
cross-sell copy confirmed with its source, new-visitor completion,
operator approval, nightly auto-approval), the event filters (started, past,
cancelled, draft, unrelated, restricted, full), the overlap of kickoff and
series, explicit cancellation, repeat/concurrent runs, failure isolation and
retry, and the one-mail rule; plus the Studio operator page.  Simultaneous
jobs on real PostgreSQL row locks: ``test_signup_events_concurrency``.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from community_base.events.models import Event, EventRegistration, EventReminder, EventSeries
from community_base.jobs.models import JobIntent
from community_base.jobs.runner import RetryableJobError
from community_base.mail.models import EmailDelivery
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from accounts.studio_test_support import grant_studio_role
from courses.models import CourseRegistration
from courses.services.application_notifications import review_registration
from courses.tests.test_registration_flow import RegistrationFlowBase
from event_registrants import signup_events
from event_registrants.models import CohortSignupEvents, EventCohort, EventRegistrationMeta
from event_registrants.registrant_mail import CONFIRMED_PURPOSE, plan_due_reminders
from events.tests.cohort_fixtures import make_event


class SignupEventsBase(RegistrationFlowBase):
    def setUp(self):
        super().setUp()
        self.series = EventSeries.objects.create(name="Flow Zoomcamp sessions", cadence="none")
        self.kickoff = make_event("Flow Zoomcamp 2027 launch", days=10)
        # The kickoff is also the series' first occurrence: one seat, not two.
        self._in_series(self.kickoff, 1)
        self.session = make_event("Flow Zoomcamp session 2", days=17)
        self._in_series(self.session, 2)
        self.past = make_event("Flow Zoomcamp session 0", days=-20)
        self._in_series(self.past, 3)
        self.started = make_event("Flow Zoomcamp session running", days=0)
        Event.objects.filter(pk=self.started.pk).update(
            start_datetime=timezone.now() - timedelta(minutes=10),
            end_datetime=timezone.now() + timedelta(minutes=50),
        )
        self._in_series(self.started, 4)
        self.cancelled = make_event("Flow Zoomcamp session cancelled", days=20)
        self._in_series(self.cancelled, 5)
        Event.objects.filter(pk=self.cancelled.pk).update(status="cancelled")
        self.draft = make_event("Flow Zoomcamp session draft", days=24)
        self._in_series(self.draft, 6)
        Event.objects.filter(pk=self.draft.pk).update(status="draft")
        self.unrelated = make_event("Some other webinar", days=12)
        self.link = CohortSignupEvents.objects.create(
            cohort=self.cohort, kickoff_event=self.kickoff, event_series=self.series
        )

    def _in_series(self, event, position):
        Event.objects.filter(pk=event.pk).update(event_series=self.series, series_position=position)

    def seats(self, user):
        return EventRegistration.objects.filter(user=user)

    def seat_events(self, user):
        return set(self.seats(user).values_list("event_id", flat=True))

    def event_mails(self, email):
        return EmailDelivery.objects.filter(template_key=CONFIRMED_PURPOSE, recipient_email=email)

    APPLICATION_ANSWERS = {
        "experience": "Five years of Python.",
        "motivation": "Build pipelines.",
        "prereq_python": "on",
        "accepted_nebius_sharing": "on",
    }

    def member_post(self):
        data = {"page": self.page}
        if self.campaign.requires_approval:
            data.update(self.APPLICATION_ANSWERS)
        return self.client.post(self.action, data)

    def confirmed_member_registration(self, email="member@example.com"):
        account = self.member(email, newsletter_subscribed=True)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.member_post()
        registration = CourseRegistration.objects.get(user=account)
        self.assertEqual(self.seat_events(account), set())
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        self.assertEqual(response.status_code, 200)
        registration.refresh_from_db()
        return account, registration


class ConfirmedSignupTests(SignupEventsBase):
    def test_member_confirm_click_registers_future_linked_events_once(self):
        account, registration = self.confirmed_member_registration()

        self.assertTrue(registration.email_confirmed)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        for seat in self.seats(account):
            self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
            self.assertEqual(seat.normalized_email, "member@example.com")
            self.assertIsNotNone(seat.verified_at)
            # No consent was asked, so none is recorded.
            self.assertIsNone(seat.newsletter_consent)
            self.assertEqual(seat.newsletter_consent_source, "")
            self.assertEqual(seat.acquisition_metadata["source"], "course-signup")
            self.assertTrue(EventRegistrationMeta.objects.filter(registration=seat).exists())
            self.assertIsNone(seat.meta.sponsor_sharing_consent)
        self.assertFalse(EventRegistration.objects.filter(event=self.unrelated).exists())
        # One "you're registered" email, for the soonest seat: no flood.
        mails = self.event_mails("member@example.com")
        self.assertEqual(mails.count(), 1)
        self.assertEqual(mails.get().context_data["event_title"], "Flow Zoomcamp 2027 launch")

    def test_confirmation_carries_every_key_its_template_requires(self):
        # Relay refuses a send that lacks a required key (HTTP 400); this
        # sender left out slack_url from 10 to 18 December 2026.
        from core.mail_templates import load_templates

        self.confirmed_member_registration()
        template = next(item for item in load_templates() if item.key == CONFIRMED_PURPOSE)
        required = set(template.required_context)
        context = self.event_mails("member@example.com").get().context_data
        self.assertIn("slack_url", required)
        self.assertEqual(required - set(context), set())
        self.assertTrue(all(context[name] for name in required))

    def test_repeat_confirm_click_and_rerun_add_nothing(self):
        account, registration = self.confirmed_member_registration()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        with self.captureOnCommitCallbacks(execute=True):
            result = signup_events.register_signup_events(registration.pk)
        self.assertEqual(result.registered, [])
        self.assertEqual(set(result.existing), {self.kickoff.pk, self.session.pk})
        self.assertEqual(self.seats(account).count(), 2)
        self.assertEqual(self.event_mails("member@example.com").count(), 1)

    def test_rerun_cost_is_constant_in_event_count(self):
        """A settled rerun reads once per relation, not per event.

        Before, every rerun paid an EXISTS and (for capped events) a COUNT
        per linked event inside ``POST /internal/jobs/run``.
        """

        account, registration = self.confirmed_member_registration()
        with self.assertNumQueries(4):
            result = signup_events.register_signup_events(registration.pk)
        self.assertEqual(result.registered, [])
        self.assertEqual(set(result.existing), {self.kickoff.pk, self.session.pk})

    def test_new_visitor_completion_registers_events(self):
        client = Client()
        path = self.visitor_signup(client)
        with self.captureOnCommitCallbacks(execute=True):
            client.post(path)
        account = User.objects.get(email="new.person@example.com")
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        self.assertEqual(self.event_mails("new.person@example.com").count(), 1)

    def test_unconfirmed_registration_registers_nothing(self):
        account = self.member("waiting@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page})
        self.assertEqual(self.seats(account).count(), 0)
        self.assertFalse(JobIntent.objects.filter(handler=signup_events.HANDLER).exists())

    def test_explicitly_cancelled_seat_stays_cancelled(self):
        account = self.member("member@example.com", newsletter_subscribed=True)
        EventRegistration.objects.create(
            event=self.session,
            user=account,
            original_email=account.email,
            normalized_email=account.email,
            status=EventRegistration.Status.CANCELLED,
            cancelled_at=timezone.now(),
        )
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(self.action, {"page": self.page})
        registration = CourseRegistration.objects.get(user=account)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        cancelled = EventRegistration.objects.get(event=self.session, user=account)
        self.assertEqual(cancelled.status, EventRegistration.Status.CANCELLED)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})

    def test_existing_seat_under_the_same_address_is_left_alone(self):
        EventRegistration.objects.create(
            event=self.kickoff,
            original_email="Member@Example.com",
            normalized_email="member@example.com",
            status=EventRegistration.Status.PENDING_VERIFICATION,
        )
        account, _registration = self.confirmed_member_registration()
        kept = EventRegistration.objects.get(event=self.kickoff)
        self.assertEqual(kept.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertIsNone(kept.user_id)
        self.assertEqual(self.seat_events(account), {self.session.pk})

    def test_no_link_or_no_qualifying_event_queues_or_sends_nothing(self):
        Event.objects.filter(pk__in=[self.kickoff.pk, self.session.pk]).update(
            start_datetime=timezone.now() - timedelta(days=3),
            end_datetime=timezone.now() - timedelta(days=3) + timedelta(hours=1),
        )
        account, registration = self.confirmed_member_registration()
        self.assertEqual(self.seats(account).count(), 0)
        self.assertEqual(self.event_mails("member@example.com").count(), 0)

        self.link.delete()
        JobIntent.objects.filter(handler=signup_events.HANDLER).delete()
        signup_events.queue_signup_events(registration, stage="again")
        self.assertFalse(JobIntent.objects.filter(handler=signup_events.HANDLER).exists())

    def test_restricted_and_full_events_are_skipped(self):
        Event.objects.filter(pk=self.kickoff.pk).update(required_level=30)
        Event.objects.filter(pk=self.session.pk).update(max_participants=1)
        EventRegistration.objects.create(
            event=self.session,
            original_email="someone@example.com",
            normalized_email="someone@example.com",
            status=EventRegistration.Status.CONFIRMED,
        )
        account, _registration = self.confirmed_member_registration()
        self.assertEqual(self.seats(account).count(), 0)

    def test_seat_gets_its_normal_reminders(self):
        account, _registration = self.confirmed_member_registration()
        seat = EventRegistration.objects.get(event=self.kickoff, user=account)
        plan_due_reminders(now=self.kickoff.start_datetime - timedelta(hours=23))
        self.assertTrue(EventReminder.objects.filter(registration=seat).exists())


class SignupVariantSeatTests(SignupEventsBase):
    """Social sign-in and cross-sell signups end with the same event seats."""

    def test_social_account_confirm_click_registers_future_linked_events_once(self):
        from allauth.socialaccount.models import SocialAccount

        account = self.member("social@example.com", newsletter_subscribed=True)
        # A social sign-in account: no usable password, a linked provider.
        account.set_unusable_password()
        account.save()
        SocialAccount.objects.create(user=account, provider="github", uid="synthetic-1")
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.member_post()
        registration = CourseRegistration.objects.get(user=account)
        self.assertFalse(registration.email_confirmed)
        self.assertEqual(self.seats(account).count(), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        for seat in self.seats(account):
            self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
            self.assertEqual(seat.normalized_email, "social@example.com")
            self.assertEqual(seat.acquisition_metadata["course_registration_id"], registration.pk)
        self.assertFalse(EventRegistration.objects.filter(event=self.unrelated).exists())
        self.assertEqual(self.event_mails("social@example.com").count(), 1)
        # The provider link and the password state are untouched.
        account.refresh_from_db()
        self.assertFalse(account.has_usable_password())
        self.assertEqual(SocialAccount.objects.filter(user=account).count(), 1)

    def _cross_sell_cohort(self):
        """A second cohort with its own kickoff, one-click-registered from the first."""

        from courses.models import Cohort, Course, RegistrationCampaign

        family = Course.objects.create(slug="other-zoomcamp", title="Other Zoomcamp")
        cohort = Cohort.objects.create(
            course=family,
            slug="other-zoomcamp-2027",
            title="Other Zoomcamp 2027",
            description="x",
            year=2027,
            start_date=timezone.localdate() + timedelta(days=50),
        )
        campaign = RegistrationCampaign.objects.create(
            slug="other-zoomcamp", title="Other Zoomcamp", current_course=cohort, is_active=True
        )
        other_kickoff = make_event("Other Zoomcamp 2027 launch", days=14)
        CohortSignupEvents.objects.create(cohort=cohort, kickoff_event=other_kickoff)
        return campaign, cohort, other_kickoff

    def test_cross_sell_copy_confirmed_with_its_source_registers_both_cohorts_events(self):
        campaign, cohort, other_kickoff = self._cross_sell_cohort()
        account = self.member("xsell@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.member_post()
        source = CourseRegistration.objects.get(user=account, course=self.cohort)
        copy = CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=account,
            email=source.email,
            name=source.name,
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            source="xsell",
            referred_by=source,
            email_confirmed=False,
            status=CourseRegistration.Status.APPROVED,
        )
        self.assertEqual(self.seats(account).count(), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(reverse("registration_confirm", args=[source.email_confirmation_token]))
        copy.refresh_from_db()
        self.assertTrue(copy.email_confirmed)
        self.assertEqual(
            self.seat_events(account), {self.kickoff.pk, self.session.pk, other_kickoff.pk}
        )
        self.assertEqual(
            EventRegistration.objects.get(event=other_kickoff).acquisition_metadata[
                "course_registration_id"
            ],
            copy.pk,
        )
        self.assertEqual(EventRegistration.objects.filter(event=self.kickoff).count(), 1)
        # One confirmation per course registration: two signups, two mails.
        self.assertEqual(self.event_mails("xsell@example.com").count(), 2)

    def test_cross_sell_copy_of_an_application_waits_for_approval(self):
        campaign, cohort, other_kickoff = self._cross_sell_cohort()
        account = self.member("xsell@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.member_post()
        source = CourseRegistration.objects.get(user=account, course=self.cohort)
        copy = CourseRegistration.objects.create(
            campaign=campaign,
            course=cohort,
            user=account,
            email=source.email,
            name=source.name,
            source="xsell",
            referred_by=source,
            email_confirmed=False,
            status=CourseRegistration.Status.PENDING,
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(reverse("registration_confirm", args=[source.email_confirmation_token]))
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        copy.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            review_registration(copy, CourseRegistration.Status.APPROVED)
        self.assertEqual(
            self.seat_events(account), {self.kickoff.pk, self.session.pk, other_kickoff.pk}
        )


class ApprovalTests(SignupEventsBase):
    def test_application_waits_for_approval_then_registers_once(self):
        self.make_application()
        account, registration = self.confirmed_member_registration("applicant@example.com")
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(self.seats(account).count(), 0)

        with self.captureOnCommitCallbacks(execute=True):
            review_registration(registration, CourseRegistration.Status.APPROVED)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        with self.captureOnCommitCallbacks(execute=True):
            review_registration(registration, CourseRegistration.Status.APPROVED)
        self.assertEqual(self.seats(account).count(), 2)
        self.assertEqual(self.event_mails("applicant@example.com").count(), 1)

    def test_rejected_application_registers_nothing(self):
        self.make_application()
        account, registration = self.confirmed_member_registration("applicant@example.com")
        with self.captureOnCommitCallbacks(execute=True):
            review_registration(registration, CourseRegistration.Status.REJECTED)
        self.assertEqual(self.seats(account).count(), 0)

    def test_approved_before_address_confirmed_registers_on_confirm(self):
        self.make_application()
        account = self.member("applicant@example.com", newsletter_subscribed=True)
        self.client.force_login(account)
        with self.captureOnCommitCallbacks(execute=True):
            self.member_post()
        registration = CourseRegistration.objects.get(user=account)
        with self.captureOnCommitCallbacks(execute=True):
            review_registration(registration, CourseRegistration.Status.APPROVED)
        self.assertEqual(self.seats(account).count(), 0)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.get(
                reverse("registration_confirm", args=[registration.email_confirmation_token])
            )
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})

    def test_new_visitor_application_registers_only_after_approval(self):
        self.make_application()
        client = Client()
        payload = self.new_visitor_payload("applicant@example.com", **self.APPLICATION_ANSWERS)
        path = self.visitor_signup(client, payload)
        with self.captureOnCommitCallbacks(execute=True):
            client.post(path)
        account = User.objects.get(email="applicant@example.com")
        registration = CourseRegistration.objects.get(user=account)
        self.assertEqual(registration.status, CourseRegistration.Status.PENDING)
        self.assertEqual(self.seats(account).count(), 0)
        with self.captureOnCommitCallbacks(execute=True):
            review_registration(registration, CourseRegistration.Status.APPROVED)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})

    def test_nightly_auto_approval_queues_signup_events(self):
        account = self.member("auto@example.com")
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=account,
            email=account.email,
            name="Auto",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )
        with self.captureOnCommitCallbacks(execute=True):
            signup_events.queue_signup_events(registration, stage="approved")
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})


class RetryAndConcurrencyTests(SignupEventsBase):
    def approved_registration(self, email="member@example.com"):
        account = self.member(email)
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=account,
            email=account.email,
            name="Member",
            country="Germany",
            region="Europe",
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )
        return account, registration

    def test_failure_on_one_event_isolated_then_retry_completes_with_one_mail(self):
        account, registration = self.approved_registration()
        real = signup_events._create_seat

        def flaky(event, *args, **kwargs):
            if event.pk == self.kickoff.pk:
                raise RuntimeError("boom")
            return real(event, *args, **kwargs)

        with patch.object(signup_events, "_create_seat", side_effect=flaky):
            with self.assertRaises(RetryableJobError):
                with self.captureOnCommitCallbacks(execute=True):
                    signup_events.run_signup_events_job(None, {"registration_id": registration.pk})
        self.assertEqual(self.seat_events(account), {self.session.pk})
        registration.refresh_from_db()
        self.assertTrue(registration.email_confirmed)

        with self.captureOnCommitCallbacks(execute=True):
            signup_events.run_signup_events_job(None, {"registration_id": registration.pk})
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})
        self.assertEqual(self.event_mails("member@example.com").count(), 1)

    def test_concurrent_insert_between_check_and_create_is_not_a_duplicate(self):
        account, registration = self.approved_registration()
        # Another run committed its seat after this run's check read nothing:
        # the unique constraint turns the second insert into "existing".
        EventRegistration.objects.create(
            event=self.session,
            user=account,
            original_email=account.email,
            normalized_email=account.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        with patch.object(signup_events, "_holds_seat", return_value=False):
            result = signup_events.register_signup_events(registration.pk)
        self.assertEqual(result.existing, [self.session.pk])
        self.assertEqual(result.registered, [self.kickoff.pk])
        self.assertEqual(EventRegistration.objects.filter(event=self.session).count(), 1)
        self.assertEqual(self.seat_events(account), {self.kickoff.pk, self.session.pk})

    def test_two_stages_queued_for_one_signup_make_one_set_of_seats(self):
        account, registration = self.approved_registration()
        with self.captureOnCommitCallbacks(execute=True):
            signup_events.queue_signup_events(registration, stage="confirmed")
            signup_events.queue_signup_events(registration, stage="approved")
            signup_events.queue_signup_events(registration, stage="approved")
        self.assertEqual(JobIntent.objects.filter(handler=signup_events.HANDLER).count(), 2)
        self.assertEqual(self.seats(account).count(), 2)
        self.assertEqual(self.event_mails("member@example.com").count(), 1)

    def test_queue_failure_never_breaks_the_signup(self):
        _account, registration = self.approved_registration()
        with patch(
            "courses.services.registration_flow.insert_job_intent_once", side_effect=RuntimeError
        ):
            signup_events.queue_signup_events(registration, stage="confirmed")


class StudioSignupEventsPageTests(SignupEventsBase):
    def setUp(self):
        super().setUp()
        self.link.delete()
        self.operator = User.objects.create_user(
            username="operator", email="operator@example.com", password="pw", is_staff=True
        )
        grant_studio_role(self.operator, "course_operator")
        self.url = reverse("studio_courses_signup_events", args=[self.cohort.slug])

    def test_operator_links_kickoff_and_series_and_sees_what_signups_join(self):
        self.client.force_login(self.operator)
        page = self.client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "No upcoming linked events")
        self.assertNotContains(page, f'value="{self.past.pk}"')

        response = self.client.post(
            self.url, {"kickoff_event": self.kickoff.pk, "event_series": self.series.pk}
        )
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        link = CohortSignupEvents.objects.get(cohort=self.cohort)
        self.assertEqual(link.kickoff_event, self.kickoff)
        self.assertEqual(link.event_series, self.series)
        self.assertEqual(link.updated_by, self.operator)
        page = self.client.get(self.url)
        self.assertContains(page, "Flow Zoomcamp 2027 launch")
        self.assertContains(page, "Flow Zoomcamp session 2")
        self.assertNotContains(page, "Flow Zoomcamp session cancelled")
        self.assertEqual(len(page.context["rows"]), 2)
        self.assertEqual(page.context["skipped_count"], 4)
        # Saving links nothing for people who already signed up.
        self.assertFalse(EventRegistration.objects.exists())

    def test_kickoff_of_another_cohort_is_refused(self):
        other = self.cohort.__class__.objects.create(
            course=self.family, slug="flow-zoomcamp-2026", title="Flow 2026", description="x"
        )
        EventCohort.objects.create(event=self.kickoff, cohort=other)
        self.client.force_login(self.operator)
        response = self.client.post(self.url, {"kickoff_event": self.kickoff.pk})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "belongs to the cohort Flow 2026")
        self.assertFalse(CohortSignupEvents.objects.exists())

    def test_learner_cannot_open_the_page(self):
        learner = self.member("learner@example.com")
        self.client.force_login(learner)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {}).status_code, 403)

    def test_course_workspace_links_the_page(self):
        self.client.force_login(self.operator)
        page = self.client.get(reverse("studio_courses_course", args=[self.cohort.slug]))
        self.assertContains(page, self.url)


class CohortSignupEventsBudgetTests(SignupEventsBase):
    """Pin O(1) SQL and cache budgets for multi-event cohort_signup_events jobs."""

    def test_batched_multi_event_signup_stays_within_sql_and_cache_budget(self):
        from django.core.cache import caches
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from courses.models.cohort import CourseRegistration

        # Add two more upcoming series sessions (4 upcoming linked events total).
        extra_events = []
        for idx in (7, 8):
            ev = make_event(f"Flow Zoomcamp session {idx}", days=30 + idx * 7)
            self._in_series(ev, idx)
            extra_events.append(ev)
        account = self.member("batch-budget@example.com")
        registration = CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.cohort,
            user=account,
            name="Batch Learner",
            email=account.email,
            role=CourseRegistration.Role.DATA_ENGINEER,
            email_confirmed=True,
            status=CourseRegistration.Status.APPROVED,
        )

        default_cache = caches["default"]
        cache_writes: list[str] = []

        def _wrap(name, orig):
            def _wrapped(*args, **kwargs):
                cache_writes.append(name)
                return orig(*args, **kwargs)

            return _wrapped

        with (
            patch.object(default_cache, "set", side_effect=_wrap("set", default_cache.set)),
            patch.object(
                default_cache, "set_many", side_effect=_wrap("set_many", default_cache.set_many)
            ),
            patch.object(
                default_cache, "delete", side_effect=_wrap("delete", default_cache.delete)
            ),
            patch.object(
                default_cache,
                "delete_many",
                side_effect=_wrap("delete_many", default_cache.delete_many),
            ),
            CaptureQueriesContext(connection) as queries,
        ):
            signup_events.run_signup_events_job(None, {"registration_id": registration.pk})

        expected_pks = {self.kickoff.pk, self.session.pk, *(e.pk for e in extra_events)}
        self.assertEqual(self.seat_events(account), expected_pks)
        self.assertEqual(
            EventRegistrationMeta.objects.filter(registration__user=account).count(), 4
        )
        self.assertEqual(self.event_mails("batch-budget@example.com").count(), 1)
        # Batched locking, bulk_create (seats + meta), and one confirmation mail
        # stay O(1) across 4 events (24 total including send_package_mail + test
        # savepoints) instead of ~56+ per-event queries and ~60+ cache calls.
        self.assertLessEqual(len(queries), 24, [q["sql"] for q in queries])
        self.assertLessEqual(len(cache_writes), 10, cache_writes)

    def test_precheck_db_uses_replica_outside_atomic_even_after_ingress_write(self):
        from django.conf import settings
        from django.db import connections

        from core.db_router import _wrote_in_request

        token = _wrote_in_request.set(True)
        try:
            with (
                patch.dict(settings.DATABASES, {"replica": settings.DATABASES["default"]}),
                patch.object(connections["default"], "in_atomic_block", False),
            ):
                self.assertEqual(signup_events._precheck_db(), "replica")
        finally:
            _wrote_in_request.reset(token)
