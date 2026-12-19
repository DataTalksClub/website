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

from onboarding.tests.helpers import answered_member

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
        self.assertInHTML(
            '<button type="submit" data-busy-label="" data-registration-submit '
            'class="cta cta-primary registration-submit-button interactive-lift">Register</button>',
            form,
        )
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

    def test_signed_in_row_renders_inline_one_click_without_a_dialog(self) -> None:
        """A signed-in visitor gets one inline Register submit (t4430u).

        No confirm modal: no second Register behind a greeting, no repeated
        address, and no email or name fields (the account supplies them).
        """

        from django.contrib.auth import get_user_model

        user = get_user_model().objects.create_user(
            username="inline_u", email="inline_u@example.com", password="pw"
        )
        request = RequestFactory().get(PUBLIC_PATH)
        request.user = user
        body = render_to_string(
            "public/event_detail.html",
            {
                "event": _event(),
                "event_state": "upcoming",
                "event_hero_class": "event-hero-grid event-hero-grid-plain",
                "canonical_url": f"https://datatalks.club{PUBLIC_PATH}",
                "seo_title": "Form check",
                "seo_description": "Webinar.",
                "DARK_MODE": False,
            },
            request=request,
        )

        form = re.search(r'<form\s[^>]*id="event-register-one-click-form".*?</form>', body, re.S)
        self.assertIsNotNone(form)
        assert form is not None
        one_click = form.group(0)
        self.assertIn(f'action="{PUBLIC_PATH}/register"', one_click)
        self.assertNotIn('name="email"', one_click)
        self.assertNotIn('name="display_name"', one_click)
        self.assertIn(">Register</button>", one_click)
        section = re.search(r'<section\s[^>]*class="event-register".*?</section>', body, re.S)
        self.assertIsNotNone(section)
        assert section is not None
        card = section.group(0)
        self.assertNotIn("<dialog", card)
        self.assertNotIn("Welcome,", card)
        self.assertNotIn("event-register-avatar", card)
        self.assertNotIn("event-register-who-email", card)

    def test_registered_outcome_is_a_focused_alert_that_replaces_the_form(self) -> None:
        body = self.render(query="?registered=ok")

        self.assertRegex(
            body,
            r'class="event-register-done"\s+role="alert"\s+'
            r'tabindex="-1"\s+data-focus-error-summary\s*>\s*'
            r"<strong>You're registered for this event\.</strong>",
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

        from community_base.events.models import Event, EventHost, EventSeries, Host
        from django.utils import timezone

        from events.identity import encode_event_tags

        self.series = EventSeries.objects.create(slug="test-register-series", name="Series")
        self.event = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9480,
            slug="query-budget-event",
            title="Query Budget Event",
            description="Registration timing fixture.",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
            status="upcoming",
            start_datetime=timezone.now() + timedelta(days=5),
            event_series=self.series,
        )
        speaker = Host.objects.create(name="Budget host", slug="registration-budget-host")
        EventHost.objects.create(event=self.event, host=speaker, role="speaker")
        self.url = f"/events/{self.event.public_id}/{self.event.slug}/register"

    def test_warm_anonymous_post_stays_within_query_budget_and_preserves_verification(self) -> None:
        """A visitor's email form holds a pending seat at once (t4430u).

        No questionnaire: the POST seats the address as pending and queues
        only the seat's own verification email, sent by the deferred job.
        """

        from community_base.events.models import EventRegistration
        from community_base.mail.models import EmailDelivery
        from django.db import connection
        from django.test import Client
        from django.test.utils import CaptureQueriesContext

        from content.public_views import (
            EVENT_REGISTRATION_MARKER_COOKIE,
            EVENT_REGISTRATION_SESSION_KEY,
        )

        Client().post(
            self.url,
            {"email": "warm@example.com", "display_name": "Warm", "newsletter_consent": "on"},
        )
        client = Client()
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(
                self.url,
                {"email": "anon@example.com", "display_name": "Anon", "newsletter_consent": "on"},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/events/{self.event.public_id}/{self.event.slug}")
        self.assertLessEqual(len(ctx), 20, msg=f"Expected <= 20 queries, got {len(ctx)}")
        seat = EventRegistration.objects.get(event=self.event, normalized_email="anon@example.com")
        self.assertEqual(seat.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertIsNone(seat.user_id)
        self.assertEqual(seat.display_name, "Anon")
        self.assertTrue(seat.newsletter_consent)
        remembered = client.session[EVENT_REGISTRATION_SESSION_KEY]
        self.assertEqual(remembered[str(self.event.pk)]["email"], "anon@example.com")
        self.assertEqual(response.cookies[EVENT_REGISTRATION_MARKER_COOKIE].value, "1")
        intents = EmailDelivery.objects.filter(
            purpose="event-registration-verify", recipient_email="anon@example.com"
        )
        # The seat's own verification email is the only mail until the link is
        # clicked: no questionnaire, no confirmation yet.
        self.assertEqual(intents.count(), 1)

    def test_warm_authenticated_post_stays_within_query_budget_and_is_idempotent(self) -> None:
        from unittest.mock import patch

        from community_base.events.models import EventRegistration
        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery
        from django.conf import settings
        from django.core.cache import caches
        from django.db import connection
        from django.test import Client, override_settings
        from django.test.utils import CaptureQueriesContext

        from accounts.models import User
        from content.public_views import EVENT_REGISTRATION_SESSION_KEY
        from event_registrants.models import EventRegistrationMeta
        from event_registrants.registrant_mail import (
            CONFIRMED_HANDLER,
            registration_confirmed_job,
        )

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

        default_cache = caches["default"]
        anon_cache = caches["anonymous_pages"]
        cache_writes: list[str] = []

        def _wrap(label, orig):
            def _wrapped(*args, **kwargs):
                cache_writes.append(label)
                return orig(*args, **kwargs)

            return _wrapped

        with (
            override_settings(COMMUNITY_BASE=relay_cfg, ANONYMOUS_PAGE_CACHE_ENABLED=True),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            patch("events.registration._can_precheck_email_on_replica", return_value=True),
        ):
            warm_client = Client()
            warm_client.force_login(answered_member(warm_user))
            warm_client.post(self.url, {})

            client = Client()
            client.force_login(answered_member(user))
            with (
                patch.object(
                    default_cache, "set", side_effect=_wrap("default.set", default_cache.set)
                ),
                patch.object(
                    default_cache,
                    "set_many",
                    side_effect=_wrap("default.set_many", default_cache.set_many),
                ),
                patch.object(
                    default_cache,
                    "delete",
                    side_effect=_wrap("default.delete", default_cache.delete),
                ),
                patch.object(
                    default_cache,
                    "delete_many",
                    side_effect=_wrap("default.delete_many", default_cache.delete_many),
                ),
                patch.object(anon_cache, "set", side_effect=_wrap("anon.set", anon_cache.set)),
                patch.object(
                    anon_cache,
                    "set_many",
                    side_effect=_wrap("anon.set_many", anon_cache.set_many),
                ),
                self.captureOnCommitCallbacks(execute=True),
                CaptureQueriesContext(connection) as ctx,
            ):
                response = client.post(self.url, {})

            # The next request clears the connection query log.
            measured = list(ctx)
            # Replay must remain idempotent and send no second confirmation email.
            replay = client.post(self.url, {})

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"/events/{self.event.public_id}/{self.event.slug}?registered=ok"
        )
        self.assertEqual(replay.status_code, 302)
        # The confirmed address rides the event read. PostgreSQL inserts
        # the seat and metadata together, followed by the durable mail intent.
        primary_sql = [
            q["sql"]
            for q in measured
            if q["sql"].startswith(("INSERT", "UPDATE", "DELETE", "WITH"))
            or "FOR UPDATE" in q["sql"]
        ]
        reads = [q["sql"] for q in measured if q["sql"].startswith("SELECT")]
        event_reads = [sql for sql in reads if 'FROM "events_event"' in sql]
        self.assertEqual(len(event_reads), 1)
        self.assertNotIn('"transcript_text"', event_reads[0])
        self.assertNotIn('"event_qna_eventqnasession"', event_reads[0])
        self.assertIn('"courses_emailverification"', event_reads[0])
        self.assertEqual(sum('"courses_emailverification"' in sql for sql in reads), 1)
        from onboarding.pg_writes import is_postgres

        if is_postgres():
            self.assertEqual(len(primary_sql), 2)
            self.assertIn("event_registrants_eventregistrationmeta", primary_sql[0])
        else:
            self.assertLessEqual(len(primary_sql), 4)
        self.assertLessEqual(
            len(cache_writes), 3, msg=f"Expected <= 3 cache ops, got {cache_writes}"
        )
        self.assertNotIn(EVENT_REGISTRATION_SESSION_KEY, client.session)

        reg = EventRegistration.objects.get(event=self.event, normalized_email="auth_u@example.com")
        self.assertEqual(reg.status, EventRegistration.Status.CONFIRMED)
        self.assertEqual(reg.user_id, user.pk)
        self.assertTrue(EventRegistrationMeta.objects.filter(registration=reg).exists())

        intents = list(
            JobIntent.objects.filter(
                handler=CONFIRMED_HANDLER, payload__registration_id=str(reg.pk)
            )
        )
        self.assertEqual(len(intents), 1)
        registration_confirmed_job(None, intents[0].payload)
        self.assertEqual(
            EmailDelivery.objects.filter(
                purpose="event-registration-confirmed", recipient_email="auth_u@example.com"
            ).count(),
            1,
        )

    def test_verified_event_precheck_cannot_confirm_a_different_address(self):
        from unittest.mock import patch

        from django.utils import timezone

        from courses.models.email_verification import EmailVerification
        from events.registration import register_seat, registration_event

        verified = "confirmed@example.invalid"
        EmailVerification.objects.create(email_normalized=verified, confirmed_at=timezone.now())
        with patch("events.registration._can_precheck_email_on_replica", return_value=True):
            event = registration_event(str(self.event.public_id), verified)
        with patch("events.registration.send_seat_verification"):
            seat = register_seat(
                event,
                account=None,
                email="different@example.invalid",
                display_name="Test",
                newsletter_consent=False,
            )
        self.assertFalse(seat.confirmed)

    def test_conflicting_seat_insert_preserves_original_metadata(self):
        from community_base.events.models import EventRegistration
        from django.utils import timezone

        from events.registration import _insert_seats_with_metadata

        def seat():
            return EventRegistration(event=self.event, normalized_email="fixture@example.invalid")

        first = seat()
        now = timezone.now()
        self.assertEqual(
            _insert_seats_with_metadata(
                [first],
                company="First",
                sponsor_sharing_consent=True,
                sponsor_sharing_consented_at=now,
            ),
            {self.event.pk: first.pk},
        )
        self.assertEqual(_insert_seats_with_metadata([seat()], company="Second"), {})
        self.assertEqual(first.meta.company, "First")
        self.assertIs(first.meta.sponsor_sharing_consent, True)
        self.assertEqual(first.meta.sponsor_sharing_consented_at, now)

    def test_public_event_register_uses_replica_until_write_and_skips_claim_when_confirmed(
        self,
    ) -> None:
        from unittest.mock import patch

        from django.conf import settings
        from django.db import connections, router
        from django.http import HttpResponse
        from django.test import RequestFactory, override_settings
        from django.utils import timezone

        from accounts.models import User
        from core import db_router
        from core.db_router import PrimaryReplicaRouter, ReadReplicaMiddleware
        from courses.models.email_verification import EmailVerification
        from courses.services import email_verification
        from events.registration import _can_precheck_email_on_replica, register_seat

        self.assertIn("public-event-register", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

        dbs = {
            "default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
            "replica": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"},
        }
        router_instance = PrimaryReplicaRouter()
        observed: list[str] = []

        def fake_view(_request):
            observed.append(router_instance.db_for_read(EmailVerification))
            db_router._wrote_in_request.set(True)
            observed.append(router_instance.db_for_read(EmailVerification))
            return HttpResponse("", status=302)

        with (
            override_settings(DATABASES=dbs),
            patch.object(connections["default"], "in_atomic_block", False),
            patch.object(db_router, "primary_wal_lsn", return_value="16/B374D848"),
        ):
            response = ReadReplicaMiddleware(fake_view)(RequestFactory().post(self.url))

        self.assertEqual(observed, ["replica", "default"])
        self.assertIn(db_router.READ_YOUR_OWN_WRITES_COOKIE, response.cookies)

        # When replica precheck sees a confirmed EmailVerification, register_seat
        # skips email_verification.claim() on the primary and still confirms the seat.
        user = User.objects.create_user(
            username="rep_u", email="rep_u@example.com", password="pw", newsletter_subscribed=True
        )
        EmailVerification.objects.create(
            email_normalized="rep_u@example.com", confirmed_at=timezone.now()
        )
        orig_db_for_read = router.db_for_read

        def replica_for_ev(model, **hints):
            if model is EmailVerification:
                return "replica"
            return orig_db_for_read(model, **hints)

        with (
            patch.object(connections["default"], "in_atomic_block", False),
            patch.object(router, "db_for_read", side_effect=replica_for_ev),
        ):
            self.assertTrue(_can_precheck_email_on_replica())

        with (
            patch("events.registration._can_precheck_email_on_replica", return_value=True),
            patch.object(email_verification, "claim", wraps=email_verification.claim) as claim_spy,
        ):
            seat = register_seat(
                self.event,
                account=user,
                email=user.email,
                display_name="Rep User",
                newsletter_consent=False,
                defer_confirmed_mail=True,
            )
        self.assertTrue(seat.confirmed)
        claim_spy.assert_not_called()

    def test_published_version_cache_invalidates_on_save(self) -> None:
        from core.mail_templates import published_version
        from core.models import MailTemplatePublication

        self.assertEqual(published_version("event-registration-verify"), 1)
        pub = MailTemplatePublication.objects.create(key="event-registration-verify", version=3)
        self.assertEqual(published_version("event-registration-verify"), 3)
        pub.version = 4
        pub.save(update_fields=["version"])
        self.assertEqual(published_version("event-registration-verify"), 4)

    def test_undecided_member_and_unconfirmed_member_use_deferred_jobs(self) -> None:
        from unittest.mock import patch

        from community_base.events.models import EventRegistration
        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery
        from django.conf import settings
        from django.test import Client, override_settings
        from django.utils import timezone

        from accounts.models import User
        from courses.models.email_verification import EmailVerification
        from event_registrants.registrant_mail import (
            CONFIRMED_HANDLER,
            VERIFICATION_HANDLER,
            seat_verification_job,
        )

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        undecided = User.objects.create_user(
            username="undecided_u",
            email="undecided_u@example.com",
            password="pw",
            newsletter_subscribed=False,
        )
        EmailVerification.objects.create(
            email_normalized="undecided_u@example.com", confirmed_at=timezone.now()
        )
        unconfirmed = User.objects.create_user(
            username="unconf_u",
            email="unconf_u@example.com",
            password="pw",
            newsletter_subscribed=True,
        )

        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
        ):
            c1 = Client()
            c1.force_login(answered_member(undecided))
            r1 = c1.post(self.url, {"newsletter_consent": "on"})
            self.assertEqual(r1.status_code, 302)
            self.assertIn("registered=ok", r1["Location"])
            undecided.refresh_from_db()
            self.assertTrue(undecided.newsletter_subscribed)

            c2 = Client()
            c2.force_login(answered_member(unconfirmed, verify=False))
            r2 = c2.post(self.url, {})
            self.assertEqual(r2.status_code, 302)

        reg_unconf = EventRegistration.objects.get(
            event=self.event, normalized_email="unconf_u@example.com"
        )
        self.assertEqual(reg_unconf.status, EventRegistration.Status.PENDING_VERIFICATION)
        self.assertEqual(
            JobIntent.objects.filter(
                handler=CONFIRMED_HANDLER,
                payload__registration_id=str(
                    EventRegistration.objects.get(
                        event=self.event, normalized_email="undecided_u@example.com"
                    ).pk
                ),
            ).count(),
            1,
        )
        verif_intent = JobIntent.objects.get(
            handler=VERIFICATION_HANDLER, payload__registration_id=str(reg_unconf.pk)
        )
        seat_verification_job(None, verif_intent.payload)
        self.assertEqual(
            EmailDelivery.objects.filter(
                purpose="event-registration-verify", recipient_email="unconf_u@example.com"
            ).count(),
            1,
        )

    def test_unconfirmed_member_with_recent_request_stays_within_primary_budget(self) -> None:
        from unittest.mock import patch

        from django.conf import settings
        from django.db import connection
        from django.test import Client, override_settings
        from django.test.utils import CaptureQueriesContext
        from django.utils import timezone

        from accounts.models import User
        from content.public_views import EVENT_REGISTRATION_SESSION_KEY
        from courses.models.email_verification import EmailVerification

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        user = User.objects.create_user(
            username="recent_unconf",
            email="recent_unconf@example.com",
            password="pw",
            newsletter_subscribed=True,
        )
        EmailVerification.objects.create(
            email_normalized="recent_unconf@example.com",
            requested_at=timezone.now(),
        )
        client = Client()
        client.force_login(answered_member(user, verify=False))

        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            CaptureQueriesContext(connection) as ctx,
        ):
            response = client.post(self.url, {})

        self.assertEqual(response.status_code, 302)
        self.assertNotIn(EVENT_REGISTRATION_SESSION_KEY, client.session)
        primary_sql = [
            q["sql"]
            for q in ctx
            if (q["sql"].startswith(("INSERT", "UPDATE", "DELETE")) or "FOR UPDATE" in q["sql"])
        ]
        self.assertLessEqual(
            len(primary_sql) + 1,
            5,
            msg=(
                f"Expected <= 5 primary SQL (incl WAL LSN), got {len(primary_sql) + 1}: "
                f"{primary_sql}"
            ),
        )

    def test_invalidate_event_record_caches_on_commit_uses_set_many_pickled(self) -> None:
        import pickle
        from unittest.mock import MagicMock, patch

        from django.db import transaction

        from events.queries import invalidate_event_record_caches_on_commit

        backend = MagicMock()
        with (
            patch("core.ttl_cache.SharedTTLCache._backend", return_value=backend),
            self.captureOnCommitCallbacks(execute=True),
        ):
            with transaction.atomic():
                invalidate_event_record_caches_on_commit()

        backend.set_many_pickled.assert_called_once()
        backend.set_many.assert_not_called()
        items = backend.set_many_pickled.call_args.args[0]
        self.assertEqual(len(items), 2)
        for blob, ttl in items.values():
            self.assertIsInstance(pickle.loads(blob), str)
            self.assertGreater(ttl, 0)

    def test_job_batch_flush_failure_rolls_back_seat(self) -> None:
        from unittest.mock import patch

        from community_base.events.models import EventRegistration
        from django.conf import settings
        from django.test import Client, override_settings
        from django.utils import timezone

        from accounts.models import User
        from courses.models.email_verification import EmailVerification

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        user = User.objects.create_user(
            username="flush_fail_u",
            email="flush_fail_u@example.com",
            password="pw",
            newsletter_subscribed=True,
        )
        EmailVerification.objects.create(
            email_normalized="flush_fail_u@example.com", confirmed_at=timezone.now()
        )
        client = Client()
        client.force_login(answered_member(user))

        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch(
                "courses.services.registration_flow._flush_job_intent_batch",
                side_effect=RuntimeError("boom"),
            ),
        ):
            with self.assertRaises(RuntimeError):
                client.post(self.url, {})

        self.assertFalse(
            EventRegistration.objects.filter(
                event=self.event, normalized_email="flush_fail_u@example.com"
            ).exists()
        )


