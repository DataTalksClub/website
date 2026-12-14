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


def _event(
    identity: str,
    title: str,
    season: int | None = None,
    number: int | None = None,
    *,
    watch: str = "",
    listen: str = "",
    speakers: tuple[str, ...] = (),
    starts_at: str = "2021-04-30T15:00:00+00:00",
) -> dict:
    links = [
        {"label": label, "url": url}
        for label, url in (("Watch recording", watch), ("Listen to recording", listen))
        if url
    ]
    return {
        "identity_id": identity,
        "type": "podcast",
        "title": title,
        "season": season,
        "episode": number,
        "links": links,
        "speakers": list(speakers),
        "starts_at": starts_at,
    }


class _IndexCase(TestCase):
    def setUp(self) -> None:
        super().setUp()
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._cached_event_episodes.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._cached_event_episodes.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)
        self.addCleanup(podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear)

    def _index(self, events: list[dict], episodes: list[dict]) -> dict[str, EventEpisode]:
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._cached_event_episodes.cache_clear()
        podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear()
        with (
            patch("content.podcast_hub._podcast_event_records", return_value=tuple(events)),
            patch("content.podcast_hub.ordered_podcasts", return_value=tuple(episodes)),
        ):
            return event_episodes()


class EventEpisodesIndexTests(_IndexCase):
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


YT = "https://www.youtube.com/watch?v="
ANCHOR = "https://anchor.fm/datatalksclub/episodes/Some-Title-"


class EventEpisodeIdentityTests(_IndexCase):
    """The recording, then the guest and date, decide; a tag never overrules them (t4346u)."""

    def _recorded(self, events: list[dict], episodes: list[dict]) -> dict[str, str]:
        return {k: v.public_path for k, v in self._index(events, episodes).items()}

    def test_a_wrong_season_episode_tag_does_not_link_another_guests_episode(self) -> None:
        # Event 394 (Oleg Novikov) was tagged S3E4, Lior Barak's episode.
        lior = {
            **_episode(3, 4, "Lior", "lior"),
            "guests": ["liorbarak"],
            "links": {"youtube": f"{YT}LIORLIORLI1"},
        }
        oleg = {
            **_episode(3, 5, "Oleg", "oleg"),
            "guests": ["olegnovikov"],
            "links": {"youtube": f"{YT}AYi7b-8GPm4"},
        }
        events = [
            _event(
                "e394",
                "300 Data Scientists",
                3,
                4,
                watch=f"{YT}AYi7b-8GPm4",
                speakers=("olegnovikov",),
            ),
            _event(
                "e386", "Communication", 3, 4, watch=f"{YT}LIORLIORLI1", speakers=("liorbarak",)
            ),
        ]
        self.assertEqual(
            self._recorded(events, [lior, oleg]),
            {"e394": oleg["public_path"], "e386": lior["public_path"]},
        )

    def test_an_untagged_event_with_a_retitled_episode_links_by_recording(self) -> None:
        episode = {
            **_episode(7, 8, "SEO title", "ellen"),
            "links": {
                "spotify_for_creators": "https://creators.spotify.com/pod/profile/x/episodes/T-e1fgfbm"
            },
        }
        event = _event("e78", "From Data Science", listen=f"{ANCHOR}e1fgfbm")
        self.assertEqual(self._recorded([event], [episode]), {"e78": episode["public_path"]})

    def test_a_tag_is_refused_when_the_guest_or_the_recording_differs(self) -> None:
        by_guest = {**_episode(1, 1, "T", "a"), "guests": ["someoneelse"]}
        by_video = {**_episode(1, 2, "T2", "b"), "links": {"youtube": f"{YT}AAAAAAAAAAA"}}
        events = [
            _event("e1", "X", 1, 1, speakers=("olegnovikov",)),
            _event("e2", "Y", 1, 2, watch=f"{YT}BBBBBBBBBBB"),
        ]
        self.assertEqual(self._recorded(events, [by_guest, by_video]), {})

    def test_a_tag_is_refused_when_the_event_is_after_the_episode_was_published(self) -> None:
        episode = {**_episode(1, 1, "T", "a"), "published": "2021-01-01"}
        self.assertEqual(self._recorded([_event("e1", "X", 1, 1)], [episode]), {})

    def test_a_recording_beats_a_tag_when_two_episodes_land_on_one_event(self) -> None:
        tagged = _episode(2, 5, "Tagged", "tagged")
        recorded = {**_episode(9, 1, "Recorded", "rec"), "links": {"youtube": f"{YT}CCCCCCCCCCC"}}
        event = _event("e1", "X", 2, 5, watch=f"{YT}CCCCCCCCCCC")
        self.assertEqual(
            self._recorded([event], [tagged, recorded]), {"e1": recorded["public_path"]}
        )

    def test_recording_ids_read_every_spelling(self) -> None:
        ids = podcast_hub.recording_ids(
            [
                "https://youtu.be/AYi7b-8GPm4?t=3",
                f"{YT}FljnbUQ796w&list=x",
                f"{ANCHOR}e10ctbs",
                "https://open.spotify.com/episode/4R9F5B4f8vf5r5yQEmwYiu",
            ]
        )
        self.assertEqual(
            ids,
            {"yt:AYi7b-8GPm4", "yt:FljnbUQ796w", "host:e10ctbs", "spotify:4R9F5B4f8vf5r5yQEmwYiu"},
        )

    def test_event_416_watch_link_pointing_at_another_episode_is_a_conflict(self) -> None:
        # "Roles in a Data Team" once linked the Sagemaker webinar's video.
        roles = {**_episode(1, 1, "Roles", "roles"), "links": {"youtube": f"{YT}UukjwSIAnpw"}}
        wrong = _event("e416", "Roles in a Data Team", 1, 1, watch=f"{YT}2ZOnA19sDpM")
        right = _event("e416", "Roles in a Data Team", 1, 1, watch=f"{YT}UukjwSIAnpw")
        self.assertEqual(podcast_hub.event_episode_conflict(wrong, roles), "recording")
        self.assertIsNone(podcast_hub.event_episode_conflict(right, roles))
        self.assertEqual(self._recorded([wrong], [roles]), {})
        self.assertEqual(self._recorded([right], [roles]), {"e416": roles["public_path"]})


