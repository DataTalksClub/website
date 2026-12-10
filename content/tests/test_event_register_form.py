"""The event detail registration form is the shared signup form (forms/_signup_form.html).

The page is rendered directly from its template with an in-memory event record,
so every `?registered=` outcome the POST handler redirects to can be asserted
without depending on which events the reference data currently counts as
upcoming.
"""

from __future__ import annotations

import re

from django.contrib.auth.models import AnonymousUser
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase

PUBLIC_PATH = "/events/4242/form-check"


def _event(**overrides: object) -> dict[str, object]:
    return {
        "title": "Form check",
        "type": "webinar",
        "tags": [],
        "starts_at": "2030-01-01T17:00:00+01:00",
        "display_date": "Jan 1, 2030",
        "display_clock": "17:00 CET",
        "registration_count": 0,
        "links": [],
        "banner_url": "",
        "description_html": "",
        "speakers": [],
        "public_path": PUBLIC_PATH,
        "collect_company": False,
        "sponsor_sharing_enabled": False,
        "sponsor_name": "",
        **overrides,
    }


class EventRegisterFormTests(TestCase):
    def render(self, *, state: str = "upcoming", query: str = "", **event: object) -> str:
        request = RequestFactory().get(f"{PUBLIC_PATH}{query}")
        request.user = AnonymousUser()
        return render_to_string(
            "public/event_detail.html",
            {
                "event": _event(**event),
                "event_state": state,
                "event_hero_class": "event-hero-grid event-hero-grid-plain",
                "canonical_url": f"https://datatalks.club{PUBLIC_PATH}",
                "seo_title": "Form check",
                "seo_description": "Webinar.",
                "DARK_MODE": False,
            },
            request=request,
        )

    def form(self, body: str) -> str:
        match = re.search(r'<form\s[^>]*id="event-register-email-form".*?</form>', body, re.S)
        self.assertIsNotNone(match)
        assert match is not None
        return match.group(0)

    def test_empty_form_uses_shared_field_primitives_and_keeps_its_contract(self) -> None:
        form = self.form(self.render())

        self.assertIn(f'action="{PUBLIC_PATH}/register"', form)
        self.assertIn('class="registration-form event-register-form event-register-email"', form)
        self.assertIn("data-register-gate", form)
        self.assertIn("data-signup-form", form)
        self.assertNotIn('name="csrfmiddlewaretoken"', form)
        self.assertEqual(form.count('class="registration-field-label"'), 2)
        self.assertRegex(
            form, r'<label for="id_reg_email" class="registration-field-label">\s*Email'
        )
        self.assertRegex(
            form, r'<label for="id_reg_name" class="registration-field-label">\s*Name \(optional\)'
        )
        self.assertEqual(form.count('class="form-control"'), 2)
        self.assertRegex(
            form, r'<input type="email" name="email"[^>]*required[^>]*id="id_reg_email"'
        )
        self.assertRegex(form, r'<input type="text" name="display_name"[^>]*id="id_reg_name"')
        self.assertIn('class="checkbox-row"', form)
        self.assertIn('name="newsletter_consent"', form)
        self.assertIn('<label for="id_reg_newsletter_consent" class="checkbox-label">', form)
        self.assertIn('class="registration-actions"', form)
        self.assertIn('class="cta cta-primary registration-submit-button interactive-lift"', form)
        self.assertRegex(form, r">Register</button>")
        self.assertNotIn('name="company"', form)
        self.assertNotIn('name="sponsor_sharing_consent"', form)
        self.assertNotIn("aria-invalid", form)

    def test_optional_company_and_sponsor_fields_use_the_same_primitives(self) -> None:
        form = self.form(
            self.render(collect_company=True, sponsor_sharing_enabled=True, sponsor_name="Acme")
        )

        self.assertRegex(
            form, r'<label for="id_reg_company" class="registration-field-label">\s*Company'
        )
        self.assertIn('name="company"', form)
        self.assertIn('name="sponsor_sharing_consent"', form)
        self.assertIn('for="id_reg_sponsor_sharing_consent"', form)
        self.assertIn("(Acme)", form)

    def test_invalid_email_draws_the_error_summary_and_field_error(self) -> None:
        body = self.render(query="?registered=invalid_email")
        form = self.form(body)

        self.assertIn('class="a11y-error-summary"', body)
        self.assertIn("data-focus-error-summary", body)
        self.assertIn('<a href="#id_reg_email">', body)
        self.assertIn('aria-invalid="true"', form)
        self.assertRegex(form, r'aria-describedby="[^"]*id_reg_email-error')
        self.assertIn('aria-errormessage="id_reg_email-error"', form)
        self.assertIn('id="id_reg_email-error"', form)

    def test_registered_outcome_is_a_focused_alert_that_replaces_the_form(self) -> None:
        body = self.render(query="?registered=ok")

        self.assertRegex(
            body,
            r'class="callout callout-info event-register-notice"\s+role="alert"\s+'
            r'tabindex="-1"\s+data-focus-error-summary\s*>\s*<p>\s*'
            r"<strong>You're registered for this event.</strong>",
        )
        self.assertNotIn('class="a11y-error-summary"', body)
        self.assertNotIn('id="event-register-email-form"', body)

    def test_closed_outcome_is_reported_without_a_form(self) -> None:
        for state in ("past", ""):
            with self.subTest(state=state):
                body = self.render(state=state, query="?registered=closed")

                self.assertRegex(
                    body,
                    r'class="callout callout-attention event-register-notice"\s+'
                    r'role="alert"\s+tabindex="-1"\s+data-focus-error-summary',
                )
                self.assertIn("Registration for this event is closed.", body)
                self.assertNotIn('id="event-register-email-form"', body)

    def test_past_event_without_an_outcome_draws_no_registration_band(self) -> None:
        body = self.render(state="past")

        self.assertNotIn('class="band band-lavender event-register-band"', body)
        self.assertNotIn('id="event-register-email-form"', body)