class EventRegistrationCardAndSidebarGatingTests(TestCase):
    """Social login choices on the event card and registered-only sidebar links."""

    def setUp(self) -> None:
        from datetime import timedelta

        from allauth.socialaccount.models import SocialApp
        from django.contrib.sites.models import Site
        from django.core.cache import cache
        from django.utils import timezone

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        cache.delete("available_providers")
        self.addCleanup(cache.delete, "available_providers")
        site = Site.objects.get_current()
        for provider, name in (("google", "Google"), ("github", "GitHub"), ("slack", "Slack")):
            app = SocialApp.objects.create(
                provider=provider,
                name=name,
                client_id=f"{provider}-client",
                secret=f"{provider}-secret",
            )
            app.sites.add(site)

        self.event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Unified Registration Event",
            event_type="podcast",
            speakers=[("janedoe", "Jane Doe")],
            description="Event description.",
            starts_at=timezone.now() + timedelta(days=5),
        )
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"

    def test_signed_out_card_renders_social_logins_above_email_form_without_csrf(self) -> None:
        from urllib.parse import quote

        from django.test import override_settings

        with override_settings(EVENT_DEFAULT_STREAM_URL="https://www.youtube.com/datatalksclub"):
            response = self.client.get(self.path)
            body = response.content.decode()

        self.assertIn("Continue with Google", body)
        self.assertIn("Continue with GitHub", body)
        self.assertIn("Continue with Slack", body)
        self.assertIn(f"next={quote(self.path, safe='')}", body)
        self.assertIn('class="auth-or"', body)
        self.assertIn('id="event-register-email-form"', body)
        self.assertIn("Already have an account?", body)
        # Unified card: no grey header strip, no required-fields boilerplate, no CSRF cookie leak.
        self.assertNotIn('class="event-register-head"', body)
        self.assertNotIn("Fields marked", body)
        self.assertNotIn('<input type="hidden" name="csrfmiddlewaretoken"', body)
        self.assertNotIn("csrftoken", response.cookies)
        # Social buttons appear before the email form.
        self.assertLess(
            body.index("Continue with Google"), body.index('id="event-register-email-form"')
        )

    def test_upcoming_sidebar_hides_youtube_and_qna_until_registered(self) -> None:
        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model
        from django.test import override_settings

        with override_settings(EVENT_DEFAULT_STREAM_URL="https://www.youtube.com/datatalksclub"):
            # Unregistered anonymous visitor sees neither Live on YouTube nor Q&A.
            anon_body = self.client.get(self.path).content.decode()
            self.assertNotIn('data-testid="event-location"', anon_body)
            self.assertNotIn("Live on YouTube", anon_body)
            self.assertNotIn('data-testid="event-qna-link"', anon_body)
            self.assertNotIn("Ask a question", anon_body)

            # Signed-in unregistered user also sees neither.
            member = get_user_model().objects.create_user(
                username="unreg_member", email="unreg@example.invalid", password="pw"
            )
            self.client.force_login(member)
            unreg_body = self.client.get(self.path).content.decode()
            self.assertNotIn('data-testid="event-location"', unreg_body)
            self.assertNotIn("Live on YouTube", unreg_body)
            self.assertNotIn('data-testid="event-qna-link"', unreg_body)
            self.assertNotIn("Ask a question", unreg_body)

            # Confirmed registered attendee sees BOTH Live on YouTube and Q&A.
            EventRegistration.objects.create(
                event=self.event,
                user=member,
                original_email=member.email,
                normalized_email=member.email,
                status=EventRegistration.Status.CONFIRMED,
            )
            reg_body = self.client.get(self.path).content.decode()
            self.assertIn('data-testid="event-location"', reg_body)
            self.assertIn("Live on YouTube", reg_body)
            self.assertIn("youtube.com/datatalksclub", reg_body)
            self.assertIn('data-testid="event-qna-link"', reg_body)
            self.assertIn("Ask a question", reg_body)

    def test_registered_member_without_bio_gets_the_profile_nudge(self) -> None:
        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model

        member = get_user_model().objects.create_user(
            username="nudge_member", email="nudge@example.invalid", password="pw"
        )
        EventRegistration.objects.create(
            event=self.event,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        self.client.force_login(member)
        body = self.client.get(self.path).content.decode()
        self.assertIn("You're registered for this event.", body)
        self.assertIn("Complete your profile", body)
        self.assertIn('href="/accounts/settings/"', body)

    def test_registered_member_with_bio_gets_no_nudge(self) -> None:
        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model

        from courses.models.learner_profile import ensure_learner_profile

        member = get_user_model().objects.create_user(
            username="nonudge_member", email="nonudge@example.invalid", password="pw"
        )
        profile = ensure_learner_profile(member)
        profile.about_me = "A finished profile"
        profile.save(update_fields=["about_me"])
        EventRegistration.objects.create(
            event=self.event,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        self.client.force_login(member)
        body = self.client.get(self.path).content.decode()
        self.assertIn("You're registered for this event.", body)
        self.assertNotIn("Complete your profile", body)

    def test_past_event_gates_youtube_recording_hides_qna_and_places_chips_below_about(
        self,
    ) -> None:
        from datetime import timedelta

        from community_base.events.models import Event, EventSeries
        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        series = EventSeries.objects.create(slug="past-gating-series", name="Past Gating Series")
        recording_url = "https://www.youtube.com/watch?v=pastrec123"
        past_event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Past Gated Recording Event",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="About this past webinar.",
            starts_at=timezone.now() - timedelta(days=5),
            status="completed",
        )
        Event.objects.filter(pk=past_event.pk).update(
            description_html="<p>About this past webinar.</p>",
            materials=[{"label": "Watch on YouTube", "url": recording_url}],
            event_series=series,
        )
        past_path = f"/events/{past_event.public_id}/{past_event.slug}"

        # Signed-out visitor: YouTube recording URL is hidden, sign-in prompt is shown, Q&A hidden.
        anon_body = self.client.get(past_path).content.decode()
        self.assertNotIn(recording_url, anon_body)
        self.assertNotIn("Watch on YouTube", anon_body)
        self.assertIn('data-testid="event-recording-gated"', anon_body)
        self.assertIn('data-testid="event-recording-card"', anon_body)
        self.assertIn("Sign in to watch", anon_body)
        self.assertNotIn('data-testid="event-qna-link"', anon_body)
        self.assertNotIn("Ask a question", anon_body)
        # Series chip sits below "About the event" and above "Speakers" / "About the speakers".
        self.assertLess(
            anon_body.index('id="event-about-heading"'),
            anon_body.index('class="event-cohort"'),
        )
        self.assertLess(
            anon_body.index('class="event-cohort"'),
            anon_body.index('id="event-speakers-heading"'),
        )

        # Signed-in user: sees the YouTube recording link, still no Q&A after the event.
        member = get_user_model().objects.create_user(
            username="past_viewer", email="past@example.invalid", password="pw"
        )
        self.client.force_login(member)
        member_body = self.client.get(past_path).content.decode()
        self.assertIn(recording_url, member_body)
        self.assertIn("Watch on YouTube", member_body)
        self.assertNotIn('data-testid="event-recording-gated"', member_body)
        self.assertNotIn('data-testid="event-recording-card"', member_body)
        self.assertNotIn('data-testid="event-qna-link"', member_body)
        self.assertNotIn("Ask a question", member_body)