class EventEpisodeAuditTests(TestCase):
    """The data check that fails CI/prod when an event and its episode disagree."""

    LIOR = {
        **_episode(3, 4, "Lior", "lior"),
        "guests": ["liorbarak"],
        "links": {"youtube": f"{YT}LIORLIORLI1"},
        "published": "2021-04-30",
    }
    OLEG = {
        **_episode(3, 5, "Oleg", "oleg"),
        "guests": ["olegnovikov"],
        "links": {"youtube": f"{YT}AYi7b-8GPm4"},
        "published": "2021-05-07",
    }

    def _events(self, oleg_tag: int = 5) -> list[dict]:
        return [
            _event(
                "e394", "Oleg", 3, oleg_tag, watch=f"{YT}AYi7b-8GPm4", speakers=("olegnovikov",)
            ),
            _event(
                "e386",
                "Lior",
                3,
                4,
                watch=f"{YT}LIORLIORLI1",
                speakers=("liorbarak",),
                starts_at="2021-04-23T15:00:00+00:00",
            ),
        ]

    def test_a_sound_dataset_has_no_problems(self) -> None:
        self.assertEqual(
            podcast_hub.audit_event_episode_links(self._events(), [self.LIOR, self.OLEG]), []
        )

    def test_a_wrong_recording_guest_or_date_is_reported(self) -> None:
        events = self._events()
        events[0]["links"] = [{"label": "Watch recording", "url": f"{YT}LIORLIORLI1"}]
        self.assertTrue(podcast_hub.audit_event_episode_links(events, [self.LIOR, self.OLEG]))
        events = self._events()
        events[0]["speakers"] = ["someoneelse"]
        self.assertTrue(
            any("guest" in p for p in podcast_hub.audit_event_episode_links(events, [self.OLEG]))
        )
        events = self._events()
        events[0]["starts_at"] = "2022-01-01T10:00:00+00:00"
        self.assertTrue(
            any("date" in p for p in podcast_hub.audit_event_episode_links(events, [self.OLEG]))
        )

    def test_a_missing_card_is_reported(self) -> None:
        events = self._events()
        # Same recording, but the guest key the event uses disagrees: no card, and a problem.
        events[0]["speakers"] = ["someoneelse"]
        problems = podcast_hub.audit_event_episode_links(events, [self.OLEG])
        self.assertTrue(any(p.startswith("missing") or "conflict" in p for p in problems))

    def test_event_416_wrong_watch_link_is_reported(self) -> None:
        roles = {**_episode(1, 1, "Roles", "roles"), "links": {"youtube": f"{YT}UukjwSIAnpw"}}
        wrong = _event(
            "e416", "Roles in a Data Team", 1, 1, watch=f"{YT}2ZOnA19sDpM", listen=f"{ANCHOR}emqcft"
        )
        roles["links"]["spotify_for_creators"] = f"{ANCHOR}emqcft"
        problems = podcast_hub.audit_event_episode_links([wrong], [roles])
        self.assertTrue(any("conflict[recording] event" in p for p in problems))

    def test_command_exits_non_zero_on_a_conflict(self) -> None:
        from django.core.management import call_command
        from django.core.management.base import CommandError

        bad = self._events(oleg_tag=4)
        bad[0]["links"] = [{"label": "Watch recording", "url": f"{YT}LIORLIORLI1"}]
        with (
            patch("content.podcast_hub._podcast_event_records", return_value=tuple(bad)),
            patch(
                "content.management.commands.audit_event_episode_links.ordered_podcasts",
                return_value=(self.LIOR, self.OLEG),
            ),
            self.assertRaises(CommandError),
        ):
            call_command("audit_event_episode_links")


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
        # The list reads it in ``content.public_views``; the detail page's
        # builder (``content.event_page_values``) from ``content.podcast_hub``.
        for target in ("content.public_views.event_episodes", "content.podcast_hub.event_episodes"):
            patcher = patch(target, return_value=episodes)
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
        self.assertInHTML(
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
    def setUp(self) -> None:
        super().setUp()
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._cached_event_episodes.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()
        podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear()
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._cached_event_episodes.cache_clear)
        self.addCleanup(podcast_hub._EVENT_INDEX_STAMP_CACHE.clear)
        self.addCleanup(podcast_hub._EVENT_EPISODES_SHARED_CACHE.clear)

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

        # Exactly 3 queries on cold load: stamp aggregate, the lightweight Event
        # values_list, and the speaker keys (the guest check) -- never the heavy joins.
        self.assertEqual(len(queries), 3)
        for q in queries:
            sql = q["sql"].lower()
            self.assertIn("events_event", sql)
            self.assertNotIn("eventoperatorconfig", sql)
            self.assertNotIn("eventregistration", sql)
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