class EventRegisterPostQueryBudgetTests(TestCase):
    """Pin the primary-DB query budget and behavior of POST /events/<id>/<slug>/register."""

    def setUp(self) -> None:
        import uuid
        from datetime import timedelta

        from community_base.events.models import Event, EventSeries
        from django.utils import timezone

        self.series = EventSeries.objects.create(slug="test-register-series", name="Series")
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9480,
            slug="query-budget-event",
            title="Query Budget Event",
            status="upcoming",
            start_datetime=timezone.now() + timedelta(days=5),
            event_series=self.series,
        )
        self.url = f"/events/{self.event.public_id}/{self.event.slug}/register"

    def test_warm_anonymous_post_stays_within_query_budget_and_preserves_verification(self) -> None:
        from unittest.mock import patch

        from community_base.events.models import EventRegistration
        from community_base.mail.models import EmailDelivery
        from django.conf import settings
        from django.db import connection
        from django.test import Client, override_settings
        from django.test.utils import CaptureQueriesContext

        from event_registrants.models import EventRegistrationMeta

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            # Warm per-process TTL caches (template version, academy slug, operational settings).
            Client().post(
                self.url,
                {"email": "warm@example.com", "display_name": "Warm", "newsletter_consent": "on"},
            )

            client = Client()
            with CaptureQueriesContext(connection) as ctx:
                response = client.post(
                    self.url,
                    {
                        "email": "anon@example.com",
                        "display_name": "Anon",
                        "newsletter_consent": "on",
                    },
                )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/events/{self.event.public_id}/{self.event.slug}")
        self.assertLessEqual(len(ctx), 20, msg=f"Expected <= 20 queries, got {len(ctx)}")

        reg = EventRegistration.objects.get(event=self.event, normalized_email="anon@example.com")
        self.assertEqual(reg.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertEqual((reg.abuse_metadata or {}).get("verification_sends"), 1)
        self.assertTrue(EventRegistrationMeta.objects.filter(registration=reg).exists())
        self.assertEqual(
            EmailDelivery.objects.filter(
                purpose="event-registration-verify", recipient_email="anon@example.com"
            ).count(),
            1,
        )

    def test_warm_authenticated_post_stays_within_query_budget_and_is_idempotent(self) -> None:
        from unittest.mock import patch

        from community_base.events.models import EventRegistration
        from community_base.mail.models import EmailDelivery
        from django.conf import settings
        from django.db import connection
        from django.test import Client, override_settings
        from django.test.utils import CaptureQueriesContext

        from accounts.models import User
        from event_registrants.models import EventRegistrationMeta

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        warm_user = User.objects.create_user(
            username="warm_u",
            email="warm_u@example.com",
            password="pw",
            newsletter_subscribed=True,
        )
        user = User.objects.create_user(
            username="auth_u",
            email="auth_u@example.com",
            password="pw",
            newsletter_subscribed=True,
        )
        # A member whose address one of our links confirmed registers at
        # once (intake 223bd9d8); an unconfirmed one is pinned in
        # ``test_event_first_touch``.
        from django.utils import timezone

        from courses.models.email_verification import EmailVerification

        for address in ("warm_u@example.com", "auth_u@example.com"):
            EmailVerification.objects.create(email_normalized=address, confirmed_at=timezone.now())
        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            warm_client = Client()
            warm_client.force_login(warm_user)
            warm_client.post(self.url, {})

            client = Client()
            client.force_login(user)
            with CaptureQueriesContext(connection) as ctx:
                response = client.post(self.url, {})

            # Replay must remain idempotent and send no second confirmation email.
            replay = client.post(self.url, {})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"/events/{self.event.public_id}/{self.event.slug}?registered=ok"
        )
        self.assertEqual(replay.status_code, 302)
        self.assertLessEqual(len(ctx), 18, msg=f"Expected <= 18 queries, got {len(ctx)}")

        reg = EventRegistration.objects.get(event=self.event, normalized_email="auth_u@example.com")
        self.assertEqual(reg.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(reg.user_id, user.pk)
        self.assertTrue(EventRegistrationMeta.objects.filter(registration=reg).exists())
        self.assertEqual(
            EmailDelivery.objects.filter(
                purpose="event-registration-confirmed", recipient_email="auth_u@example.com"
            ).count(),
            1,
        )

    def test_published_version_cache_invalidates_on_save(self) -> None:
        from core.mail_templates import published_version
        from core.models import MailTemplatePublication

        self.assertEqual(published_version("event-registration-verify"), 1)
        pub = MailTemplatePublication.objects.create(key="event-registration-verify", version=3)
        self.assertEqual(published_version("event-registration-verify"), 3)
        pub.version = 4
        pub.save(update_fields=["version"])
        self.assertEqual(published_version("event-registration-verify"), 4)
