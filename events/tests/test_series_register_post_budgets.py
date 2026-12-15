"""Query/cache budgets for POST /events/series/<slug>/register (one-click member path).

Prod (VictoriaLogs, 3h, n=21): p50 573 ms, p95 6275 ms, max 9694 ms with
26-27 SQL (22-23 on the primary, taking up to 6 s) plus 24 Redis cache ops.
The register POST now reads the series, its sessions, the member's seats and
the questionnaire inputs in a single standby statement and writes in O(1)
primary statements: the standing row, the seats, their metadata and one
durable confirmation intent.  The confirmation mail itself is sent by the
``events.series_registration_confirmed`` worker, and the shared cache
generations move once on commit.
"""

from __future__ import annotations

from datetime import timedelta

from allauth.account.models import EmailAddress
from community_base.events.models import (
    Event,
    EventHost,
    EventRegistration,
    EventSeries,
    Host,
    SeriesRegistration,
)
from django.conf import settings
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from accounts.models import User
from courses.models.learner_profile import LearnerProfile
from events.identity import encode_event_tags
from events.series_mail import SERIES_CONFIRMED_HANDLER, series_confirmation_job


def _data_statements(ctx: CaptureQueriesContext) -> list[str]:
    """Data statements only: transaction control is backend noise, not work."""

    kinds = ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH")
    return [q["sql"] for q in ctx if q["sql"].split(" ", 1)[0].upper().rstrip(";") in kinds]


def _primary_writes(statements: list[str]) -> list[str]:
    return [
        sql
        for sql in statements
        if sql.startswith(("INSERT", "UPDATE", "DELETE", "WITH seats AS")) or "FOR UPDATE" in sql
    ]


