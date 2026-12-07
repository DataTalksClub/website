"""A past podcast event links the published episode it recorded."""

from __future__ import annotations

import re
from unittest.mock import patch

from django.test import TestCase

from content import podcast_hub
from content.event_content import event_groups
from content.podcast_hub import EventEpisode, event_episodes

from .test_events_timeline import StableEventClockTestCase


def _episode(season: int, number: int, title: str, slug: str) -> dict:
    return {
        "season": season,
        "episode": number,
        "title": title,
        "slug": slug,
        "public_path": f"/podcast/s{season:02d}/e{number:02d}-{slug}",
    }


def _event(identity: str, title: str, season: int | None = None, number: int | None = None) -> dict:
    return {
        "identity_id": identity,
        "type": "podcast",
        "title": title,
        "season": season,
        "episode": number,
    }


class EventEpisodesIndexTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)

    def _index(self, events: list[dict], episodes: list[dict]) -> dict[str, EventEpisode]:
        podcast_hub._cached_event_index.cache_clear()
        with (
            patch("content.podcast_hub._podcast_event_records", return_value=tuple(events)),
            patch("content.podcast_hub.ordered_podcasts", return_value=tuple(episodes)),
        ):
            return event_episodes()

    def test_an_event_finds_its_episode_by_season_and_episode(self) -> None:
        found = self._index(
            [_event("e1", "Live title", 1, 2)],
            [_episode(1, 2, "A retitled episode", "crisp-dm")],
        )
        self.assertEqual(
            found["e1"],
            EventEpisode(
                title="A retitled episode",
                public_path="/podcast/s01/e02-crisp-dm",
                season=1,
                episode=2,
            ),
        )

    def test_an_untagged_event_finds_its_episode_by_exact_title(self) -> None:
        found = self._index(
            [_event("e1", "Building a Team")],
            [_episode(1, 3, " building a team ", "team")],
        )
        self.assertEqual(found["e1"].public_path, "/podcast/s01/e03-team")

    def test_the_tagged_episode_wins_over_a_title_match(self) -> None:
        found = self._index(
            [_event("e1", "Same title", 2, 5)],
            # The title match comes first in the catalogue's order.
            [_episode(9, 1, "Same title", "by-title"), _episode(2, 5, "Other", "by-number")],
        )
        self.assertEqual(found["e1"].public_path, "/podcast/s02/e05-by-number")

    def test_unmatched_and_ambiguous_events_link_nothing(self) -> None:
        found = self._index(
            [
                _event("e1", "Nobody recorded this"),
                _event("e2", "Twice"),
                _event("e3", "Twice"),
                {**_event("e4", "A webinar"), "type": "webinar"},
            ],
            [_episode(1, 1, "Twice", "twice"), _episode(1, 2, "A webinar", "webinar")],
        )
        self.assertEqual(found, {})

    def test_the_reverse_index_agrees_with_the_episode_side_match(self) -> None:
        events = [_event("e1", "Live title", 1, 2), _event("e2", "Exact")]
        episodes = [_episode(1, 2, "Retitled", "a"), _episode(3, 3, "Exact", "b")]
        found = self._index(events, episodes)
        podcast_hub._cached_event_index.cache_clear()
        with patch("content.podcast_hub._podcast_event_records", return_value=tuple(events)):
            index = podcast_hub.event_index()
        for record in episodes:
            event = index.match(record)
            assert event is not None
            self.assertEqual(found[event["identity_id"]].public_path, record["public_path"])


class PastPodcastEventLinkTests(StableEventClockTestCase):
    def setUp(self) -> None:
        super().setUp()
        grouped = event_groups()
        if not grouped.recent or not grouped.upcoming:
            self.skipTest("the dataset needs both an upcoming and a past event")
        self.past = grouped.recent[0]
        self.upcoming = grouped.upcoming[0]
        self.link = EventEpisode(
            title="A published episode title",
            public_path="/podcast/s01/e02-published",
            season=1,
            episode=2,
        )
        episodes = {
            self.past["identity_id"]: self.link,
            self.upcoming["identity_id"]: self.link,
        }
        patcher = patch("content.public_views.event_episodes", return_value=episodes)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_past_list_card_links_the_episode(self) -> None:
        body = self.client.get("/events/past").content.decode()
        self.assertIn('<li class="event-item-episode">', body)
        self.assertRegex(
            body,
            rf'<a href="{re.escape(self.link.public_path)}">\s*Listen to the episode'
            rf'<span class="sr-only">: {re.escape(self.link.title)}</span>\s*</a>',
        )
        self.assertEqual(body.count('class="event-item-episode"'), 1)

    def test_an_upcoming_card_never_links_an_episode(self) -> None:
        body = self.client.get("/events").content.decode()
        self.assertNotIn("event-item-episode", body)
        self.assertNotIn(self.link.public_path, body)

    def test_the_past_detail_page_makes_the_episode_its_next_step(self) -> None:
        body = self.client.get(self.past["public_path"]).content.decode()
        self.assertIn('<section class="event-episode"', body)
        self.assertIn("Season 1 · Episode 2", body)
        self.assertIn(self.link.title, body)
        self.assertIn(
            f'<a class="cta cta-primary cta-compact interactive-lift" '
            f'href="{self.link.public_path}">Listen to the episode</a>',
            body,
        )
        # The episode card stands where registration stands before the event.
        self.assertNotIn('id="event-register-heading"', body)

    def test_an_upcoming_detail_page_keeps_registration(self) -> None:
        body = self.client.get(self.upcoming["public_path"]).content.decode()
        self.assertNotIn('class="event-episode"', body)
        self.assertNotIn(self.link.public_path, body)


