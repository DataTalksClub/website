"""Tests for EventSeries public pages, badges, sitemap, social cards, and admin APIs."""

from __future__ import annotations

import io
import json
import uuid
from datetime import timedelta

from community_base.events.models import (
    VISIBILITY_HIDDEN,
    VISIBILITY_PUBLIC,
    Event,
    EventHost,
    EventSeries,
    Host,
)
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from PIL import Image

from core.page_cache import lookup_key, reset_page_cache_state
from events.queries import _cached_published_records
from events.series_admin_services import (
    attach_event_to_series_admin,
    create_event_series,
    detach_event_from_series_admin,
    get_event_series_detail,
    list_event_series,
    update_event_series,
)


def _create_event(
    *,
    public_id: int,
    slug: str,
    title: str,
    delta_days: int,
    status: str = "upcoming",
    series: EventSeries | None = None,
    series_position: int | None = None,
) -> Event:
    now = timezone.now()
    start = now + timedelta(days=delta_days)
    return Event.objects.create(
        content_id=uuid.uuid4(),
        public_id=public_id,
        slug=slug,
        title=title,
        description=f"Description for {title}",
        start_datetime=start,
        end_datetime=start + timedelta(hours=1),
        status=status,
        tags=["dtc_type:webinar"],
        event_series=series,
        series_position=series_position,
    )


class EventSeriesPublicAndAdminTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        _cached_published_records.cache_clear()
        self.series = EventSeries.objects.create(
            name="Modern Data Engineering: Free Live Sessions",
            slug="modern-data-engineering",
            description="Six free live sessions on modern data engineering.",
            cadence="none",
            is_active=True,
            visibility=VISIBILITY_PUBLIC,
        )
        self.host = Host.objects.create(
            name="Alexey Grigorev",
            slug="alexey-grigorev-test",
            external_ref="alexey-grigorev",
        )
        self.upcoming_event = _create_event(
            public_id=9101,
            slug="forward-deployed-engineering-in-data",
            title="Forward Deployed Engineering in Data",
            delta_days=10,
            status="upcoming",
            series=self.series,
            series_position=1,
        )
        self.past_event = _create_event(
            public_id=9102,
            slug="what-does-a-data-engineer-do",
            title="What Does a Data Engineer Do?",
            delta_days=-5,
            status="completed",
            series=self.series,
            series_position=2,
        )
        self.standalone_event = _create_event(
            public_id=9103,
            slug="standalone-event",
            title="Standalone Event Without Series",
            delta_days=12,
            status="upcoming",
        )
        EventHost.objects.create(
            event=self.upcoming_event, host=self.host, position=0, role="speaker"
        )
        EventHost.objects.create(event=self.past_event, host=self.host, position=0, role="speaker")
        _cached_published_records.cache_clear()

    def test_django_admin_registers_event_series(self) -> None:
        self.assertIn(EventSeries, admin.site._registry)

    def test_series_admin_services_crud_and_attach_detach(self) -> None:
        created = create_event_series(
            {
                "name": "AI Engineering Live",
                "slug": "ai-engineering-live",
                "description": "Hands-on sessions.",
                "visibility": "public",
                "cadence": "none",
            }
        )
        self.assertEqual(created["series"]["slug"], "ai-engineering-live")

        listed = list_event_series()
        slugs = {item["slug"] for item in listed["items"]}
        self.assertIn("ai-engineering-live", slugs)
        self.assertIn("modern-data-engineering", slugs)

        updated = update_event_series(
            {"name": "AI Engineering Live 2027", "visibility": "hidden"},
            series_ref="ai-engineering-live",
        )
        self.assertEqual(updated["series"]["name"], "AI Engineering Live 2027")
        self.assertEqual(updated["series"]["visibility"], "hidden")

        attached = attach_event_to_series_admin(
            {"event_id": self.standalone_event.public_id, "position": 1},
            series_ref="ai-engineering-live",
        )
        self.assertEqual(attached["attached_public_id"], self.standalone_event.public_id)
        detail = get_event_series_detail(series_ref="ai-engineering-live")
        self.assertEqual(len(detail["series"]["events"]), 1)

        detached = detach_event_from_series_admin(
            {"event_id": str(self.standalone_event.content_id)},
            series_ref="ai-engineering-live",
        )
        self.assertEqual(detached["detached_public_id"], self.standalone_event.public_id)
        self.standalone_event.refresh_from_db()
        self.assertIsNone(self.standalone_event.event_series_id)

    def test_public_series_page_renders_upcoming_past_meta_jsonld_and_social_card(self) -> None:
        response = self.client.get("/events/series/modern-data-engineering")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("private", response["Cache-Control"])
        self.assertNotIn("no-store", response["Cache-Control"])
        html = response.content.decode("utf-8")
        self.assertNotIn('<meta name="robots" content="noindex, nofollow">', html)
        self.assertIn("Modern Data Engineering: Free Live Sessions", html)
        self.assertIn("Forward Deployed Engineering in Data", html)
        self.assertIn("What Does a Data Engineer Do?", html)
        self.assertIn("Registration open", html)
        self.assertIn("/events/9101/forward-deployed-engineering-in-data", html)
        self.assertIn("/events/9102/what-does-a-data-engineer-do", html)
        self.assertIn('"@type": "EventSeries"', html)
        self.assertIn('property="og:image"', html)
        self.assertIn("/series/modern-data-engineering/social/", html)
        self.assertNotIn('data-testid="event-series-chip"', html)

        # Trailing slash redirects permanently to canonical URL
        slash_response = self.client.get("/events/series/modern-data-engineering/")
        self.assertEqual(slash_response.status_code, 301)
        self.assertEqual(slash_response["Location"], "/events/series/modern-data-engineering")

        # Social card image renders a valid 1200x630 PNG
        social_redirect = self.client.get("/series/modern-data-engineering/social")
        self.assertEqual(social_redirect.status_code, 302)
        social_png = self.client.get(social_redirect["Location"])
        self.assertEqual(social_png.status_code, 200)
        with Image.open(io.BytesIO(social_png.content)) as img:
            self.assertEqual(img.size, (1200, 630))

    def test_empty_hidden_and_inactive_series_return_404_and_hidden_returns_noindex(self) -> None:
        EventSeries.objects.create(
            name="Empty Hidden Series",
            slug="empty-hidden-series",
            cadence="none",
            is_active=True,
            visibility=VISIBILITY_HIDDEN,
        )
        self.assertEqual(self.client.get("/events/series/empty-hidden-series").status_code, 404)

        inactive = EventSeries.objects.create(
            name="Inactive Series", slug="inactive-series", cadence="none", is_active=False
        )
        _create_event(
            public_id=9110,
            slug="inactive-session",
            title="Inactive Session",
            delta_days=5,
            series=inactive,
        )
        _cached_published_records.cache_clear()
        self.assertEqual(self.client.get("/events/series/inactive-series").status_code, 404)

        hidden = EventSeries.objects.create(
            name="Hidden Series",
            slug="hidden-series",
            cadence="none",
            is_active=True,
            visibility=VISIBILITY_HIDDEN,
        )
        _create_event(
            public_id=9111,
            slug="hidden-session",
            title="Hidden Session",
            delta_days=6,
            series=hidden,
        )
        _cached_published_records.cache_clear()
        hidden_resp = self.client.get("/events/series/hidden-series")
        self.assertEqual(hidden_resp.status_code, 200)
        self.assertEqual(hidden_resp["X-Robots-Tag"], "noindex, nofollow")
        self.assertContains(hidden_resp, '<meta name="robots" content="noindex, nofollow">')
        self.assertContains(hidden_resp, "Hidden Session")

        # Hidden series events stay off /events discovery, but stay reachable by direct URL
        events_list_resp = self.client.get("/events")
        self.assertNotContains(events_list_resp, "Hidden Session")
        direct_resp = self.client.get("/events/9111/hidden-session")
        self.assertEqual(direct_resp.status_code, 200)
        self.assertContains(direct_resp, "Hidden Session")

    def test_event_badge_on_detail_and_list_and_unchanged_without_series(self) -> None:
        # Event detail with series shows chip and link
        detail_resp = self.client.get("/events/9101/forward-deployed-engineering-in-data")
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, 'data-testid="event-series-chip"')
        self.assertContains(detail_resp, 'href="/events/series/modern-data-engineering"')

        # Event detail without series has no series chip
        standalone_resp = self.client.get("/events/9103/standalone-event")
        self.assertEqual(standalone_resp.status_code, 200)
        self.assertNotContains(standalone_resp, 'data-testid="event-series-chip"')

        # /events list shows chip for series event
        list_resp = self.client.get("/events")
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, 'href="/events/series/modern-data-engineering"')

    def test_sitemap_includes_public_series_and_excludes_hidden_and_empty(self) -> None:
        EventSeries.objects.create(
            name="Empty Sitemap Series", slug="empty-sitemap-series", cadence="none", is_active=True
        )
        hidden = EventSeries.objects.create(
            name="Hidden Sitemap Series",
            slug="hidden-sitemap-series",
            cadence="none",
            is_active=True,
            visibility=VISIBILITY_HIDDEN,
        )
        _create_event(
            public_id=9112,
            slug="hidden-sitemap-event",
            title="Hidden Sitemap Event",
            delta_days=8,
            series=hidden,
        )
        _cached_published_records.cache_clear()

        sitemap_resp = self.client.get("/sitemaps/events.xml")
        self.assertEqual(sitemap_resp.status_code, 200)
        xml = sitemap_resp.content.decode("utf-8")
        self.assertIn("/events/series/modern-data-engineering</loc>", xml)
        self.assertNotIn("/events/series/empty-sitemap-series", xml)
        self.assertNotIn("/events/series/hidden-sitemap-series", xml)
        self.assertNotIn("/events/9112/hidden-sitemap-event", xml)

    def test_sync_modern_data_engineering_series_command_is_idempotent(self) -> None:
        self.series.events.update(event_series=None, series_position=None)
        # Create the 6 expected events with matching public_ids
        for pid, slug, title in (
            (481, "what-does-a-data-engineer-do", "What Does a Data Engineer Do?"),
            (
                483,
                "data-engineering-job-market-and-skills-in-2027",
                "Data Engineering Job Market and Skills in 2027",
            ),
            (
                482,
                "sql-and-system-design-for-data-engineering-interviews",
                "SQL and System Design for Data Engineering Interviews",
            ),
            (
                479,
                "a-data-engineering-take-home-assignment-worked-through",
                "A Data Engineering Take-Home Assignment, Worked Through",
            ),
            (477, "forward-deployed-engineering-in-data", "Forward Deployed Engineering in Data"),
            (
                480,
                "build-a-data-engineering-portfolio-project",
                "Build a Data Engineering Portfolio Project",
            ),
        ):
            _create_event(public_id=pid, slug=slug, title=title, delta_days=14)

        out1 = io.StringIO()
        call_command("sync_modern_data_engineering_series", stdout=out1)
        payload1 = json.loads(out1.getvalue())
        self.assertEqual(payload1["attached_count"], 6)
        self.assertEqual(payload1["missing"], [])

        out2 = io.StringIO()
        call_command("sync_modern_data_engineering_series", stdout=out2)
        payload2 = json.loads(out2.getvalue())
        self.assertEqual(payload2["attached_count"], 6)
        self.assertFalse(payload2["created"])

    def test_series_detail_scoped_to_its_series_without_full_catalogue(self) -> None:
        """Cold series detail never scans the whole published catalogue.

        Prod 14 Dec 2026: ``GET /events/series/<slug>`` p95 2.4 s on misses
        because ``event_series_public_detail`` rebuilt every published event
        to keep a few. The detail reads only its series' rows now.
        """

        from unittest import mock

        from events import queries as event_queries

        for idx in range(30):
            _create_event(
                public_id=9200 + idx,
                slug=f"unrelated-{idx}",
                title=f"Unrelated {idx}",
                delta_days=20 + idx,
            )
        _cached_published_records.cache_clear()

        with mock.patch.object(
            event_queries,
            "published_event_records",
            side_effect=AssertionError("series detail must not scan the full catalogue"),
        ):
            resolved = event_queries.event_series_public_detail("modern-data-engineering")
            self.assertIsNotNone(resolved)
            assert resolved is not None
            series, records = resolved
            self.assertEqual(series.slug, "modern-data-engineering")
            self.assertEqual({record["public_id"] for record in records}, {9101, 9102})
            response = self.client.get("/events/series/modern-data-engineering")
        self.assertEqual(response.status_code, 200)
        html = response.content.decode("utf-8")
        self.assertIn("Forward Deployed Engineering in Data", html)
        self.assertIn("What Does a Data Engineer Do?", html)
        self.assertNotIn("Unrelated 0", html)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_series_page_anonymous_page_cache_miss_then_hit_and_invalidation(self) -> None:
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)

        path = "/events/series/modern-data-engineering"
        self.assertIsNotNone(lookup_key(RequestFactory().get(path)))

        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertNotIn("X-Page-Cache", first.headers)

        with CaptureQueriesContext(connection) as captured:
            second = self.client.get(path)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.headers.get("X-Page-Cache"), "HIT")
        self.assertEqual(second.content, first.content)
        self.assertLessEqual(len(captured), 2)

        # Authenticated requests bypass the shared anonymous page cache.
        user = get_user_model().objects.create_user(username="series-cache-reader", password=None)
        self.client.force_login(user)
        authed = self.client.get(path)
        self.assertEqual(authed.status_code, 200)
        self.assertNotIn("X-Page-Cache", authed.headers)
        self.client.logout()

        # Editing the series invalidates the cached anonymous page on commit.
        with self.captureOnCommitCallbacks(execute=True):
            self.series.name = "Modern Data Engineering: Updated Title"
            self.series.save(update_fields=["name"])

        refreshed = self.client.get(path)
        self.assertEqual(refreshed.status_code, 200)
        self.assertNotIn("X-Page-Cache", refreshed.headers)
        self.assertContains(refreshed, "Modern Data Engineering: Updated Title")