class SeriesRegisterPostBudgetTests(TestCase):
    """Pin the primary-DB and cache budget of the series register POST."""

    def setUp(self) -> None:
        self.series = EventSeries.objects.create(name="Budget series", slug="budget-series")
        self.speaker = Host.objects.create(name="Budget speaker", slug="budget-speaker")
        now = timezone.now()
        for index in range(4):
            event = Event.objects.create(
                title=f"Budget session {index}",
                slug=f"budget-s-{index}",
                description="A budget series session.",
                start_datetime=now + timedelta(days=3 + index),
                end_datetime=now + timedelta(days=3 + index, hours=1),
                status="upcoming",
                tags=encode_event_tags(event_type="webinar", season=None, episode=None),
                event_series=self.series,
                series_position=index + 1,
                public_id=9100 + index,
            )
            EventHost.objects.create(event=event, host=self.speaker, role="speaker")
        self.member = User.objects.create_user(
            username="budget-member", email="budget@example.test"
        )
        EmailAddress.objects.create(user=self.member, email=self.member.email, verified=True)
        LearnerProfile.objects.create(user=self.member, about_me="Practise data engineering")
        self.url = reverse("event-series-register", kwargs={"slug": self.series.slug})
        self.page = reverse("event-series-detail", kwargs={"slug": self.series.slug})

    def test_register_post_stays_within_query_and_cache_budgets(self) -> None:
        """One POST seats every session in <=5 primary writes and <=8 SQL total."""

        from unittest.mock import patch

        from community_base.jobs.models import JobIntent
        from django.core.cache import caches

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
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
        ):
            client = Client(enforce_csrf_checks=True)
            client.force_login(self.member)
            csrf = client.get(self.page).cookies["csrftoken"].value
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
                    anon_cache, "set_many", side_effect=_wrap("anon.set_many", anon_cache.set_many)
                ),
                # Queries outermost so the on_commit work below (the
                # confirmation intent, the shared generation bump) is
                # recorded too: the capture context runs its callbacks on
                # exit, innermost first, while queries are still recording.
                CaptureQueriesContext(connection) as ctx,
                self.captureOnCommitCallbacks(execute=True),
            ):
                response = client.post(self.url, {"csrfmiddlewaretoken": csrf})
        self.assertRedirects(response, self.page)
        self.assertTrue(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
        self.assertEqual(EventRegistration.objects.filter(user=self.member).count(), 4)
        self.assertEqual(
            EventRegistration.objects.filter(user=self.member, meta__isnull=False).count(),
            4,
        )
        self.assertEqual(JobIntent.objects.filter(handler=SERIES_CONFIRMED_HANDLER).count(), 1)
        statements = _data_statements(ctx)
        writes = _primary_writes(statements)
        # Four primary writes (standing, seats, metadata, confirmation
        # intent); production adds the read-your-writes WAL position lookup,
        # for five primary statements total.
        self.assertLessEqual(
            len(writes),
            4,
            msg=f"Expected <= 4 primary writes, got {len(writes)}: {writes}",
        )
        # Four standby reads (session, member, batch, questionnaire inputs
        # ride the batch) plus the four primary writes.
        self.assertLessEqual(
            len(statements),
            8,
            msg=f"Expected <= 8 SQL, got {len(statements)}: {statements}",
        )
        self.assertLessEqual(
            len(cache_writes), 3, msg=f"Expected <= 3 cache ops, got {cache_writes}"
        )
        self.assertIn("event-series-register", settings.DB_REPLICA_UNTIL_WRITE_URL_NAMES)

    def test_batch_flags_match_member_state(self) -> None:
        """The batch's questionnaire/verified flags mirror the member state API."""

        from events.registration import load_series_register_batch
        from onboarding.services import member_can_reuse, member_email_verified

        cases = [
            ("verified-bio", True, "Practise data engineering"),
            ("verified-nobio", True, ""),
            ("verified-blankbio", True, "   "),
            ("unverified-bio", False, "Practise data engineering"),
        ]
        for username, verified, bio in cases:
            with self.subTest(username=username):
                user = User.objects.create_user(username=username, email=f"{username}@example.test")
                if verified:
                    EmailAddress.objects.create(user=user, email=user.email, verified=True)
                LearnerProfile.objects.create(user=user, about_me=bio)
                batch = load_series_register_batch(self.series.slug, user)
                self.assertEqual(batch.needs_questionnaire, not member_can_reuse(user))
                self.assertEqual(batch.email_verified, member_email_verified(user))

    def test_first_register_post_omits_auto_id_and_inserts_seats(self) -> None:
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value

        with CaptureQueriesContext(connection) as ctx:
            response = client.post(self.url, {"csrfmiddlewaretoken": csrf})

        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        self.assertTrue(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
        seats = EventRegistration.objects.filter(user=self.member, event__event_series=self.series)
        self.assertEqual(seats.filter(status=EventRegistration.Status.CONFIRMED).count(), 4)
        self.assertEqual(seats.filter(meta__isnull=False).count(), 4)

        # SQLite accepts an explicit NULL for an auto-increment primary key.
        # PostgreSQL requires the column to be omitted or assigned DEFAULT.
        quote = connection.ops.quote_name
        meta = SeriesRegistration._meta
        standing_insert = next(
            sql
            for sql in _data_statements(ctx)
            if sql.startswith("INSERT ") and f"INTO {quote(meta.db_table)} (" in sql
        )
        self.assertNotIn(quote(meta.pk.column), standing_insert.split(" VALUES ", 1)[0])

    def test_outbox_failure_rolls_back_standing_seats_and_metadata(self) -> None:
        from unittest.mock import patch

        from event_registrants.models import EventRegistrationMeta
        from events.registration import commit_series_register_batch, load_series_register_batch

        batch = load_series_register_batch(self.series.slug, self.member)
        with patch(
            "events.series_mail.queue_series_confirmation", side_effect=RuntimeError("outbox")
        ):
            with self.assertRaisesRegex(RuntimeError, "outbox"):
                commit_series_register_batch(batch, self.member)
        self.assertFalse(SeriesRegistration.objects.filter(user=self.member).exists())
        self.assertFalse(EventRegistration.objects.filter(user=self.member).exists())
        self.assertFalse(
            EventRegistrationMeta.objects.filter(registration__user=self.member).exists()
        )

    def test_first_post_queues_before_commit_and_only_wakes_worker_after_commit(self) -> None:
        from unittest.mock import patch

        from community_base.jobs.models import JobIntent

        self.client.force_login(self.member)
        with patch("community_base.jobs.dispatch._best_effort_submit") as wake:
            with (
                self.captureOnCommitCallbacks(execute=True),
                CaptureQueriesContext(connection) as ctx,
            ):
                self.assertEqual(self.client.post(self.url).status_code, 302)
                intent = JobIntent.objects.get(handler=SERIES_CONFIRMED_HANDLER)
                wake.assert_not_called()
            wake.assert_called_once_with(intent.pk)
        from onboarding.pg_writes import is_postgres

        if is_postgres():
            statements = _primary_writes(_data_statements(ctx))
            self.assertEqual(len(statements), 3)
            self.assertIn("event_registrants_eventregistrationmeta", statements[1])

    def test_second_post_is_idempotent(self) -> None:
        """Replaying the POST seats nothing twice and queues no second mail."""

        from community_base.jobs.models import JobIntent

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
            self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
        self.assertEqual(EventRegistration.objects.filter(user=self.member).count(), 4)
        self.assertEqual(JobIntent.objects.filter(handler=SERIES_CONFIRMED_HANDLER).count(), 1)

    def test_rejoin_restores_cancelled_series_seats(self) -> None:
        """Cancelling then rejoining restores this standing's seats as confirmed."""

        from community_base.events.registration import cancel_series_registration

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value
        self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
        cancel_series_registration(self.series, self.member)
        self.assertFalse(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
        self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
        seats = EventRegistration.objects.filter(user=self.member)
        self.assertEqual(seats.count(), 4)
        self.assertTrue(all(seat.status == EventRegistration.Status.CONFIRMED for seat in seats))

    def test_confirmation_worker_sends_once_per_standing(self) -> None:
        """The deferred confirmation sends the mail and tolerates a gone standing."""

        from unittest.mock import patch

        from community_base.jobs.models import JobIntent
        from community_base.mail.models import EmailDelivery

        relay_cfg = {**settings.COMMUNITY_BASE, "JOBS_BACKEND": "relay", "RELAY_SUBMIT_ASYNC": True}
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value
        with (
            override_settings(COMMUNITY_BASE=relay_cfg),
            patch("community_base.jobs.backends.relay.submit_async", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
        intent = JobIntent.objects.get(handler=SERIES_CONFIRMED_HANDLER)
        self.assertEqual(series_confirmation_job(None, dict(intent.payload)), "queued")
        self.assertEqual(
            EmailDelivery.objects.filter(
                purpose="series-registration-confirmed",
                recipient_email=self.member.email,
            ).count(),
            1,
        )
        self.assertEqual(
            series_confirmation_job(None, {"standing_id": -1, "series_id": -1, "user_id": -1}),
            "standing_gone",
        )

    def test_gated_child_and_full_session_are_skipped(self) -> None:
        """A gated child and a full session keep the member out; the rest seat."""

        from community_base.kernel.access import LEVEL_BASIC

        gated = Event.objects.create(
            title="Gated child",
            slug="budget-gated",
            description="A gated series session.",
            start_datetime=timezone.now() + timedelta(days=9),
            end_datetime=timezone.now() + timedelta(days=9, hours=1),
            status="upcoming",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
            event_series=self.series,
            series_position=5,
            public_id=9110,
            required_level=LEVEL_BASIC,
        )
        EventHost.objects.create(event=gated, host=self.speaker, role="speaker")
        full = Event.objects.create(
            title="Full session",
            slug="budget-full",
            description="A full series session.",
            start_datetime=timezone.now() + timedelta(days=10),
            end_datetime=timezone.now() + timedelta(days=10, hours=1),
            status="upcoming",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
            event_series=self.series,
            series_position=6,
            public_id=9111,
            max_participants=1,
        )
        EventHost.objects.create(event=full, host=self.speaker, role="speaker")
        EventRegistration.objects.create(
            event=full,
            normalized_email="other@example.test",
            status=EventRegistration.Status.CONFIRMED,
        )
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value
        self.assertRedirects(client.post(self.url, {"csrfmiddlewaretoken": csrf}), self.page)
        seated = set(
            EventRegistration.objects.filter(user=self.member).values_list("event_id", flat=True)
        )
        self.assertEqual(len(seated), 4)
        self.assertNotIn(gated.pk, seated)
        self.assertNotIn(full.pk, seated)

    def test_capped_seat_lock_reads_only_the_primary_key(self) -> None:
        """The capped-session lock query projects the pk, not the wide row.

        ``commit_series_register_batch`` locks the capped sessions only to
        serialize the recount that follows and discards the rows, so reading
        each session's description columns back from the primary would be
        wire and decode time for nothing; the row locks are the same either
        way (intake series-register-post-deep).
        """

        capped = Event.objects.create(
            title="Pinned capped session",
            slug="budget-pinned-capped",
            description="A capped series session.",
            start_datetime=timezone.now() + timedelta(days=9),
            end_datetime=timezone.now() + timedelta(days=9, hours=1),
            status="upcoming",
            tags=encode_event_tags(event_type="webinar", season=None, episode=None),
            event_series=self.series,
            series_position=5,
            public_id=9112,
            max_participants=10,
        )
        EventHost.objects.create(event=capped, host=self.speaker, role="speaker")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member)
        csrf = client.get(self.page).cookies["csrftoken"].value
        with CaptureQueriesContext(connection) as ctx:
            response = client.post(self.url, {"csrfmiddlewaretoken": csrf})
        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        statements = _data_statements(ctx)
        locks = [sql for sql in statements if sql.startswith('SELECT "events_event"."id"')]
        self.assertEqual(len(locks), 1, msg=statements)
        select_list, tail = locks[0].split(" FROM ", 1)
        # One column only: the primary key the lock query discards the row
        # after taking.  (Django aliases the values_list projection ``pk``.)
        self.assertEqual(
            [column.replace(' AS "pk"', "") for column in select_list.split(" ", 1)[1].split(", ")],
            ['"events_event"."id"'],
        )
        self.assertIn("ORDER BY", tail)
        # Same lock semantics on every engine: compare against a plain
        # ``select_for_update`` reference compiled on this backend. Both
        # queries must agree on the FOR UPDATE token — either the engine
        # takes the row lock in both (PostgreSQL) or in neither (SQLite
        # serializes at database level); a divergence fails here instead of
        # branching on backend features.
        reference_sql = str(
            Event.objects.select_for_update(of=("self",))
            .filter(pk=capped.pk)
            .values_list("pk", flat=True)
            .query
        )
        self.assertEqual(
            "FOR UPDATE" in tail,
            "FOR UPDATE" in reference_sql,
            msg=f"{tail} vs {reference_sql}",
        )
        # The full-row lock fetch read every events_event column; none of
        # them may come back during the POST any more.
        self.assertFalse(any('"description_html"' in sql for sql in statements), msg=statements)
        # Behavior is unchanged: the recount under the locks still seats the
        # member on every unfilled session, including the capped one.
        seated = set(
            EventRegistration.objects.filter(user=self.member).values_list("event_id", flat=True)
        )
        self.assertEqual(len(seated), 5)
        self.assertIn(capped.pk, seated)

    def test_standing_insert_leaves_the_identity_id_to_the_database(self) -> None:
        """PostgreSQL rejects ``id = NULL``; SQLite hid it, so pin the column list."""

        client = Client()
        client.force_login(self.member)
        with CaptureQueriesContext(connection) as ctx, self.captureOnCommitCallbacks(execute=True):
            response = client.post(self.url)

        self.assertEqual(response.status_code, 302)
        inserts = [q["sql"] for q in ctx if 'INTO "events_seriesregistration"' in q["sql"]]
        self.assertEqual(len(inserts), 1)
        columns = inserts[0].split("(", 1)[1].split(")", 1)[0].split(", ")
        self.assertNotIn('"id"', columns)
        self.assertTrue(
            SeriesRegistration.objects.filter(series=self.series, user=self.member).exists()
        )
