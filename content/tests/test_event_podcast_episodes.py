"""A past podcast event links the published episode it recorded."""

from __future__ import annotations

from unittest.mock import patch

from django.test import TestCase

from content import podcast_hub
from content.podcast_hub import EventEpisode, event_episodes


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
    def _index(self, events: list[dict], episodes: list[dict]) -> dict[str, EventEpisode]:
        with (
            patch("content.podcast_hub.published_event_records", return_value=events),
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
        with patch("content.podcast_hub.published_event_records", return_value=events):
            index = podcast_hub.event_index()
        for record in episodes:
            event = index.match(record)
            assert event is not None
            self.assertEqual(found[event["identity_id"]].public_path, record["public_path"])
