"""Public standing registration and the native DataTalks.Club seat contract."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

from allauth.account.models import EmailAddress
from community_base.events.models import (
    Event,
    EventHost,
    EventRegistration,
    EventSeries,
    Host,
    SeriesOccurrenceOptOut,
    SeriesRegistration,
)
from community_base.kernel.access import LEVEL_BASIC
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models.learner_profile import LearnerProfile
from event_registrants.models import EventRegistrationMeta
from events.identity import encode_event_tags


class StandingSeriesTests(TestCase):
    series: EventSeries
    speaker: Host
    member: User

    @classmethod
    def setUpTestData(cls):
        cls.series = EventSeries.objects.create(name="Synthetic series", slug="synthetic-series")
        cls.speaker = Host.objects.create(name="Synthetic speaker", slug="synthetic-speaker")
        cls.member = User.objects.create_user(username="series-member", email="member@example.test")
        EmailAddress.objects.create(user=cls.member, email=cls.member.email, verified=True)
        LearnerProfile.objects.create(user=cls.member, about_me="Practise data engineering")

    def setUp(self):
        self.page = reverse("event-series-detail", kwargs={"slug": self.series.slug})
        self.register = reverse("event-series-register", kwargs={"slug": self.series.slug})
        self.cancel = reverse("event-series-cancel", kwargs={"slug": self.series.slug})

    def event(self, slug, **overrides):
        now = timezone.now()
        event = Event.objects.create(
            **{
                "title": slug.replace("-", " ").title(),
                "slug": slug,
                "description": "A synthetic series session.",
                "start_datetime": now + timedelta(days=3),
                "end_datetime": now + timedelta(days=3, hours=1),
                "status": "upcoming",
                "tags": encode_event_tags(event_type="webinar", season=None, episode=None),
                "event_series": self.series,
                "series_position": self.series.events.count() + 1,
                "public_id": 8960 + self.series.events.count(),
                **overrides,
            }
        )
        EventHost.objects.create(event=event, host=self.speaker, role="speaker")
        return event

    def test_empty_active_series_stands_ready_before_publication(self):
        response = self.client.get(self.page)
        self.assertContains(response, "No upcoming sessions are scheduled yet.")
        self.assertContains(response, "Register for all sessions")
        self.assertNotContains(response, "Register for next session")
        self.assertNotIn("csrftoken", response.cookies)
        self.client.force_login(self.member)
        self.assertRedirects(self.client.post(self.register), self.page)
        self.assertTrue(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
        self.assertContains(self.client.get(self.page), "You're registered for this series.")

    def test_hero_omits_the_session_count_meta_and_the_signup_blurb(self):
        self.event("counted-session")

        response = self.client.get(self.page)

        self.assertContains(response, "Register for all sessions")
        self.assertNotContains(response, "series-summary-meta")
        self.assertNotContains(response, "Sign up once for eligible")

    def test_anonymous_email_registers_through_the_shared_onboarding_entrance(self):
        response = self.client.post(
            self.register,
            {
                "email": "series-visitor@example.test",
                "display_name": "Series Visitor",
                "newsletter_consent": "on",
            },
        )
        self.assertRedirects(response, reverse("onboarding:start", args=["series"]))
        carry = self.client.session["onboarding_carry"]["series"]
        self.assertEqual(carry["context"], {"series": str(self.series.pk)})
        self.assertEqual(carry["email"], "series-visitor@example.test")
        self.assertEqual(carry["answers"], {"display_name": "Series Visitor"})
        self.assertTrue(carry["newsletter"])
        self.assertFalse(SeriesRegistration.objects.exists())

    def test_anonymous_invalid_email_returns_to_the_series_modal_with_an_outcome(self):
        response = self.client.post(
            self.register, {"email": "not-an-email", "newsletter_consent": "on"}
        )
        self.assertRedirects(response, f"{self.page}?registered=invalid_email")
        body = self.client.get(f"{self.page}?registered=invalid_email").content.decode()
        self.assertIn('id="series-register-dialog"', body)
        self.assertIn("data-register-auto-open", body)
        self.assertIn('id="series-register-email-form"', body)
        self.assertIn("Please enter a valid email address.", body)

    def test_anonymous_missing_newsletter_consent_returns_to_the_series_modal(self):
        response = self.client.post(
            self.register,
            {"email": "series-visitor@example.test", "display_name": "Series Visitor"},
        )
        self.assertRedirects(response, f"{self.page}?registered=newsletter_required")
        body = self.client.get(f"{self.page}?registered=newsletter_required").content.decode()
        self.assertIn("data-register-auto-open", body)

    def test_anonymous_series_page_modal_carries_no_csrf_cookie(self):
        from allauth.socialaccount.models import SocialApp
        from django.contrib.sites.models import Site
        from django.core.cache import cache

        cache.delete("available_providers")
        site = Site.objects.get_current()
        for provider, name in (("google", "Google"), ("github", "GitHub"), ("slack", "Slack")):
            app, _ = SocialApp.objects.get_or_create(
                provider=provider,
                defaults={"name": name, "client_id": f"{provider}-client", "secret": "sec"},
            )
            app.sites.add(site)
        self.addCleanup(cache.delete, "available_providers")

        body = self.client.get(self.page).content.decode()
        self.assertIn('id="series-register-dialog"', body)
        self.assertIn('id="series-register-email-form"', body)
        self.assertIn("Continue with Google", body)
        self.assertIn("Continue with GitHub", body)
        self.assertIn("Continue with Slack", body)
        self.assertIn('class="auth-or"', body)
        self.assertIn("Already have an account?", body)
        # Social buttons appear before the email form.
        self.assertLess(
            body.index("Continue with Google"), body.index('id="series-register-email-form"')
        )
        self.assertNotIn('name="csrfmiddlewaretoken"', body)
        self.assertNotIn("csrftoken", self.client.cookies)

    def test_signin_uses_canonical_return_and_unverified_member_goes_to_onboarding(self):
        response = self.client.post(self.register)
        self.assertEqual(parse_qs(urlsplit(response["Location"]).query)["next"], [self.page])
        generic = User.objects.create_user(username="new-member", email="new@example.test")
        self.client.force_login(generic)
        response = self.client.post(self.register)
        self.assertRedirects(response, reverse("onboarding:start", args=["series"]))
        self.assertEqual(
            self.client.session["onboarding_carry"]["series"]["context"],
            {
                "series": str(self.series.pk),
            },
        )
        self.assertFalse(SeriesRegistration.objects.exists())

    def test_series_access_gate_applies_even_when_the_child_event_is_open(self):
        self.series.required_level = LEVEL_BASIC
        self.series.save(update_fields=["required_level"])
        event = self.event("open-child")
        self.client.force_login(self.member)

        self.assertNotContains(self.client.get(self.page), "Register for all sessions")
        self.assertEqual(self.client.post(self.register).status_code, 403)
        self.assertFalse(SeriesRegistration.objects.exists())

        from events.series_registration import may_enroll_series_member

        self.assertFalse(may_enroll_series_member(self.member, event))

    def test_skip_accepts_a_legacy_published_session_that_has_not_started(self):
        event = self.event("legacy-published")
        self.client.force_login(self.member)
        self.assertRedirects(self.client.post(self.register), self.page)
        seat = EventRegistration.objects.get(event=event, user=self.member)
        self.assertEqual(seat.status, EventRegistration.Status.CONFIRMED)
        Event.objects.filter(pk=event.pk).update(status="completed")

        skip = reverse(
            "event-series-skip", kwargs={"slug": self.series.slug, "public_id": event.public_id}
        )
        self.assertRedirects(self.client.post(skip), self.page)
        seat.refresh_from_db()
        self.assertEqual(seat.status, EventRegistration.Status.CANCELLED)
        self.assertTrue(
            SeriesOccurrenceOptOut.objects.filter(event=event, user=self.member).exists()
        )

    def test_signup_seats_future_legacy_published_session_without_queueing_invitations(self):
        from community_base.jobs.models import JobIntent

        future = self.event("legacy-future", status="completed")
        previous_start = timezone.now() - timedelta(days=2)
        previous = self.event(
            "legacy-previous",
            status="completed",
            start_datetime=previous_start,
            end_datetime=previous_start + timedelta(hours=1),
        )
        self.client.force_login(self.member)

        self.assertRedirects(self.client.post(self.register), self.page)

        future.refresh_from_db()
        previous.refresh_from_db()
        self.assertEqual((future.status, previous.status), ("upcoming", "completed"))
        seats = EventRegistration.objects.filter(user=self.member)
        self.assertEqual(list(seats.values_list("event_id", "status")), [(future.pk, "confirmed")])
        self.assertFalse(JobIntent.objects.filter(handler="events.invite_audiences").exists())

    def test_signed_in_view_has_csrf_and_retains_individual_skip_after_explicit_rejoin(self):
        first = self.event("native-first")
        skipped = self.event("native-skipped")
        direct = self.event("native-direct")
        EventRegistration.objects.create(
            event=direct,
            user=self.member,
            normalized_email=self.member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        no_access = self.event("native-access-gated", required_level=LEVEL_BASIC)
        full = self.event("native-full", max_participants=1)
        EventRegistration.objects.create(
            event=full,
            normalized_email="other@example.test",
            status=EventRegistration.Status.PENDING_VERIFICATION,
        )
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        self.assertEqual(client.post(self.register).status_code, 403)
        page = client.get(self.page)
        self.assertContains(page, 'name="csrfmiddlewaretoken"')
        csrf = page.cookies["csrftoken"].value
        self.assertRedirects(client.post(self.register, {"csrfmiddlewaretoken": csrf}), self.page)
        active = client.get(self.page)
        self.assertContains(active, "Cancel series registration")
        self.assertNotContains(active, "Register for all sessions")
        member_seats = EventRegistration.objects.filter(user=self.member)
        self.assertEqual(
            set(member_seats.values_list("event_id", flat=True)),
            {first.pk, skipped.pk, direct.pk},
        )
        self.assertEqual(
            set(EventRegistrationMeta.objects.values_list("registration__event_id", flat=True)),
            {first.pk, skipped.pk},
        )
        self.assertFalse(
            EventRegistration.objects.filter(event__in=[no_access, full], user=self.member).exists()
        )

        skip_url = reverse(
            "event-series-skip", kwargs={"slug": self.series.slug, "public_id": skipped.public_id}
        )
        self.assertRedirects(client.post(skip_url, {"csrfmiddlewaretoken": csrf}), self.page)
        self.assertTrue(
            SeriesOccurrenceOptOut.objects.filter(event=skipped, user=self.member).exists()
        )
        self.assertContains(client.get(self.page), "Skipped")
        self.assertRedirects(client.post(self.register, {"csrfmiddlewaretoken": csrf}), self.page)
        self.assertRedirects(client.post(self.cancel, {"csrfmiddlewaretoken": csrf}), self.page)
        self.assertFalse(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
        self.assertRedirects(client.post(self.register, {"csrfmiddlewaretoken": csrf}), self.page)
        self.assertEqual(
            dict(member_seats.values_list("event_id", "status")),
            {first.pk: "confirmed", direct.pk: "confirmed", skipped.pk: "cancelled"},
        )

    def test_series_registration_query_count_is_independent_of_session_count(self):
        """One POST costs the same statements for 2 sessions as for 6 (O(1), not O(N))."""

        def queries_for_register(slug: str, username: str, public_base: int, count: int) -> int:
            series = EventSeries.objects.create(name=slug, slug=slug)
            now = timezone.now()
            for index in range(count):
                event = Event.objects.create(
                    title=f"{slug} session {index}",
                    slug=f"{slug}-s-{index}",
                    description="A synthetic series session.",
                    start_datetime=now + timedelta(days=3 + index),
                    end_datetime=now + timedelta(days=3 + index, hours=1),
                    status="upcoming",
                    tags=encode_event_tags(event_type="webinar", season=None, episode=None),
                    event_series=series,
                    series_position=index + 1,
                    public_id=public_base + index,
                )
                EventHost.objects.create(event=event, host=self.speaker, role="speaker")
            member = User.objects.create_user(username=username, email=f"{username}@example.test")
            EmailAddress.objects.create(user=member, email=member.email, verified=True)
            LearnerProfile.objects.create(user=member, about_me="Practise data engineering")
            client = Client(enforce_csrf_checks=True)
            client.force_login(member)
            page = reverse("event-series-detail", kwargs={"slug": series.slug})
            csrf = client.get(page).cookies["csrftoken"].value
            register = reverse("event-series-register", kwargs={"slug": series.slug})
            with CaptureQueriesContext(connection) as seen:
                response = client.post(register, {"csrfmiddlewaretoken": csrf})
            self.assertRedirects(response, page)
            self.assertEqual(EventRegistration.objects.filter(user=member).count(), count)
            self.assertEqual(
                EventRegistrationMeta.objects.filter(
                    registration__event__event_series=series
                ).count(),
                count,
            )
            return len(seen)

        small = queries_for_register("query-small", "query-small-member", 9710, 2)
        large = queries_for_register("query-large", "query-large-member", 9810, 6)
        self.assertEqual(small, large)