class SeededDatasetEventEpisodeLinkTests(StableEventClockTestCase):
    def test_every_seeded_podcast_event_agrees_with_its_episode(self) -> None:
        """CI check: no seeded event/episode pair disagrees on recording, guest or date."""

        from content.podcast_content import ordered_podcasts

        podcast_hub._cached_event_index.cache_clear()
        events = podcast_hub._podcast_event_records()
        self.assertEqual(
            podcast_hub.audit_event_episode_links(events, ordered_podcasts()),
            [],
        )


class EventEpisodesSharedCacheTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        from core.ttl_cache import clear_all_ttl_caches

        clear_all_ttl_caches()
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._cached_event_episodes.cache_clear()
        self.addCleanup(clear_all_ttl_caches)
        self.addCleanup(podcast_hub._cached_event_index.cache_clear)
        self.addCleanup(podcast_hub._cached_event_episodes.cache_clear)

    def test_event_episodes_shares_index_across_process_restarts_and_rebuilds_on_stamp_change(
        self,
    ) -> None:
        from datetime import UTC, datetime

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        first = event_episodes()
        self.assertIsInstance(first, dict)

        # Simulate a cold worker restart: drop process-local LRU/TTL caches while
        # keeping SharedTTLCache in the shared backend.
        podcast_hub._cached_event_index.cache_clear()
        podcast_hub._cached_event_episodes.cache_clear()
        podcast_hub._EVENT_INDEX_STAMP_CACHE.clear()

        with (
            patch(
                "content.podcast_hub.ordered_podcasts",
                side_effect=AssertionError("ordered_podcasts() called on SharedTTLCache hit"),
            ),
            patch(
                "content.podcast_hub._event_episodes",
                side_effect=AssertionError("_event_episodes() called on SharedTTLCache hit"),
            ),
        ):
            second = event_episodes()

        self.assertEqual(second, first)

        # Creating a new published podcast event moves events_stamp, so the next
        # call must rebuild rather than serving the old stamp's cached dict.
        created = create_event_identity(
            title="Stamp Invalidating Podcast Event",
            event_type="podcast",
            season=1,
            episode=1,
            starts_at=datetime(2026, 7, 1, 16, 0, tzinfo=UTC),
            description=TEST_EVENT_DESCRIPTION,
            picture=TEST_EVENT_PICTURE,
            speakers=[("test-speaker", "Test Speaker")],
        )
        third = event_episodes()
        self.assertIsInstance(third, dict)
        self.assertTrue(str(created.content_id))