class PastPodcastEventQueryTests(StableEventClockTestCase):
    def test_a_page_of_cards_resolves_its_episodes_from_one_index(self) -> None:
        with patch(
            "content.podcast_hub.ordered_podcasts", wraps=podcast_hub.ordered_podcasts
        ) as catalogue_reads:
            response = self.client.get("/events/past")
        self.assertEqual(response.status_code, 200)
        # One catalogue pass for the whole page, never one per card.
        self.assertEqual(catalogue_reads.call_count, 1)


class EventIndexQueryIsolationTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)

    def test_event_index_reads_only_event_columns_and_ignores_registrations(self) -> None:
        from datetime import UTC, datetime

        from community_base.events.models import Event, EventRegistration
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        podcast_event = create_event_identity(
            title="Decoupled Podcast Recording",
            event_type="podcast",
            season=27,
            episode=4,
            starts_at=datetime(2026, 6, 1, 16, 0, tzinfo=UTC),
            description=TEST_EVENT_DESCRIPTION,
            picture=TEST_EVENT_PICTURE,
            speakers=[("test-speaker", "Test Speaker")],
        )
        create_event_identity(
            title="Non-Podcast Webinar",
            event_type="webinar",
            starts_at=datetime(2026, 6, 2, 16, 0, tzinfo=UTC),
            description=TEST_EVENT_DESCRIPTION,
            picture=TEST_EVENT_PICTURE,
            speakers=[("test-speaker", "Test Speaker")],
        )
        draft_podcast = create_event_identity(
            title="Draft Podcast Recording",
            event_type="podcast",
            season=27,
            episode=5,
            starts_at=datetime(2026, 6, 3, 16, 0, tzinfo=UTC),
            description=TEST_EVENT_DESCRIPTION,
            picture=TEST_EVENT_PICTURE,
            speakers=[("test-speaker", "Test Speaker")],
        )
        Event.objects.filter(pk=draft_podcast.pk).update(status="draft")

        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()

        with CaptureQueriesContext(connection) as queries:
            index = podcast_hub.event_index()

        # Exactly 2 queries on cold load: stamp aggregate + lightweight Event values_list.
        self.assertEqual(len(queries), 2)
        for q in queries:
            sql = q["sql"].lower()
            self.assertIn("events_event", sql)
            self.assertNotIn("eventoperatorconfig", sql)
            self.assertNotIn("eventregistration", sql)
            self.assertNotIn("eventhost", sql)
            self.assertNotIn("eventsponsor", sql)

        matched = index.match({"season": 27, "episode": 4, "title": "Different"})
        assert matched is not None
        self.assertEqual(matched["identity_id"], str(podcast_event.content_id))
        self.assertEqual(matched["public_id"], podcast_event.public_id)
        self.assertIsNone(
            index.match({"season": 27, "episode": 5, "title": "Draft Podcast Recording"})
        )
        self.assertIsNone(
            index.match({"season": 99, "episode": 99, "title": "Non-Podcast Webinar"})
        )

        # A registration write must not invalidate the podcast event index.
        EventRegistration.objects.create(
            event=podcast_event,
            original_email="listener@example.com",
            normalized_email="listener@example.com",
            status=EventRegistration.Status.CONFIRMED,
        )
        with CaptureQueriesContext(connection) as warm_queries:
            index_after_reg = podcast_hub.event_index()
        self.assertEqual(len(warm_queries), 0)
        self.assertIs(index_after_reg, index)

        # Creating a new published podcast event invalidates the stamp cache and rebuilds.
        newer = create_event_identity(
            title="Brand New Podcast Episode",
            event_type="podcast",
            season=27,
            episode=6,
            starts_at=datetime(2026, 6, 4, 16, 0, tzinfo=UTC),
            description=TEST_EVENT_DESCRIPTION,
            picture=TEST_EVENT_PICTURE,
            speakers=[("test-speaker", "Test Speaker")],
        )
        index_after_event = podcast_hub.event_index()
        matched_new = index_after_event.match({"season": 27, "episode": 6, "title": ""})
        assert matched_new is not None
        self.assertEqual(matched_new["identity_id"], str(newer.content_id))
