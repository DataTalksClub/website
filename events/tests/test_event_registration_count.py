"""The public "N registered" count: imported provider rows plus site registrations.

The count is the distinct people registered for an event.  Imported Luma
(approved) and Eventbrite (attending) rows count, and so do the native
``community_base.events.EventRegistration`` rows the site's own register form
writes once they are confirmed (and still after the event marks them attended
or no-show) -- except where the same person
already has an eligible provider row for that event, so nobody counts twice.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from community_base.events.models import Event
from community_base.events.models import EventRegistration as NativeRegistration
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from event_registrants.models import EventOperatorConfig, EventRegistrantIdentity
from event_registrants.models import EventRegistration as ProviderRegistration
from events.pictures import banner_object_key_for
from events.queries import (
    _cached_published_records,
    _published_records_stamp,
    _registration_counts_by_event_id,
    published_event_record,
    published_event_records,
    published_event_records_by_path,
    upcoming_event_records,
)
from test_support.event_pictures import TEST_EVENT_PICTURE

#: The page tests freeze the event clock here so the events below are upcoming.
STABLE_EVENT_NOW = datetime(2026, 8, 12, tzinfo=ZoneInfo("Europe/Berlin"))
STARTS_AT = STABLE_EVENT_NOW + timedelta(days=10)
PUBLIC_ID_BASE = 96_000


def _event(index: int, **overrides: object) -> Event:
    values: dict[str, object] = {
        "content_id": uuid.uuid4(),
        "public_id": PUBLIC_ID_BASE + index,
        "title": f"Registration count event {index}",
        "slug": f"registration-count-event-{index}",
        "status": "upcoming",
        "start_datetime": STARTS_AT + timedelta(hours=index),
        "kind": "standard",
        "tags": ["dtc-type:webinar"],
    }
    values.update(overrides)
    event = Event.objects.create(**values)
    # Every event has a picture (events.pictures); this fixture bypasses the
    # creation path, so it writes the picture row itself.
    object_key, sha256_hex, size_bytes = banner_object_key_for(event, TEST_EVENT_PICTURE)
    EventOperatorConfig.objects.create(
        event=event,
        banner_object_key=object_key,
        banner_sha256=sha256_hex,
        banner_size_bytes=size_bytes,
        banner_content_type=TEST_EVENT_PICTURE.content_type,
    )
    return event


def _provider(event: Event, email: str, *, provider: str = "luma", status: str = "approved"):
    identity, _ = EventRegistrantIdentity.objects.get_or_create(normalized_email=email)
    return ProviderRegistration.objects.create(
        event=event, identity=identity, provider=provider, status=status
    )


def _native(event: Event, email: str, *, status: str = "confirmed", user=None):
    return NativeRegistration.objects.create(
        event=event,
        original_email=email,
        normalized_email=email.lower(),
        status=status,
        user=user,
    )


def _count(event: Event) -> int:
    record = published_event_record(event.content_id)
    assert record is not None
    return record["registration_count"]


class RegistrationCountTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)
        self.event = _event(0)

    def test_one_native_confirmed_registration_raises_the_count_by_one(self) -> None:
        _provider(self.event, "luma-person@example.test")
        self.assertEqual(_count(self.event), 1)

        _native(self.event, "site-person@example.test")

        self.assertEqual(_count(self.event), 2)

    def test_an_attended_native_registration_counts(self) -> None:
        _native(self.event, "attended@example.test", status="attended")

        self.assertEqual(_count(self.event), 1)

    def test_a_no_show_native_registration_still_counts(self) -> None:
        # Marking no-shows after the event must not lower "N registered".
        _native(self.event, "no-show@example.test", status="no_show")

        self.assertEqual(_count(self.event), 1)

    def test_unconfirmed_and_withdrawn_native_registrations_do_not_count(self) -> None:
        for status in ("pending_verification", "cancelled", "expired"):
            _native(self.event, f"{status}@example.test", status=status)

        self.assertEqual(_count(self.event), 0)

    def test_the_same_email_on_luma_and_on_the_site_counts_once(self) -> None:
        _provider(self.event, "both@example.test")
        _native(self.event, "both@example.test")

        self.assertEqual(_count(self.event), 1)

    def test_a_declined_luma_row_does_not_hide_the_native_registration(self) -> None:
        _provider(self.event, "declined@example.test", status="declined")
        _native(self.event, "declined@example.test")

        self.assertEqual(_count(self.event), 1)

    def test_a_provider_row_for_another_event_does_not_hide_the_native_one(self) -> None:
        other = _event(1)
        _provider(other, "elsewhere@example.test")
        _native(self.event, "elsewhere@example.test")

        self.assertEqual(_count(self.event), 1)
        self.assertEqual(_count(other), 1)

    def test_an_account_anchored_identity_matches_by_account_email(self) -> None:
        user = get_user_model().objects.create_user(
            username="count-account", email="Account@Example.test", password="unused-password"
        )
        identity = EventRegistrantIdentity.objects.create(account=user)
        ProviderRegistration.objects.create(
            event=self.event, identity=identity, provider="luma", status="approved"
        )
        # Matched through the account's identity email, with no user link.
        _native(self.event, "account@example.test")

        self.assertEqual(_count(self.event), 1)

    def test_eventbrite_attending_and_a_different_native_email_count_two(self) -> None:
        _provider(self.event, "eventbrite@example.test", provider="eventbrite", status="attending")
        _native(self.event, "someone-else@example.test")

        self.assertEqual(_count(self.event), 2)

    def test_the_cache_stamp_moves_when_a_native_registration_is_added(self) -> None:
        before = _published_records_stamp()
        self.assertEqual(_count(self.event), 0)

        _native(self.event, "new@example.test")

        self.assertNotEqual(_published_records_stamp(), before)
        # The warmed record list is keyed on the stamp, so it rebuilds.
        self.assertEqual(_count(self.event), 1)
        record = next(
            item
            for item in published_event_records()
            if item["identity_id"] == str(self.event.content_id)
        )
        self.assertEqual(record["registration_count"], 1)

    def test_the_six_table_stamps_are_read_in_one_statement(self) -> None:
        from community_base.events.models import EventHost, Host
        from django.core.cache import caches
        from django.db.models import Count, Max

        from content.models import EventSource
        from core.request_cache import bind_request_memo, reset_request_memo
        from core.ttl_cache import clear_all_ttl_caches

        _native(self.event, "one-trip@example.test")
        caches["default"].clear()
        clear_all_ttl_caches()
        token = bind_request_memo()
        try:
            with CaptureQueriesContext(connection) as captured:
                stamp = _published_records_stamp()
        finally:
            reset_request_memo(token)
        stamp_sql = [q["sql"] for q in captured.captured_queries if "CROSS JOIN" in q["sql"]]
        self.assertEqual(len(stamp_sql), 1, captured.captured_queries)
        for table in (
            "events_event",
            "events_host",
            "events_eventhost",
            "event_registrants_eventregistration",
            "events_eventregistration",
            "content_eventsource",
        ):
            self.assertIn(f'"{table}"', stamp_sql[0])

        # Each part is the aggregate the stamp stood for when read on its own.
        def alone(model: object, field: str) -> tuple[int, str]:
            agg = model.objects.aggregate(total=Count("id"), latest=Max(field))  # type: ignore[attr-defined]
            return (int(agg["total"] or 0), "" if agg["latest"] is None else str(agg["latest"]))

        expected = [
            alone(Host, "updated_at"),
            alone(EventHost, "id"),
            alone(ProviderRegistration, "updated_at"),
            alone(NativeRegistration, "updated_at"),
            alone(EventSource, "updated_at"),
        ]
        self.assertEqual([part[0] for part in stamp[1:6]], [part[0] for part in expected])
        self.assertEqual(stamp[0][0], Event.objects.count())
        self.assertEqual(stamp[4][0], NativeRegistration.objects.count())
        self.assertNotEqual(stamp[4][1], "")

    def test_one_worker_counts_for_every_worker_until_the_stamp_moves(self) -> None:
        from django.core.cache import caches

        from events import queries

        def listed_count() -> int:
            wanted = str(self.event.content_id)
            record = next(r for r in published_event_records() if r["identity_id"] == wanted)
            return int(record["registration_count"])

        caches["default"].clear()
        _native(self.event, "shared@example.test")
        with patch.object(
            queries,
            "_registration_counts_by_event_id",
            wraps=queries._registration_counts_by_event_id,
        ) as counted:
            self.assertEqual(listed_count(), 1)
            # Another worker: no process-local caches, same stamps.
            _cached_published_records.cache_clear()
            self.assertEqual(listed_count(), 1)
            self.assertEqual(counted.call_count, 1)
            # A new registration moves the stamp, so the pair is counted afresh.
            _native(self.event, "second@example.test")
            _cached_published_records.cache_clear()
            self.assertEqual(listed_count(), 2)
            self.assertEqual(counted.call_count, 2)


class RegistrationCountPageTests(TestCase):
    """The detail page and the hub row print the count, and it is never edge-cached."""

    def setUp(self) -> None:
        super().setUp()
        clock = patch("content.event_content.timezone.now", return_value=STABLE_EVENT_NOW)
        clock.start()
        self.addCleanup(clock.stop)
        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)
        self.event = _event(0)
        self.path = f"/events/{self.event.public_id}/{self.event.slug}"

    def _hub_count(self) -> str | None:
        body = self.client.get("/events").content.decode()
        start = body.index(f'href="{self.path}"')
        end = body.find("</article>", start)
        match = re.search(r"(\d+) registered", body[start:end])
        return match.group(1) if match else None

    def _detail_count(self) -> str | None:
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200)
        match = re.search(r"(\d+)\s+registered", response.content.decode())
        return match.group(1) if match else None

    def test_only_the_detail_page_prints_the_count(self) -> None:
        _provider(self.event, "both@example.test")
        _native(self.event, "both@example.test")
        _native(self.event, "site-only@example.test")
        _native(self.event, "pending@example.test", status="pending_verification")

        # The listing row and the event's own page print the same count.
        self.assertEqual(self._hub_count(), "2")
        self.assertEqual(self._detail_count(), "2")

    def test_upcoming_detail_page_is_shareable_and_count_endpoint_tracks_registrations(
        self,
    ) -> None:
        response = self.client.get(self.path)

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(self._detail_count())
        self.assertNotIn("no-store", response.headers.get("Cache-Control", ""))

        count_path = f"/events/{self.event.public_id}/registration-count"
        before = self.client.get(count_path)
        self.assertEqual(before.status_code, 200)
        self.assertEqual(before.json(), {"registration_count": 0})
        self.assertIn("s-maxage=30", before.headers["Cache-Control"])

        _native(self.event, "first@example.test")

        after = self.client.get(count_path)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.json(), {"registration_count": 1})
        self.assertEqual(self._detail_count(), "1")

    def test_listing_query_count_does_not_grow_with_registrations(self) -> None:
        events = [self.event, *(_event(index) for index in range(1, 6))]
        # Seed one native + provider pair so baseline exercises the full count path.
        _provider(self.event, "seed@example.test")
        _native(self.event, "seed@example.test")

        def measure() -> int:
            # Cold: the records are rebuilt, so the row fetch is measured too.
            from core.runtime_config import reset_runtime_settings_cache
            from core.ttl_cache import clear_all_ttl_caches

            _cached_published_records.cache_clear()
            clear_all_ttl_caches()
            # The settings stamp is re-read once its 5 s TTL lapses; under a
            # loaded parallel run the inserts below can take longer than that,
            # which added that one read to the second measure only.  Both
            # measures start from a cold settings cache instead.
            reset_runtime_settings_cache()
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get("/events")
            self.assertEqual(response.status_code, 200)
            return len(captured.captured_queries)

        # Warm one-time process caches (e.g. runtime_config, base records) before baseline.
        self.client.get("/events")
        baseline = measure()
        for index, event in enumerate(events):
            for person in range(4):
                email = f"p{index}-{person}@example.test"
                _provider(event, email)
                _native(event, email)
                _native(event, f"site-{index}-{person}@example.test")
        loaded = measure()

        self.assertEqual(loaded, baseline)
        self.assertLessEqual(loaded, 20)


class EventQueryOptimizationTests(TestCase):
    """Bound the queries that assemble public event records and counts."""

    def setUp(self) -> None:
        super().setUp()
        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)
        self.event_with_banner = _event(10)
        self.event_without_banner = Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=PUBLIC_ID_BASE + 11,
            title="Event without banner",
            slug="event-without-banner",
            status="upcoming",
            start_datetime=STARTS_AT + timedelta(hours=11),
            kind="standard",
            tags=["dtc-type:webinar"],
        )

    def _assert_narrow_event_row(self, queries: list[dict[str, str]]) -> None:
        event_selects = [
            q["sql"]
            for q in queries
            if "FROM" in q["sql"] and '"event_registrants_eventoperatorconfig"' in q["sql"]
        ]
        self.assertTrue(event_selects, "expected at least one EventOperatorConfig join query")
        for sql in event_selects:
            select_clause = sql.split("FROM", 1)[0]
            self.assertIn('"banner_object_key"', select_clause)
            self.assertNotIn('"transcript_text"', select_clause)
            self.assertNotIn('"hero_summary"', select_clause)

    def test_published_upcoming_and_by_path_read_banner_from_narrow_event_row(self) -> None:
        with CaptureQueriesContext(connection) as captured:
            all_records = published_event_records()
        self._assert_narrow_event_row(captured.captured_queries)
        by_id = {r["identity_id"]: r for r in all_records}
        self.assertTrue(by_id[str(self.event_with_banner.content_id)]["has_uploaded_banner"])
        self.assertFalse(by_id[str(self.event_without_banner.content_id)]["has_uploaded_banner"])

        with CaptureQueriesContext(connection) as upcoming_captured:
            upcoming = upcoming_event_records(STABLE_EVENT_NOW)
        self._assert_narrow_event_row(upcoming_captured.captured_queries)
        upcoming_ids = {r["identity_id"] for r in upcoming}
        self.assertIn(str(self.event_with_banner.content_id), upcoming_ids)
        self.assertIn(str(self.event_without_banner.content_id), upcoming_ids)

        path = f"/events/{self.event_with_banner.public_id}/{self.event_with_banner.slug}"
        with CaptureQueriesContext(connection) as by_path_captured:
            by_path = published_event_records_by_path([path])
        self._assert_narrow_event_row(by_path_captured.captured_queries)
        self.assertTrue(by_path[path]["has_uploaded_banner"])

    def test_registration_counts_use_no_correlated_exists_subqueries(self) -> None:
        _provider(self.event_with_banner, "both@example.test")
        _native(self.event_with_banner, "both@example.test")
        _native(self.event_with_banner, "site-only@example.test")

        with CaptureQueriesContext(connection) as captured:
            counts = _registration_counts_by_event_id(
                [self.event_with_banner.pk, self.event_without_banner.pk]
            )

        self.assertEqual(counts[self.event_with_banner.pk], 2)
        self.assertEqual(counts.get(self.event_without_banner.pk, 0), 0)
        for query in captured.captured_queries:
            self.assertNotIn("EXISTS", query["sql"].upper())

    def test_native_only_events_skip_the_provider_overlap_query(self) -> None:
        _native(self.event_with_banner, "native@example.test")
        _provider(self.event_without_banner, "native@example.test")

        with self.assertNumQueries(2):
            counts = _registration_counts_by_event_id(
                [self.event_with_banner.pk, self.event_without_banner.pk]
            )

        self.assertEqual(counts, {self.event_with_banner.pk: 1, self.event_without_banner.pk: 1})

    def test_upcoming_and_by_path_caches_hit_within_ttl_and_invalidate_on_writes(self) -> None:
        # Warm upcoming_event_records
        first = upcoming_event_records(STABLE_EVENT_NOW)
        first_ids = {r["identity_id"] for r in first}
        self.assertIn(str(self.event_with_banner.content_id), first_ids)
        self.assertIn(str(self.event_without_banner.content_id), first_ids)

        # Second call within TTL hits the cache with 0 SQL queries
        with CaptureQueriesContext(connection) as warm_captured:
            second = upcoming_event_records(STABLE_EVENT_NOW)
        self.assertEqual(len(warm_captured.captured_queries), 0)
        self.assertEqual(second, first)

        # Writing a native registration invalidates immediately
        _native(self.event_with_banner, "fresh@example.test")
        after_reg = upcoming_event_records(STABLE_EVENT_NOW)
        by_id = {r["identity_id"]: r for r in after_reg}
        self.assertEqual(by_id[str(self.event_with_banner.content_id)]["registration_count"], 1)

        # Warm published_event_records_by_path
        path = f"/events/{self.event_with_banner.public_id}/{self.event_with_banner.slug}"
        first_by_path = published_event_records_by_path([path])
        with CaptureQueriesContext(connection) as warm_path_captured:
            second_by_path = published_event_records_by_path([path])
        self.assertEqual(len(warm_path_captured.captured_queries), 0)
        self.assertEqual(second_by_path, first_by_path)
        self.assertEqual(second_by_path[path]["registration_count"], 1)

        # Writing a new event registration invalidates by_path cache immediately
        _native(self.event_with_banner, "another@example.test")
        after_second_reg = published_event_records_by_path([path])
        self.assertEqual(after_second_reg[path]["registration_count"], 2)

    def test_by_path_cache_does_not_collide_on_generator_inputs(self) -> None:
        path_a = f"/events/{self.event_with_banner.public_id}/{self.event_with_banner.slug}"
        path_b = f"/events/{self.event_without_banner.public_id}/{self.event_without_banner.slug}"

        first = published_event_records_by_path(p for p in (path_a,))
        self.assertIn(path_a, first)
        self.assertNotIn(path_b, first)

        second = published_event_records_by_path(p for p in (path_b,))
        self.assertIn(path_b, second)
        self.assertNotIn(path_a, second)

        with CaptureQueriesContext(connection) as warm_captured:
            cached_a = published_event_records_by_path(p for p in (path_a,))
        self.assertEqual(len(warm_captured.captured_queries), 0)
        self.assertEqual(cached_a, first)
