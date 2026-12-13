from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import patch
from xml.etree import ElementTree

from community_base.events.models import Host
from django.core.exceptions import ImproperlyConfigured
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.utils.html import conditional_escape, escape

from content import catalogue, podcast_hub
from content.podcast_content import (
    EpisodeResource,
    ExternalLink,
    Guest,
    _spotify_creator_embed,
    episode_view,
    link_topics,
    listening_platform_phrase,
    ordered_podcasts,
    podcast_seasons,
    published_display,
    season_episodes,
)
from content.podcast_hub import guest_cards, podcast_season_path
from core.page_cache import reset_page_cache_state
from core.public_page_refresh import refresh_stale_pending
from core.seo import validated_canonical_url
from events.admin_services import update_speaker_title
from test_support.css_rules import foreign_stylesheets, links_the_design_system

AI_PRODUCTION_SLUG = "s24e06-how-to-build-ai-that-actually-ships-in-production"
GENAI_PILOTS_PATH = "/podcast/s24/e04-from-genai-pilots-to-production"
AI_ADOPTION_PATH = "/podcast/s24/e05-ai-adoption-in-enterprise-beyond-writing-code"
AI_PRODUCTION_PATH = "/podcast/s24/e06-how-to-build-ai-that-actually-ships-in-production"

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SITEMAP_NAMESPACE = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def _episode(slug: str) -> dict[str, Any]:
    """The published episode a test names, which the catalogue must hold."""

    record = catalogue.podcast(slug)
    assert record is not None, slug
    return record


def cache_directives(response) -> set[str]:
    return {
        directive.strip().casefold()
        for directive in response.headers.get("Cache-Control", "").split(",")
        if directive.strip()
    }


class PodcastOrderingTests(TestCase):
    def test_catalogue_orders_complete_seasons_without_mutating_stored_order(self) -> None:
        """The season list and each season's episode order are stable, derived facts.

        The real reviewed corpus happens to have 24 seasons with specific
        historical episode slugs in specific stored positions -- incidental to
        this check, which only needs the season list and per-season ordering
        to be correctly *derived*, not any particular real season count or
        slug.
        """

        published = catalogue.podcasts()
        source_order = tuple(episode["slug"] for episode in published)
        ordered = ordered_podcasts(published)
        seasons = podcast_seasons(published)

        self.assertEqual(
            [season.number for season in seasons],
            sorted({episode["season"] for episode in published}, reverse=True),
        )
        self.assertEqual(tuple(episode["slug"] for episode in published), source_order)
        # No two synthetic records share a (season, episode) pair, so the
        # published/slug tie-breakers this real catalogue also needs
        # (test_duplicate_episode_uses_published_descending_then_slug_ascending,
        # self-contained below) don't come into play here.
        self.assertEqual(
            [episode["slug"] for episode in ordered],
            [
                episode["slug"]
                for episode in sorted(published, key=lambda e: (-e["season"], -e["episode"]))
            ],
        )
        for season in seasons:
            self.assertEqual(
                [episode["episode"] for episode in season.episodes],
                sorted(
                    [episode["episode"] for episode in season.episodes],
                    reverse=True,
                ),
            )

    def test_duplicate_episode_uses_published_descending_then_slug_ascending(self) -> None:
        same_date = tuple(
            {
                "season": 1,
                "episode": 1,
                "published": "2026-01-01",
                "slug": slug,
            }
            for slug in ("z-last", "a-first")
        )
        self.assertEqual(
            [episode["slug"] for episode in ordered_podcasts(same_date)],
            ["a-first", "z-last"],
        )

    def test_numbering_gaps_are_not_filled_or_renumbered(self) -> None:
        """A missing episode number stays missing -- never filled or renumbered.

        The real reviewed corpus has specific historical gaps (season 24 has
        no episode 2, season 23 has no episode 8); this checks the same
        property with a small synthetic gapped season instead of requiring
        those exact real gaps to be reproduced.
        """

        gapped = tuple(
            {
                "season": 30,
                "episode": episode,
                "published": f"2026-03-{episode:02d}",
                "slug": f"synthetic-gap-season-episode-{episode}",
            }
            for episode in (5, 3, 1)
        )
        episodes_by_season = {
            season.number: [episode["episode"] for episode in season.episodes]
            for season in podcast_seasons(gapped)
        }
        self.assertEqual(episodes_by_season[30], [5, 3, 1])

    def test_malformed_numeric_metadata_and_empty_catalogue_fail_closed(self) -> None:
        valid = {
            "season": 1,
            "episode": 1,
            "published": "2026-01-01",
            "slug": "valid",
        }
        for field in ("season", "episode"):
            for value in (None, False, True, "1", 0, -1, 1.0):
                with self.subTest(field=field, value=value):
                    record = {**valid, field: value}
                    with self.assertRaisesRegex(ImproperlyConfigured, "positive integer"):
                        ordered_podcasts((record,))
            missing = dict(valid)
            del missing[field]
            with self.subTest(field=field, value="missing"):
                with self.assertRaisesRegex(ImproperlyConfigured, "positive integer"):
                    ordered_podcasts((missing,))
        with self.assertRaisesRegex(ImproperlyConfigured, "must not be empty"):
            podcast_seasons(())

    def test_only_normalized_podcast_seasons_are_valid_canonical_queries(self) -> None:
        for season in (1, 24, 999_999_999):
            canonical = f"https://datatalks.club/podcast?season={season}"
            self.assertEqual(validated_canonical_url(canonical), canonical)
        for value in (
            "https://datatalks.club/podcast?page=1",
            "https://datatalks.club/podcast?page=2",
            "https://datatalks.club/podcast?season=01",
            "https://datatalks.club/podcast?season=%32",
            "https://datatalks.club/podcast?other=2",
            "https://datatalks.club/podcast?season=2&other=1",
            "https://datatalks.club/podcast/example.html?season=2",
            "https://datatalks.club/blog?season=2",
            "https://datatalks.club/events?season=2",
            "https://datatalks.club/books?season=2",
            "https://datatalks.club/wiki?season=2",
        ):
            with self.subTest(value=value):
                self.assertEqual(validated_canonical_url(value), "")


class PodcastPageCompositionTests(TestCase):
    """The design system pages (issue #179) read every fact, or fail loudly."""

    def test_every_catalogue_record_composes_without_invention(self) -> None:
        records = catalogue.podcasts()
        views = tuple(episode_view(record) for record in records)

        self.assertEqual(len(views), len(records))
        for view, record in zip(views, records, strict=True):
            self.assertEqual(view.public_path, record["public_path"])
            self.assertEqual(view.season_episode, f"Season {view.season} · Episode {view.episode}")
            self.assertEqual(
                [guest.name for guest in view.guests],
                [guest["name"] for guest in record["guest_profiles"]],
            )
            self.assertEqual(
                {link.url for link in view.platform_links}, set(record["links"].values())
            )
            if view.watch_url:
                self.assertIn(view.watch_url, set(record["links"].values()))
        # A record with no publication date renders the page without one -- a fact
        # about the checked catalogue's own records, not a code-owned count. This
        # cross-checks the composed view against what the records actually declare
        # rather than pinning the real reviewed corpus's specific total.
        self.assertEqual(
            sum(1 for view in views if not view.published_display),
            sum(1 for record in records if not record.get("published")),
        )

    def test_guest_public_paths_keep_only_safe_root_relative_links(self) -> None:
        record = dict(ordered_podcasts()[0])
        cases = (
            ("/people/safe-guest.html", "/people/safe-guest.html"),
            ("//external.example/guest", ""),
            ("https://external.example/guest", ""),
            ("/people/safe-guest.html?tab=bio", ""),
            ("/people/safe-guest.html#bio", ""),
            ("/people/safe-guest.html/extra", ""),
            ("/podcast/safe-guest.html", ""),
            ("/people/../admin", ""),
            ("/people/%2e%2e/admin", ""),
            ("/people/safe-guest.html\x00", ""),
        )
        for raw_path, expected_path in cases:
            with self.subTest(raw_path=repr(raw_path)):
                record["guest_profiles"] = [
                    {"key": "", "name": "Synthetic Guest", "public_path": raw_path}
                ]
                self.assertEqual(episode_view(record).guests[0].public_path, expected_path)

        record["guest_profiles"] = [
            {"key": "unsafe-person", "name": "Synthetic Guest", "public_path": ""}
        ]
        view = episode_view(
            record,
            people_by_slug={"unsafe-person": {"public_path": "//external.example/guest"}},
        )
        self.assertEqual(view.guests[0].public_path, "")

    def test_the_subscribe_sentence_names_only_platforms_every_episode_carries(self) -> None:
        """There is no show feed to link, so the copy points at what does exist."""

        season = podcast_seasons()[0]
        episodes = season_episodes(season.episodes)

        phrase = listening_platform_phrase(episodes)

        for label in phrase.replace(" and ", ", ").split(", ") if phrase else ():
            for episode in episodes:
                self.assertIn(label, [link.label for link in episode.platform_links])
        self.assertNotIn("RSS", phrase)
        self.assertNotIn("feed", phrase.casefold())

    def test_the_subscribe_sentence_disappears_rather_than_naming_a_guess(self) -> None:
        record = dict(ordered_podcasts()[0])
        record["links"] = {}

        self.assertEqual(listening_platform_phrase(()), "")
        self.assertEqual(listening_platform_phrase((episode_view(record),)), "")

    def test_the_subscribe_sentence_reads_as_a_sentence(self) -> None:
        first, second = (dict(record) for record in ordered_podcasts()[:2])
        first["links"] = {"spotify": "https://open.spotify.com/episode/one"}
        second["links"] = {
            "spotify": "https://open.spotify.com/episode/two",
            "youtube": "https://www.youtube.com/watch?v=two",
        }

        self.assertEqual(listening_platform_phrase((episode_view(first),)), "Spotify")
        self.assertEqual(
            listening_platform_phrase((episode_view(second),)),
            "Spotify and YouTube",
        )
        # A platform only one of the two carries is not offered to either.
        self.assertEqual(
            listening_platform_phrase((episode_view(first), episode_view(second))),
            "Spotify",
        )

    def test_publication_dates_are_read_and_never_guessed(self) -> None:
        self.assertEqual(published_display("2021-02-23"), "Feb 23, 2021")
        self.assertEqual(published_display(""), "")
        with self.assertRaisesRegex(ImproperlyConfigured, "publication date is invalid"):
            published_display("23 February 2021")

    def test_times_link_only_where_the_page_has_a_youtube_player_to_seek(
        self,
    ) -> None:
        # Seeking never leaves the site: a time is a ``?t=`` link on the
        # episode's own page, and an episode without a YouTube player (here a
        # Spotify-only one) prints its times as plain text.
        record = dict(ordered_podcasts()[0])
        record["links"] = {"spotify": "https://open.spotify.com/episode/synthetic"}
        record["video"] = None
        record["transcript"] = [
            {"header": "Unseekable context"},
            {"line": "Readable without a numeric seek point.", "time": "About noon"},
            {"header": "Native seek point"},
            {"line": "A native listening fallback.", "sec": 42, "time": "0:42"},
        ]

        view = episode_view(record)

        self.assertEqual(len(view.timestamp_entries), 1)
        self.assertEqual(view.timestamp_entries[0].seek_href, "")
        self.assertEqual(view.transcript[1].seek_href, "")
        self.assertEqual(view.transcript[3].seek_href, "")

        seekable = episode_view(
            {
                **record,
                "links": {"youtube": "https://www.youtube.com/watch?v=Video_1"},
                "video": {"provider": "youtube", "id": "Video_1"},
            }
        )
        self.assertEqual(seekable.timestamp_entries[0].seek_href, "?t=42")
        self.assertEqual(seekable.transcript[3].seek_href, "?t=42")
        self.assertEqual(seekable.transcript[1].seek_href, "")

    def test_chapters_carry_their_length_and_transcript_turns_name_the_speaker_once(
        self,
    ) -> None:
        record = dict(ordered_podcasts()[0])
        record["links"] = {"youtube": "https://www.youtube.com/watch?v=Video_1"}
        record["video"] = {"provider": "youtube", "id": "Video_1"}
        record["transcript"] = [
            {"header": "Opening"},
            {"line": "Hello.", "sec": 0, "time": "0:00", "who": "Alexey"},
            {"line": "Welcome.", "sec": 30, "time": "0:30", "who": "Alexey"},
            {"line": "Thanks.", "sec": 60, "time": "1:00", "who": "Ada"},
            {"header": "Careers"},
            {"line": "So, careers.", "sec": 600, "time": "10:00", "who": "Alexey"},
            {"line": "Last word.", "sec": 1500, "time": "25:00", "who": "Ada"},
        ]

        view = episode_view(record)

        self.assertEqual([entry.duration for entry in view.timestamp_entries], ["10 min", "15 min"])
        self.assertEqual(
            [entry.anchor for entry in view.timestamp_entries],
            ["transcript-entry-0", "transcript-entry-4"],
        )
        self.assertEqual(
            [entry.new_turn for entry in view.transcript if entry.line],
            [True, False, True, True, True],
        )
        # A chapter heading inside the transcript carries its start, too.
        self.assertEqual(view.transcript[4].time, "10:00")
        self.assertEqual(view.transcript[4].seek_href, "?t=600")

    def test_timestamp_topics_use_the_first_timed_line_in_each_source_section(self) -> None:
        record = dict(ordered_podcasts()[0])
        record["links"] = {"youtube": "https://www.youtube.com/watch?v=Video_1"}
        record["video"] = {"provider": "youtube", "id": "Video_1"}
        record["transcript"] = [
            {"header": "A source-backed topic"},
            {"line": "An opening paragraph without a marker."},
            {"line": "The first paragraph with a marker.", "sec": 17, "time": "0:17"},
        ]

        view = episode_view(record)

        self.assertEqual(len(view.timestamp_entries), 1)
        self.assertEqual(view.timestamp_entries[0].label, "A source-backed topic")
        self.assertEqual(view.timestamp_entries[0].time, "0:17")
        self.assertEqual(view.timestamp_entries[0].seconds, 17)

    def test_spotify_creator_link_derives_a_safe_embed_without_inventing_an_id(self) -> None:
        target = _episode("synthetic-spotify-creator-source")
        creator_key = next(
            key for key in ("spotify_for_creators", "anchor") if key in target["links"]
        )
        record = {
            **target,
            "links": {creator_key: target["links"][creator_key]},
            "video": None,
        }

        view = episode_view(record)

        self.assertIsNotNone(view.spotify)
        assert view.spotify is not None
        self.assertEqual(view.spotify.provider, "spotify")
        self.assertEqual(
            view.spotify.media_id,
            "Synthetic-Spotify-Creator-Episode-e0",
        )
        self.assertEqual(
            view.spotify.embed_url,
            "https://creators.spotify.com/pod/profile/synthetic-creator/embed/episodes/"
            "Synthetic-Spotify-Creator-Episode-e0",
        )
        self.assertIs(view.player, view.spotify)
        self.assertIsNone(
            _spotify_creator_embed(
                "https://evil.example/pod/profile/datatalksclub/episodes/not-a-source"
            )
        )
        self.assertIsNone(
            _spotify_creator_embed(
                "https://creators.spotify.com/pod/profile/datatalksclub/episodes/not-safe/https:bad"
            )
        )

    def test_missing_or_invented_identity_fails_closed(self) -> None:
        record = dict(ordered_podcasts()[0])
        for field, value in (
            ("title", ""),
            ("description", "  "),
            ("season", 0),
            ("episode", "6"),
        ):
            with self.subTest(field=field):
                with self.assertRaises(ImproperlyConfigured):
                    episode_view({**record, field: value})
        with self.assertRaisesRegex(ImproperlyConfigured, "canonical path is invalid"):
            episode_view({**record, "public_path": "/podcast/renamed-by-hand"})
        with self.assertRaisesRegex(ImproperlyConfigured, "https address"):
            episode_view({**record, "links": {"youtube": "http://example.invalid/insecure"}})
        with self.assertRaisesRegex(ImproperlyConfigured, "must not be empty"):
            season_episodes(())


class PodcastEpisodeParityTests(TestCase):
    representative_slug = "synthetic-episode-one"

    def representative(self) -> dict:
        return _episode(self.representative_slug)

    def test_representative_composes_resources_video_timestamps_and_person_bio(self) -> None:
        record = self.representative()
        view = episode_view(record, people_by_slug=catalogue.people_by_slug())

        # The catalogue carries no episode artwork today: every record's `image_path`
        # is empty, this one included.
        self.assertEqual(record["image_path"], "")
        self.assertEqual(view.image_path, record["image_path"])
        self.assertEqual(
            [(resource.title, resource.url) for resource in view.resources],
            [
                ("Website", "https://example.invalid/synthetic-guest-two"),
                ("LinkedIn", "https://example.invalid/synthetic-guest-two-linkedin"),
            ],
        )
        self.assertIsNotNone(view.video)
        assert view.video is not None
        self.assertEqual(view.video.provider, "youtube")
        self.assertEqual(view.video.video_id, "aaaaaaaaaaa")
        self.assertEqual(
            view.video.embed_url,
            "https://www.youtube-nocookie.com/embed/aaaaaaaaaaa?enablejsapi=1&rel=0",
        )
        self.assertEqual(len(view.transcript), len(record["transcript"]))
        self.assertEqual(len(view.timestamp_entries), 10)
        self.assertEqual(
            view.timestamp_entries[0].label,
            "Synthetic Chapter 1",
        )
        self.assertEqual(view.timestamp_entries[0].seek_href, "?t=0")
        guest = view.guests[0]
        # The credit's display name is the person's catalogue title, derived at
        # read time now rather than frozen into the stored record.
        self.assertEqual(guest.name, "Synthetic Author Two")
        self.assertEqual(guest.image_path, "/images/authors/synthetic-two.jpg")
        self.assertIn("Senior Data Scientist at Synthetic Corp", guest.summary)
        self.assertEqual(
            [link.label for link in guest.profile_links],
            ["Website", "LinkedIn"],
        )

    def test_representative_page_is_server_rendered_and_undated_metadata_is_omitted(self) -> None:
        record = self.representative()
        response = self.client.get(record["public_path"])
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "max-age=0")
        for heading_id in (
            "overview-heading",
            "timestamps-heading",
            "guest-bios-heading",
            "related-episodes-heading",
        ):
            self.assertContains(response, f'id="{heading_id}"')
        # The transcript is its own page; the episode links to it.
        self.assertNotContains(response, 'id="transcript-heading"')
        self.assertContains(response, f'href="{record["public_path"]}/transcript"')
        self.assertContains(response, 'id="episode-player"')
        self.assertContains(response, 'href="?t=0"')
        self.assertNotIn('property="article:published_time"', body)
        match = re.search(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        assert match is not None
        graph = json.loads(match.group(1))["@graph"]
        entity = next(item for item in graph if item.get("@type") == "PodcastEpisode")
        self.assertNotIn("datePublished", entity)
        self.assertEqual(entity["episodeNumber"], record["episode"])
        self.assertEqual(entity["partOfSeason"]["seasonNumber"], record["season"])
        self.assertEqual(entity["url"], "https://datatalks.club" + record["public_path"])
        self.assertNotIn("wiki_graph", body)
        self.assertNotIn("list-manage.com", body)
        self.assertNotIn(record["transcript_provenance"]["source_url"], body)

    def test_public_podcast_pages_show_only_the_publication_date(self) -> None:
        record = self.representative()
        event = {
            "type": "podcast",
            "season": record["season"],
            "episode": record["episode"],
            "title": record["title"],
            "starts_at": "2026-01-05T10:00:00+00:00",
        }
        index = podcast_hub._build_event_index([event])
        for published, short_date in (("", ""), ("2026-01-09", "Jan 9")):
            with self.subTest(published=published):
                episode = {**record, "published": published}
                self.assertEqual(index.match(episode), event)
                with (
                    patch("content.catalogue.podcasts", return_value=(episode,)),
                    patch("content.podcast_hub._cached_event_index", return_value=index),
                ):
                    listing = self.client.get("/podcast")
                    detail = self.client.get(episode["public_path"])
                    home = self.client.get("/")
                self.assertNotContains(listing, "Jan 5")
                self.assertNotContains(detail, 'datetime="2026-01-05"')
                self.assertEqual(home.context["podcast"].short_date, short_date)
                if published:
                    self.assertContains(listing, short_date)
                    self.assertContains(detail, f'datetime="{published}"')
                else:
                    self.assertIsNone(detail.context["episode_date"])

    def test_the_head_holds_the_facts_the_guest_and_the_player(self) -> None:
        # The cream head holds the trail, the title, the season/episode fact
        # line, the guest's chip with their role and then the player: a plain
        # frame whose one primary action is "Play episode", with no picture
        # (2026-11-26 owner review: the generated posters are for social
        # previews only).  The standfirst is not repeated above the summary.
        record = self.representative()
        view = episode_view(record, people_by_slug=catalogue.people_by_slug())
        response = self.client.get(record["public_path"])
        body = response.content.decode()

        hero_start = body.find('class="band band-cream episode-hero"')
        about_start = body.find('class="band band-lavender episode-read"')
        self.assertNotEqual(hero_start, -1)
        self.assertNotEqual(about_start, -1)
        hero_html = body[hero_start:about_start]

        self.assertIn(escape(view.title), hero_html)
        # The trail names the season; the fact line names only the episode.
        self.assertIn(f"Episode {view.episode}", hero_html)
        self.assertNotIn(view.season_episode, hero_html)
        self.assertIn(escape(view.guests[0].name), hero_html)
        self.assertIn('class="person-chips episode-guests"', hero_html)
        self.assertNotIn(escape(view.description), hero_html)
        self.assertLess(hero_html.index("episode-guests"), hero_html.index("episode-player"))
        # The player bar's one play control, named for the episode.
        self.assertEqual(body.count("data-player-play\n"), 1)
        self.assertIn(f'aria-label="Play {escape(view.title)}"', hero_html)
        # The title is printed once, as the h1: no poster repeats it.
        self.assertNotIn("<img", hero_html.split("episode-guests", 1)[1].split("</div>", 1)[1])
        self.assertNotIn("/poster", body.split("</head>", 1)[1])

    def test_the_other_platforms_are_one_quiet_line_under_the_player(self) -> None:
        representative = self.representative()
        record = {
            **representative,
            "links": {
                **representative["links"],
                "apple": "https://podcasts.apple.com/us/podcast/synthetic/id1?i=2",
                "spotify": "https://open.spotify.com/episode/1kwtGLI6dOq2HgKzJmLMkw",
            },
        }
        view = episode_view(record)
        with patch("content.catalogue.podcasts", return_value=(record,)):
            response = self.client.get(record["public_path"])
        body = response.content.decode()

        line = re.search(
            r'<span class="podcast-listen" data-platform-links>.*?episode-transcript-link',
            body,
            re.S,
        )
        assert line is not None
        markup = line.group(0)
        self.assertIn("Also on", markup)
        self.assertNotIn("pill-button", markup)
        # Each platform as the episode cards list it: its mark and its name.
        self.assertIn("podcast-platform-icon", markup)
        self.assertEqual(
            re.findall(r'data-podcast-platform="([a-z_]+)"', markup),
            [link.provider for link in view.listener_platform_links],
        )
        self.assertIn('data-podcast-platform="youtube"', markup)
        self.assertNotIn("Listen to or watch on your favorite platform", body)

    def test_reading_sections_are_one_column_with_no_tabs_and_no_hidden_panels(self) -> None:
        # Every section is server-rendered in reading order and reachable by
        # its anchor; there is no tab widget to hide one behind another.
        record = self.representative()
        response = self.client.get(record["public_path"])
        body = response.content.decode()

        self.assertNotIn('role="tablist"', body)
        self.assertNotIn('role="tab"', body)
        self.assertNotIn("episode-tab", body)
        positions = []
        for section_id in ("overview", "timestamps", "guests"):
            match = re.search(rf'<section id="{section_id}"[^>]*>', body)
            self.assertIsNotNone(match, section_id)
            assert match is not None
            self.assertNotIn("hidden", match.group(0))
            positions.append(match.start())
        self.assertEqual(positions, sorted(positions))
        # The transcript is its own page, not a fold on this one.
        self.assertNotIn('<section id="transcript"', body)
        self.assertNotIn("data-transcript-fold", body)

    def test_chapters_fold_past_eight_only_with_script(self) -> None:
        record = self.representative()
        view = episode_view(record)
        body = self.client.get(record["public_path"]).content.decode()
        chapters = body[body.index('<section id="timestamps"') :]
        chapters = chapters[: chapters.index("</section>")]

        # Every chapter is in the markup, so without JavaScript all show; the
        # script folds them past the eighth and reveals the button that says
        # how many there are.
        self.assertEqual(chapters.count('class="chapter-row"'), len(view.timestamp_entries))
        self.assertNotIn("is-folded", chapters)
        if len(view.timestamp_entries) > 10:
            self.assertRegex(chapters, r"data-chapters-more\s+hidden")
            self.assertIn(f"Show all {len(view.timestamp_entries)} chapters", chapters)
        else:
            self.assertNotIn("data-chapters-more", chapters)
        for entry in view.timestamp_entries:
            if entry.seek_href:
                self.assertIn(f'data-seconds="{entry.seconds}"', chapters)
                self.assertIn(f'href="{entry.seek_href}"', chapters)

    def test_links_mentioned_leave_out_the_guests_own_profiles(self) -> None:
        guest = Guest(
            name="Ada Example",
            public_path="/people/ada.html",
            profile_links=(
                ExternalLink(label="Website", url="https://ada.example/"),
                ExternalLink(label="LinkedIn", url="https://www.linkedin.com/in/ada"),
            ),
        )
        record = self.representative()
        view = episode_view(record)
        resources = (
            EpisodeResource(title="Ada's site", url="http://www.ada.example"),
            EpisodeResource(title="Someone on LinkedIn", url="https://linkedin.com/in/someone/"),
            EpisodeResource(title="A GitHub account", url="https://github.com/someone"),
            EpisodeResource(title="The paper", url="https://arxiv.org/abs/1234.5678"),
            EpisodeResource(title="A repository", url="https://github.com/someone/project"),
        )
        episode = dataclasses.replace(view, guests=(guest,), resources=resources)
        self.assertEqual(
            [resource.title for resource in episode.mentioned_links],
            ["The paper", "A repository"],
        )

    def test_without_mentioned_links_the_section_is_left_out(self) -> None:
        # The representative's show notes are only its guest's own profiles.
        record = self.representative()
        view = episode_view(record, people_by_slug=catalogue.people_by_slug())
        self.assertTrue(view.links)
        self.assertEqual(view.mentioned_links, ())
        body = self.client.get(record["public_path"]).content.decode()
        self.assertNotIn('id="links-heading"', body)

    def render_record(self, record: dict) -> str:
        view = episode_view(record, people_by_slug=catalogue.people_by_slug())
        return render_to_string(
            "public/podcast_detail.html",
            {
                "episode": view,
                "summary_runs": link_topics(view.summary_paragraphs or (view.description,), ()),
                "guest_cards": guest_cards(view.guests),
                "record": record,
                "previous_episode": None,
                "next_episode": None,
                "related_episodes": (),
                "episode_graph": None,
            },
        )

    def test_the_reading_column_opens_with_the_summary(self) -> None:
        record = {
            **self.representative(),
            "summary": "What they discussed.\n\nThe key takeaway,\nwrapped in the source.",
        }
        view = episode_view(record)
        self.assertEqual(
            view.summary_paragraphs,
            ("What they discussed.", "The key takeaway, wrapped in the source."),
        )
        body = self.render_record(record)

        overview_start = body.index('<section id="overview"')
        overview_html = body[overview_start : body.index("</section>", overview_start)]
        self.assertIn("What we talked about", overview_html)
        self.assertIn("<p>What they discussed.</p>", overview_html)
        self.assertIn("<p>The key takeaway, wrapped in the source.</p>", overview_html)
        self.assertNotIn(escape(view.description), overview_html)
        self.assertNotIn('id="show-notes"', body)
        self.assertLess(overview_start, body.index('<section id="timestamps"'))
        self.assertLess(
            body.index('<section id="timestamps"'), body.index('id="guest-bios-heading"')
        )

    def test_each_guest_is_the_shared_about_block_with_bio_and_icon_links(self) -> None:
        record = self.representative()
        body = self.render_record(record)
        overview_start = body.index('<section id="guests"')
        overview_html = body[overview_start : body.index("</section>", overview_start)]
        guest = episode_view(record, people_by_slug=catalogue.people_by_slug()).guests[0]

        # Each guest is the shared "About" block an event's speakers use too:
        # no card, the face from the shared chip, the bio in full.
        self.assertEqual(
            overview_html.count('<article class="person-about">'), len(record["guest_profiles"])
        )
        self.assertNotIn("guest-card", overview_html)
        self.assertIn("person-chip-portrait", overview_html)
        self.assertIn(escape(guest.summary), overview_html)
        # No "Read more": the guest's own section lets the bio read.
        self.assertNotIn("Read more", overview_html)
        for link in guest.profile_links:
            with self.subTest(link=link.label):
                # Each link says where it goes, in words, after the site's mark.
                self.assertRegex(
                    overview_html,
                    rf'(?s)<a class="band-link" href="{re.escape(link.url)}"[^>]*>\s*'
                    rf"(?:<svg.*?</svg>\s*)?{re.escape(link.label)}<span",
                )

    def test_a_guest_card_names_the_role_and_marks_each_link(self) -> None:
        (card,) = guest_cards(
            (
                Guest(
                    name="Ada Example",
                    public_path="/people/ada.html",
                    summary="Ada Example is a Staff Data Engineer at Example, based in Berlin.",
                    profile_links=(
                        ExternalLink(label="LinkedIn", url="https://www.linkedin.com/in/ada"),
                        ExternalLink(label="Twitter", url="https://twitter.com/ada"),
                        ExternalLink(label="GitHub", url="https://github.com/ada"),
                        ExternalLink(label="Website", url="https://ada.example"),
                    ),
                ),
            )
        )

        self.assertEqual(card.role, "Staff Data Engineer at Example")
        self.assertEqual([link.icon for link in card.links], ["linkedin", "x", "github", "website"])

    def test_without_a_summary_the_column_opens_with_the_standfirst(self) -> None:
        record = {**self.representative(), "summary": ""}
        view = episode_view(record)
        self.assertEqual(view.summary_paragraphs, ())
        body = self.render_record(record)

        overview_start = body.index('<section id="overview"')
        overview_html = body[overview_start : body.index("</section>", overview_start)]
        self.assertIn(f"<p>{escape(view.description)}</p>", overview_html)
        self.assertIn('id="guest-bios-heading"', body)

    def test_transcript_downloads_as_plain_text(self) -> None:
        record = self.representative()
        view = episode_view(record)
        response = self.client.get(record["public_path"] + "/transcript.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn("attachment;", response["Content-Disposition"])
        self.assertIn('filename="dtc-podcast-', response["Content-Disposition"])
        text = response.content.decode("utf-8")
        self.assertTrue(text.startswith(view.title + "\n"))
        spoken = next(entry for entry in view.transcript if entry.line)
        self.assertIn(spoken.line, text)
        page = self.client.get(record["public_path"] + "/transcript").content.decode()
        self.assertIn(f'href="{record["public_path"]}/transcript.txt"', page)

    def test_timestamps_are_topic_markers_separate_from_transcript_body(self) -> None:
        record = self.representative()
        view = episode_view(record, people_by_slug=catalogue.people_by_slug())
        response = self.client.get(record["public_path"])
        body = response.content.decode()

        timestamp_text = " ".join(f"{entry.time} {entry.label}" for entry in view.timestamp_entries)
        transcript_body = " ".join(entry.line for entry in view.transcript if entry.line)
        self.assertNotEqual(timestamp_text, transcript_body)
        self.assertNotIn(transcript_body, timestamp_text)
        self.assertNotIn(view.transcript[2].line, timestamp_text)

        timestamp_start = body.index('<section id="timestamps"')
        timestamp_end = body.index("</section>", timestamp_start)
        timestamp_markup = body[timestamp_start:timestamp_end]
        self.assertEqual(
            timestamp_markup.count('class="chapter-row"'),
            len(view.timestamp_entries),
        )
        self.assertNotIn(view.transcript[2].line, timestamp_markup)
        transcript_page = self.client.get(record["public_path"] + "/transcript").content.decode()
        self.assertIn(view.transcript[2].line, transcript_page)
        self.assertNotIn(view.transcript[2].line, body)

    def test_checked_detail_renders_with_internal_resource(self) -> None:
        internal_resource_record = _episode("synthetic-episode-s24e01")
        view = episode_view(
            internal_resource_record,
            people_by_slug=catalogue.people_by_slug(),
            resource_podcast_records=catalogue.podcasts(),
        )
        target = _episode("synthetic-episode-s24e02")
        expected_internal_url = (
            f"/podcast/s{target['season']:02d}/e{target['episode']:02d}-{target['slug']}"
        )
        self.assertIn(
            expected_internal_url,
            [resource.url for resource in view.resources],
        )
        resource_response = self.client.get(internal_resource_record["public_path"])
        self.assertContains(
            resource_response,
            f'href="{expected_internal_url}"',
        )
        self.assertNotContains(
            resource_response,
            'href="/podcast/s16e09-become-data-freelancer.html"',
        )

    def test_resource_urls_fail_closed_without_taking_down_the_episode_page(self) -> None:
        record = self.representative()
        for unsafe in (
            "http://example.invalid/resource",
            "javascript:alert(1)",
            "//example.invalid/resource",
            "/podcast/../admin.html",
            "/podcast/episode.html?next=/admin",
            "/podcast/not-in-catalog.html",
            "/blog/episode.html",
        ):
            with self.subTest(unsafe=unsafe):
                view = episode_view(
                    {
                        **record,
                        "resources": [{"title": "Unsafe", "url": unsafe}],
                    },
                    resource_podcast_records=catalogue.podcasts(),
                )
                self.assertEqual(view.resources, ())

    def test_a_player_present_episode_renders_no_redundant_artwork_figure(self) -> None:
        record = self.representative()
        response = self.client.get(record["public_path"])
        body = response.content.decode()

        self.assertNotIn('class="episode-artwork"', body)
        self.assertNotIn("episode-artwork-missing", body)

    def test_a_no_player_episode_draws_no_frame_and_no_artwork(self) -> None:
        # No catalogue record lacks a player today (verified against the full
        # catalogue), so this exercises the documented no-player state with a
        # synthetic record: no frame, no picture, and no listening line when
        # there is nowhere to listen.
        record = self.representative()
        synthetic = {
            **record,
            "slug": "synthetic-no-player-episode",
            "public_path": "/podcast/s20/e06-synthetic-no-player-episode",
            "video": None,
            "links": {},
        }
        view = episode_view(synthetic, people_by_slug=catalogue.people_by_slug())
        self.assertIsNone(view.player)

        with patch("content.catalogue.podcasts", return_value=(synthetic,)):
            response = self.client.get(synthetic["public_path"])

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn('class="player-frame', body)
        self.assertNotIn("data-platform-links", body)
        self.assertNotIn("player-art", body)

    def test_episode_page_omits_unsafe_guest_paths_but_keeps_root_relative_links(self) -> None:
        record = self.representative()
        safe_path = "/people/aleksandrkim.html"
        unsafe_paths = (
            "//external.example/guest",
            "/people/safe-guest.html?tab=bio",
            "/people/safe-guest.html#bio",
            "/people/safe-guest.html/extra",
            "/podcast/safe-guest.html",
            "/people/../admin",
            "/people/safe-guest.html\x00",
        )
        synthetic = {
            **record,
            "slug": "synthetic-guest-path-validation",
            "public_path": "/podcast/s20/e06-synthetic-guest-path-validation",
            "guest_profiles": [
                {"key": "", "name": "Safe Guest", "public_path": safe_path},
                *(
                    {"key": "", "name": f"Unsafe Guest {index}", "public_path": path}
                    for index, path in enumerate(unsafe_paths, start=1)
                ),
            ],
        }

        with patch("content.catalogue.podcasts", return_value=(synthetic,)):
            response = self.client.get(synthetic["public_path"])

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{safe_path}"')
        for path in unsafe_paths:
            self.assertNotIn(f'href="{path}"', body)

    def test_spotify_creator_episode_renders_the_responsive_accessible_player(self) -> None:
        source = _episode("synthetic-spotify-creator-source")
        creator_key = next(
            key for key in ("spotify_for_creators", "anchor") if key in source["links"]
        )
        synthetic = {
            **source,
            "slug": "synthetic-spotify-creator-player",
            "public_path": "/podcast/s25/e01-synthetic-spotify-creator-player",
            "links": {creator_key: source["links"][creator_key]},
            "video": None,
            "resources": [],
            "transcript": [],
            "guest_profiles": [],
            "guests": [],
        }

        with patch("content.catalogue.podcasts", return_value=(synthetic,)):
            response = self.client.get(synthetic["public_path"])

        self.assertEqual(response.status_code, 200)
        # With no audio file and no video there is no player to draw, and no
        # frame loads with the page.
        self.assertNotContains(response, 'id="episode-player"')
        self.assertNotContains(response, "<iframe")

    def test_s24e05_youtube_player_uses_the_stored_watch_url_identity(self) -> None:
        source = self.representative()
        view = episode_view(source, people_by_slug=catalogue.people_by_slug())

        self.assertEqual(source["links"]["youtube"], "https://www.youtube.com/watch?v=aaaaaaaaaaa")
        self.assertIsNotNone(view.video)
        assert view.video is not None
        self.assertEqual(view.video.video_id, "aaaaaaaaaaa")
        self.assertEqual(
            view.video.embed_url,
            "https://www.youtube-nocookie.com/embed/aaaaaaaaaaa?enablejsapi=1&rel=0",
        )
        response = self.client.get(source["public_path"])
        self.assertContains(
            response, f'data-video-embed="{view.video.embed_url.replace("&", "&amp;")}"'
        )
        self.assertContains(response, f'href="{view.video.watch_url}"')

    def test_dated_episode_keeps_exact_visible_and_structured_publication_date(self) -> None:
        record = self.representative()
        dated = {
            **record,
            "slug": "synthetic-dated-episode",
            "public_path": "/podcast/s20/e06-synthetic-dated-episode",
            "published": "2026-02-03",
        }
        with patch("content.catalogue.podcasts", return_value=(dated,)):
            response = self.client.get(dated["public_path"])
        body = response.content.decode()
        self.assertContains(response, 'property="article:published_time" content="2026-02-03"')
        self.assertContains(response, 'datetime="2026-02-03"')
        match = re.search(
            r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
            body,
            re.DOTALL,
        )
        self.assertIsNotNone(match)
        assert match is not None
        entity = next(
            item
            for item in json.loads(match.group(1))["@graph"]
            if item.get("@type") == "PodcastEpisode"
        )
        self.assertEqual(entity["datePublished"], "2026-02-03")

    def test_query_detail_is_no_store_and_unsafe_methods_keep_allowlist(self) -> None:
        record = self.representative()
        response = self.client.get(record["public_path"] + "?utm_source=test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store, max-age=0")
        cued = self.client.get(record["public_path"] + "?t=95")
        self.assertEqual(cued.status_code, 200)
        self.assertEqual(cued.headers["Cache-Control"], "max-age=0")
        mixed = self.client.get(record["public_path"] + "?t=95&utm_source=test")
        self.assertEqual(mixed.status_code, 200)
        self.assertEqual(mixed.headers["Cache-Control"], "no-store, max-age=0")
        post = self.client.post(record["public_path"])
        self.assertEqual(post.status_code, 405)
        self.assertEqual(post.headers["Allow"], "GET, HEAD")
        self.assertEqual(cache_directives(post), {"no-store", "max-age=0"})

    def test_optional_media_and_reading_fields_omit_empty_controls(self) -> None:
        record = self.representative()
        synthetic = {
            **record,
            "slug": "synthetic-no-media",
            "public_path": "/podcast/s20/e06-synthetic-no-media",
            "title": "Synthetic episode without optional media",
            "links": {"spotify": "https://open.spotify.com/episode/synthetic"},
            "guest_profiles": [{"key": "unknown", "name": "Unknown Guest", "public_path": ""}],
            "guests": ["unknown"],
            "image_path": "/images/podcast/not-available.jpg",
            "media_available": False,
            "resources": [],
            "video": None,
            "audio_url": None,
            "transcript": [],
        }
        with patch("content.catalogue.podcasts", return_value=(synthetic,)):
            response = self.client.get(synthetic["public_path"])
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        # No player to draw: the page offers the one place to listen as text.
        # (Asserted on the label element: the phrase also used to appear in a
        # design-system CSS comment inlined into every page.)
        self.assertNotContains(response, 'class="player-frame')
        self.assertNotContains(response, 'class="player-card')
        self.assertRegex(body, r'class="podcast-listen-label">\s*Listen on\s*</span>')
        self.assertContains(response, 'href="https://open.spotify.com/episode/synthetic"')
        self.assertNotContains(response, 'id="show-notes-heading"')
        self.assertNotContains(response, "No show notes are available")
        for heading_id in ("timestamps-heading", "transcript-heading"):
            self.assertNotIn(f'id="{heading_id}"', body)
        self.assertNotIn('id="podcast-video-player"', body)
        self.assertNotIn('href="#"', body)
        # A guest without a portrait gets their initials, decorative, in the chip.
        self.assertContains(response, "person-chip-initials")
        self.assertNotIn("not-available.jpg", body)
        # Without artwork the preview is still the episode's in-app card.
        self.assertRegex(body, r'property="og:image" content="[^"]+/social/[0-9a-f]{20}\.png"')
        self.assertIn('name="twitter:image"', body)

    def test_youtube_player_is_a_first_party_click_to_play_frame(self) -> None:
        """Nothing loads from YouTube until the reader presses play.

        The frame carries no picture (the privacy notice names no video
        provider as a recipient), the control's accessible name says what
        pressing it does, and without JavaScript it is a plain link to the
        YouTube watch page.
        """

        record = self.representative()
        artwork = {**record, "image_path": "/images/podcast/poster.jpg", "media_available": True}
        view = episode_view(artwork)
        assert view.video is not None
        with patch("content.catalogue.podcasts", return_value=(artwork,)):
            response = self.client.get(artwork["public_path"])
            cued = self.client.get(artwork["public_path"] + "?t=95")
            junk = self.client.get(artwork["public_path"] + "?t=%C2%B2")
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        play = re.search(r'<a\s+class="player-play[^"]*".*?</a>', body, re.S)
        assert play is not None
        markup = play.group(0)
        self.assertIn(f'href="{view.video.watch_url}"', markup)
        self.assertIn(f'aria-label="Play {conditional_escape(view.title)}"', markup)
        self.assertNotIn("<img", markup)
        self.assertNotIn("/images/podcast/poster.jpg", body.split("</head>", 1)[1])
        self.assertNotIn("data-start", body)
        # No YouTube frame, thumbnail host or script is requested before the click.
        self.assertNotIn("<iframe", body)
        for host in ("i.ytimg.com", "img.youtube.com", "youtube.com/iframe_api"):
            self.assertNotIn(host, body)

        # ``?t=`` is read by the player script from the address (intake
        # 2a3f03c4): the server renders the same bytes for every cue, so all
        # cues share one cached page, and cued renders stay shareable.
        self.assertEqual(cued.content, response.content)
        self.assertEqual(junk.content, response.content)
        self.assertEqual(cued.headers["Cache-Control"], "max-age=0")

    def test_player_controls_are_revealed_by_script_only(self) -> None:
        """Without JavaScript the bar is a link to the episode, not dead controls."""

        record = self.representative()
        body = self.client.get(record["public_path"]).content.decode()
        player = body[body.index('id="episode-player"') :]
        player = player[: player.index("data-player-video")]
        self.assertRegex(player, r"data-player-scrub[^>]*\shidden")
        self.assertRegex(player, r"data-player-speed[^>]*\shidden")

    def test_valid_video_without_artwork_omits_the_redundant_artwork(
        self,
    ) -> None:
        record = self.representative()
        synthetic = {
            **record,
            "slug": "synthetic-video-without-artwork",
            "public_path": "/podcast/s20/e06-synthetic-video-without-artwork",
            "links": {"youtube": record["links"]["youtube"]},
            "image_path": "",
            "media_available": False,
            "resources": [],
            "transcript": [],
            "guest_profiles": [],
            "guests": [],
        }
        with patch("content.catalogue.podcasts", return_value=(synthetic,)):
            response = self.client.get(synthetic["public_path"])

        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="episode-player"')
        # The player is the head's action; a video-present episode with no
        # image shows no separate artwork note and no picture in the bar.
        self.assertNotIn("Artwork unavailable.", body)
        self.assertNotIn("<img", body.split('id="episode-player"', 1)[1].split("</div>", 1)[0])
        # The link preview is the episode's in-app card, never the missing artwork.
        self.assertRegex(body, r'property="og:image" content="[^"]+/social/[0-9a-f]{20}\.png"')


class PodcastSeasonNavigationTests(TestCase):
    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_podcast_catalogue_refreshes_when_a_guest_title_is_published(self) -> None:
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)
        new_title_key = "synthetic-published-title"
        bio_only_key = "synthetic-biography-title"
        Host.objects.create(
            slug="synthetic-speaker-slug", external_ref=new_title_key, name="Example Guest"
        )
        Host.objects.create(slug=bio_only_key, name="Example Writer", title="")
        record = {
            **_episode(AI_PRODUCTION_SLUG),
            "guest_profiles": [
                {"key": new_title_key, "name": "Example Guest"},
                {"key": bio_only_key, "name": "Example Writer"},
            ],
        }
        people = {bio_only_key: {"summary": "Example Writer is a writer and developer."}}
        title = "Staff Engineer at R&D"
        title_chip = '<span class="person-chip-role">Staff Engineer at R&amp;D</span>'
        fallback_chip = '<span class="person-chip-role">Writer and developer</span>'
        with (
            patch("content.catalogue.podcasts", return_value=(record,)),
            patch("content.catalogue.chip_people_by_slug", return_value=people),
        ):
            self.assertContains(Client().get("/podcast"), fallback_chip, html=True)
            cached = Client().get("/podcast")
            self.assertEqual(cached.headers.get("X-Page-Cache"), "HIT")
            self.assertNotContains(cached, title_chip, html=True)

            with self.captureOnCommitCallbacks(execute=True):
                update_speaker_title({"title": title}, short=new_title_key)

            refreshed = Client().get("/podcast")
            # The title write orphans the hub entry: the next request is
            # served stale while the worker re-renders it (intake 60469e10).
            self.assertEqual(refreshed.headers.get("X-Page-Cache"), "STALE")
            self.assertContains(refreshed, fallback_chip, html=True)
            self.assertEqual(refresh_stale_pending().refreshed, 1)
            fresh = Client().get("/podcast")
            self.assertEqual(fresh.headers.get("X-Page-Cache"), "HIT")
            self.assertContains(fresh, title_chip, html=True)
            self.assertContains(fresh, fallback_chip, html=True)

    def test_an_empty_catalogue_draws_the_hub_instead_of_failing(self) -> None:
        """A fresh environment before the podcast ingest has no season at all."""

        with patch("content.catalogue.podcasts", return_value=()):
            response = self.client.get("/podcast")
            season = self.client.get("/podcast/s03/")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No episodes are published yet.")
        self.assertNotContains(response, "data-podcast-season")
        self.assertEqual(season.status_code, 404)

    def test_each_actual_season_contains_one_complete_season_and_all_details_once(self) -> None:
        seasons = podcast_seasons()
        seen_paths: list[str] = []
        # The real reviewed corpus happens to have exactly 24 contiguous
        # seasons; that count is incidental corpus shape, not something this
        # check needs -- it only needs every season the catalogue actually
        # has to render completely and exactly once.
        latest_season = seasons[0].number

        for season in seasons:
            path = (
                "/podcast" if season.number == latest_season else f"/podcast/s{season.number:02d}/"
            )
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.context["season"].number, season.number)
            self.assertNotIn("seasons", response.context)
            body = response.content.decode()
            page_paths = [episode["public_path"] for episode in season.episodes]
            self.assertEqual(body.count("data-podcast-season="), 1)
            self.assertEqual(body.count("data-podcast-episode"), len(page_paths))
            for episode in season.episodes:
                self.assertIn(f'href="{episode["public_path"]}"', body)
                self.assertIn(str(conditional_escape(episode["title"])), body)
                for guest in episode["guest_profiles"]:
                    if guest["public_path"]:
                        self.assertIn(f'href="{guest["public_path"]}"', body)
            seen_paths.extend(page_paths)

        expected_paths = {episode["public_path"] for episode in catalogue.podcasts()}
        self.assertEqual(set(seen_paths), expected_paths)

        for detail_path in seen_paths:
            detail = self.client.get(detail_path)
            self.assertEqual(detail.status_code, 200)
            self.assertContains(
                detail,
                f'<link rel="canonical" href="https://datatalks.club{detail_path}">',
                count=1,
            )
            payload_match = re.search(
                r'<script type="application/ld\+json">\s*(.*?)\s*</script>',
                detail.content.decode(),
                re.DOTALL,
            )
            self.assertIsNotNone(payload_match)
            assert payload_match is not None
            types = {item.get("@type") for item in json.loads(payload_match.group(1))["@graph"]}
            self.assertIn("PodcastEpisode", types)

    def test_detail_routes_are_all_hierarchical_stable_id_paths(self) -> None:
        """Every published episode's own path is a hierarchical, non-.html final.

        This used to also check those finals and their aliases against the
        catalogue's ``editorial_route_migration`` singleton -- a frozen,
        once-migrated fact about the reviewed catalogue's redirect graph, on
        the retired ``ContentDocument`` mechanism (see
        ``content/tests/test_editorial_route_migration_contract.py``, which
        dropped the equivalent check the same way once
        ``import_public_content.py`` -- the singleton's only writer -- was
        deleted). What remains here is the live behavior a real request still
        depends on: the canonical path answers. Retired flat and fused spellings
        resolve through the episode catalogue to the same canonical (tested
        below and in test_canonical_routes); explicit lost-backlink aliases are
        tested separately in test_canonical_routes.
        """

        podcasts = catalogue.podcasts()
        podcast_finals = {episode["public_path"] for episode in podcasts}

        self.assertTrue(all(path.startswith("/podcast/") for path in podcast_finals))
        self.assertFalse(any(path.endswith(".html") for path in podcast_finals))
        self.assertIn(GENAI_PILOTS_PATH, podcast_finals)
        self.assertIn(AI_ADOPTION_PATH, podcast_finals)
        self.assertIn(AI_PRODUCTION_PATH, podcast_finals)

        # Every episode answers 200 on its hierarchical final.
        episode = podcasts[0]
        final_path = episode["public_path"]
        query = "utm_source=oncall%2Btest&x=a%2Fb&blank="
        for method in ("GET", "HEAD"):
            response = self.client.generic(method, f"{final_path}?{query}", follow=False)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("Location", response.headers)
        self.assertEqual(self.client.post(final_path).status_code, 405)

        # The episode's retired flat address redirects to the same canonical.
        legacy = f"/podcast/{episode['slug']}.html"
        for method in ("GET", "HEAD"):
            response = self.client.generic(method, f"{legacy}?{query}", follow=False)
            self.assertEqual(response.status_code, 301)
            self.assertEqual(response.headers["Location"], f"{final_path}?{query}")

        # A flat address with no episode behind it is a real 404.
        unknown = "/podcast/no-such-episode.html"
        for method in ("GET", "HEAD"):
            response = self.client.generic(method, f"{unknown}?{query}", follow=False)
            self.assertEqual(response.status_code, 404)
            self.assertNotIn("Location", response.headers)

    def test_s24e05_canonical_route_and_retired_html_alias(self) -> None:
        episode = _episode("s24e05-ai-adoption-in-enterprise-beyond-writing-code")
        canonical = episode["public_path"]
        legacy = f"/podcast/{episode['slug']}.html"
        query = "utm_source=route%2Btest&blank="

        self.assertEqual(canonical, AI_ADOPTION_PATH)
        final = self.client.get(f"{canonical}?{query}", follow=False)
        self.assertEqual(final.status_code, 200)
        self.assertContains(
            final,
            f'<link rel="canonical" href="https://datatalks.club{canonical}">',
            count=1,
        )
        self.assertContains(
            final,
            f'<meta property="og:url" content="https://datatalks.club{canonical}">',
            count=1,
        )
        for method in ("GET", "HEAD"):
            response = self.client.generic(method, f"{legacy}?{query}", follow=False)
            self.assertEqual(response.status_code, 301)
            self.assertEqual(response.headers["Location"], f"{canonical}?{query}")
            self.assertEqual(response.headers["Cache-Control"], "public, max-age=300")
        self.assertEqual(self.client.post(legacy).status_code, 405)

        competing_path = (
            f"/podcast/s{episode['season']:02d}/e{episode['episode']:02d}-competing-title"
        )
        for method in ("GET", "HEAD"):
            response = self.client.generic(method, competing_path, follow=False)
            self.assertEqual(response.status_code, 301)
            self.assertEqual(response.headers["Location"], canonical)
        self.assertEqual(self.client.post(competing_path).status_code, 405)

    def test_retired_flat_and_fused_spellings_redirect_to_the_canonical(self) -> None:
        """Every retired episode spelling with an episode behind it redirects.

        The old static site served ``/podcast/<slug>.html``, the bare
        ``/podcast/<slug>``, and the fused ``/podcast/sNNeNN-<slug>[.html]``
        and ``/podcast/sNNeNN/<slug>`` shapes.  Each resolves through the
        episode catalogue -- numbers first, then the source slug, then the
        canonical tail -- in one hop with the raw query preserved.  A slug
        with no episode behind it is a real 404, never a generic redirect.
        """

        episode = _episode("synthetic-episode-one")
        canonical = episode["public_path"]
        self.assertEqual(canonical, "/podcast/s20/e06-synthetic-episode-one")
        query = "utm_source=legacy%2Btest&blank="
        legacy_sources = (
            "/podcast/synthetic-episode-one.html",
            "/podcast/synthetic-episode-one",
            "/podcast/synthetic-episode-one/",
            "/podcast/s20e06-synthetic-episode-one.html",
            "/podcast/s20e06-synthetic-episode-one",
            "/podcast/s20e06/synthetic-episode-one",
            "/podcast/s20e06",
        )
        for source in legacy_sources:
            with self.subTest(source=source):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, f"{source}?{query}", follow=False)
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], f"{canonical}?{query}")
                    self.assertEqual(response.headers["Cache-Control"], "public, max-age=300")
                followed = self.client.get(f"{source}?{query}", follow=True)
                self.assertEqual(followed.status_code, 200)
                self.assertEqual(followed.redirect_chain, [(f"{canonical}?{query}", 301)])
        self.assertEqual(self.client.post("/podcast/synthetic-episode-one.html").status_code, 405)

        # Slugs with no episode behind them stay real 404s.
        for unknown in (
            "/podcast/no-such-episode.html",
            "/podcast/no-such-episode",
            "/podcast/s99e99-no-such-episode.html",
            "/podcast/s99e99",
        ):
            with self.subTest(unknown=unknown):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, f"{unknown}?{query}", follow=False)
                    self.assertEqual(response.status_code, 404)
                    self.assertNotIn("Location", response.headers)

    def test_latest_middle_and_oldest_emit_exact_seo_and_navigation(self) -> None:
        """Checked against whatever seasons the catalogue actually has.

        The real reviewed corpus happens to have 24 contiguous seasons, with
        12 and 1 as convenient "middle" and "oldest" examples; that exact
        numbering is incidental corpus shape. What matters -- and is checked
        here -- is that the latest, a middle, and the oldest season each emit
        the right canonical/title/adjacency facts derived from the actual
        season list.
        """

        seasons = podcast_seasons()
        latest, middle, oldest = seasons[0], seasons[len(seasons) // 2], seasons[-1]
        other_season_count = len(seasons) - 1

        def _season_path(number: int) -> str:
            return "/podcast" if number == latest.number else f"/podcast/s{number:02d}/"

        scenarios = (
            (
                _season_path(latest.number),
                latest.number,
                "/podcast",
                "DataTalks.Club Podcast — DataTalks.Club",
                None,
                seasons[1].number if len(seasons) > 1 else None,
            ),
            (
                _season_path(middle.number),
                middle.number,
                _season_path(middle.number),
                f"DataTalks.Club Podcast — Season {middle.number} — DataTalks.Club",
                seasons[seasons.index(middle) - 1].number,
                seasons[seasons.index(middle) + 1].number,
            ),
            (
                _season_path(oldest.number),
                oldest.number,
                _season_path(oldest.number),
                f"DataTalks.Club Podcast — Season {oldest.number} — DataTalks.Club",
                seasons[-2].number if len(seasons) > 1 else None,
                None,
            ),
        )
        for path, season, canonical, title, newer, older in scenarios:
            with self.subTest(season=season):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertContains(
                    response,
                    (f'<link rel="canonical" href="https://datatalks.club{canonical}">'),
                    count=1,
                )
                self.assertContains(response, f"<title>{title}</title>", html=True)
                self.assertContains(response, 'aria-label="Podcast seasons"', count=1)
                self.assertContains(response, f'aria-label="Season {season}"', count=1)
                # The page carries its own stylesheet (design system, issue #179), so the
                # attribute also appears inside CSS selectors; only markup markers
                # count.  The eight newest seasons are pills; an older one lives in
                # the "Older" fold, whose summary is marked current as well.
                nav_match = re.search(
                    r'<nav class="podcast-seasons podcast-seasons-top".*?</nav>',
                    response.content.decode(),
                    re.DOTALL,
                )
                assert nav_match is not None
                seasons_nav = nav_match[0]
                in_pills = seasons.index(next(x for x in seasons if x.number == season)) < 8
                self.assertEqual(
                    len(re.findall(r'\saria-current="page"', seasons_nav)),
                    1 if in_pills else 2,
                )
                self.assertEqual(
                    tuple(link["number"] for link in response.context["season_links"]),
                    tuple(existing.number for existing in seasons),
                )
                self.assertEqual(
                    len(
                        {
                            link["path"]
                            for link in response.context["season_links"]
                            if link["number"] != season
                        }
                    ),
                    other_season_count,
                )
                self.assertEqual(
                    response.context["season_links"][0]["path"],
                    "/podcast",
                )
                self.assertNotContains(response, f'"/podcast/s{latest.number:02d}/"')
                self.assertNotContains(response, "Podcast pagination")
                self.assertNotContains(response, "Previous")
                self.assertNotContains(response, "Next")
                self.assertEqual(response.headers["X-Robots-Tag"], "noindex, nofollow")
                self.assertEqual(
                    cache_directives(response),
                    {"max-age=0", "must-revalidate"},
                )

                if newer is None:
                    self.assertNotContains(response, "← Newer season")
                    self.assertNotContains(response, 'rel="prev"')
                else:
                    newer_path = _season_path(newer)
                    self.assertContains(response, "← Newer season", count=1)
                    self.assertContains(response, f'href="{newer_path}" rel="prev"', count=1)
                    self.assertContains(
                        response,
                        f'<link rel="prev" href="https://datatalks.club{newer_path}">',
                        count=1,
                    )

                if older is None:
                    self.assertNotContains(response, "Older season →")
                    self.assertNotContains(response, 'rel="next"')
                else:
                    older_path = f"/podcast/s{older:02d}/"
                    self.assertContains(response, "Older season →", count=1)
                    self.assertContains(response, f'href="{older_path}" rel="next"', count=1)
                    self.assertContains(
                        response,
                        f'<link rel="next" href="https://datatalks.club{older_path}">',
                        count=1,
                    )

    def test_explicit_latest_season_uses_clean_metadata_and_is_not_linked(self) -> None:
        latest_number = podcast_seasons()[0].number
        response = self.client.get(f"/podcast/s{latest_number:02d}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/podcast">',
            count=1,
        )
        self.assertContains(
            response,
            "<title>DataTalks.Club Podcast — DataTalks.Club</title>",
            html=True,
        )
        self.assertNotContains(response, f'"/podcast/s{latest_number:02d}/"')

    def test_higher_season_becomes_clean_default_and_real_adjacency_skips_gaps(self) -> None:
        former_latest_number = podcast_seasons()[0].number
        new_season_number = former_latest_number + 6
        synthetic = {
            **ordered_podcasts()[0],
            "season": new_season_number,
            "episode": 2,
            "published": "2026-08-12",
            "slug": "synthetic-future-season",
            "public_path": f"/podcast/s{new_season_number:02d}/e02-synthetic-future-season",
            "title": "Synthetic future episode",
            "description": "A synthetic ordering fixture.",
            "guest_profiles": (),
        }
        gap_number = former_latest_number + 5
        new_latest_number = synthetic["season"]
        records = (synthetic, *catalogue.podcasts())
        synthetic_seasons = podcast_seasons(records)

        with patch("content.public_views.podcast_seasons", return_value=synthetic_seasons):
            latest = self.client.get("/podcast")
            self.assertEqual(latest.context["season"].number, new_latest_number)
            self.assertContains(latest, "Synthetic future episode")
            self.assertContains(latest, "Older season →", count=1)
            self.assertContains(
                latest, f'href="/podcast/s{former_latest_number:02d}/" rel="next"', count=1
            )
            self.assertNotContains(latest, f"Season {gap_number}")
            self.assertContains(
                latest,
                '<link rel="canonical" href="https://datatalks.club/podcast">',
                count=1,
            )

            former_latest = self.client.get(f"/podcast/s{former_latest_number:02d}/")
            self.assertContains(
                former_latest,
                f'<link rel="canonical" href="https://datatalks.club/podcast/s{former_latest_number:02d}/">',
                count=1,
            )
            self.assertContains(former_latest, "← Newer season", count=1)
            self.assertContains(former_latest, 'href="/podcast" rel="prev"', count=1)
            self.assertContains(
                former_latest,
                '<link rel="prev" href="https://datatalks.club/podcast">',
                count=1,
            )
            absent = self.client.get(f"/podcast/s{gap_number:02d}/")
            self.assertEqual(absent.status_code, 404)
            self.assertIn("no-store", cache_directives(absent))

        with patch("core.views.ordered_podcasts", return_value=ordered_podcasts(records)):
            homepage = self.client.get("/")
        self.assertContains(homepage, "Synthetic future episode")
        self.assertContains(
            homepage,
            f'href="/podcast/s{new_season_number:02d}/e02-synthetic-future-season"',
            count=1,
        )

    def test_season_queries_are_inert_the_season_lives_in_the_path(self) -> None:
        """``?season=`` selects nothing and is never an error: the path names the season."""

        latest = self.client.get("/podcast").content.decode()
        for query in (
            "season=",
            "season=0",
            "season=+1",
            "season=-1",
            "season=01",
            "season=1.0",
            "season=1&season=2",
            "season=%32",
            "season=%D9%A2",
            "season=9999999999",
            "season=2&season=3",
        ):
            with self.subTest(query=query):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, "/podcast", QUERY_STRING=query)
                    self.assertEqual(response.status_code, 200)
                    if method == "GET":
                        self.assertEqual(response.content.decode(), latest)
                        self.assertIn(
                            '<link rel="canonical" href="https://datatalks.club/podcast">',
                            latest,
                        )

    def test_campaign_tags_ride_along_without_changing_the_season(self) -> None:
        """A tagged podcast link selects no season and is not an error (issue #174 follow-up)."""

        latest = self.client.get("/podcast").content.decode()
        for query in (
            "utm_source=newsletter&utm_medium=email",
            "fbclid=IwAR0synthetic",
            "Season=2",
            "other=2",
            "season=1&",
        ):
            with self.subTest(query=query):
                response = self.client.generic("GET", "/podcast", QUERY_STRING=query)
                self.assertEqual(response.status_code, 200)
                body = response.content.decode()
                self.assertNotIn(query, body)
                self.assertIn('<link rel="canonical" href="https://datatalks.club/podcast', body)
                if not query.startswith("season="):
                    self.assertEqual(body, latest)

    def test_normalized_absent_seasons_are_404_no_store_without_fallback(self) -> None:
        present = {existing.number for existing in podcast_seasons()}
        absent_season = next(candidate for candidate in range(2, 1000) if candidate not in present)
        for season in (absent_season, 999_999_999):
            with self.subTest(season=season):
                for method in ("GET", "HEAD"):
                    response = self.client.generic(method, f"/podcast/s{season:02d}/")
                    self.assertEqual(response.status_code, 404)
                    if season < 10_000:
                        # Only a season the path pattern admits reaches the view.
                        self.assertEqual(
                            cache_directives(response),
                            {"no-store", "max-age=0"},
                        )
                    body = response.content.decode()
                    self.assertNotIn(f"/podcast/s/{season}", body)
                    self.assertNotIn('rel="canonical"', body)
                    self.assertNotIn('rel="prev"', body)
                    self.assertNotIn('rel="next"', body)
                    self.assertNotIn("data-podcast-episode", body)

    def test_aliases_preserve_valid_and_invalid_raw_queries_in_one_hop(self) -> None:
        for alias in ("/podcast.html", "/podcast/"):
            for query in ("season=12", "season=%32&other=1", "page=2"):
                with self.subTest(alias=alias, query=query):
                    response = self.client.generic(
                        "GET",
                        alias,
                        QUERY_STRING=query,
                        follow=False,
                    )
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], f"/podcast?{query}")

    def test_catalogue_renders_episode_numbers_descriptions_and_guests_without_dates(
        self,
    ) -> None:
        seasons = podcast_seasons()
        latest_season, oldest_season = seasons[0], seasons[-1]
        latest_episode = latest_season.episodes[0]
        latest = self.client.get("/podcast")
        # On the timeline the season is the heading and the rail carries the number.
        self.assertContains(latest, f"Season {latest_season.number}")
        self.assertContains(latest, f'aria-label="Episode {latest_episode["episode"]}"')

        oldest_path = f"/podcast/s{oldest_season.number:02d}/"
        oldest = self.client.get(oldest_path)
        episode = oldest_season.episodes[0]
        self.assertContains(oldest, str(conditional_escape(episode["title"])))
        if not episode.get("published"):
            self.assertNotContains(oldest, "datetime=")
        for guest in episode["guest_profiles"]:
            if guest["public_path"]:
                self.assertContains(oldest, f'href="{guest["public_path"]}"')
        special_title = next(item for item in catalogue.podcasts() if "&" in item["title"])
        season_path = podcast_season_path(special_title["season"], latest=latest_season.number)
        escaped_title = str(conditional_escape(special_title["title"]))
        self.assertNotEqual(escaped_title, special_title["title"])
        self.assertContains(self.client.get(season_path), escaped_title)

    def test_design_system_pages_carry_one_inline_stylesheet_and_no_legacy_css(self) -> None:
        """Mockup 6d (issue #179) rebuilt both surfaces on the shared design system."""

        episode = ordered_podcasts()[0]
        other_season = podcast_seasons()[-1].number
        for path in ("/podcast", f"/podcast/s{other_season:02d}/", episode["public_path"]):
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertIn("<style>", body)
                self.assertTrue(links_the_design_system(body))
                self.assertEqual(foreign_stylesheets(body), [])
                self.assertTrue(links_the_design_system(body))
                for retired in (
                    "/static/courses.css",
                    "/static/core/site_shell.css",
                    "/static/core/accessibility.css",
                    "tailwindcss",
                    "fontawesome",
                ):
                    self.assertNotIn(retired, body)
                for leak in ("{#", "#}", "{%", "%}", "{{", "}}"):
                    self.assertNotIn(leak, body)

    def test_index_rows_are_timeline_cards_on_the_event_rail(self) -> None:
        season = next(
            season
            for season in podcast_seasons()
            if any(episode["published"] for episode in season.episodes)
        )
        body = self.client.get(f"/podcast/s{season.number:02d}/").content.decode()

        # One /events-style timeline; every episode is one dated rail entry
        # holding one card, with no row-list or play disc.
        self.assertEqual(body.count('class="event-timeline"'), 1)
        self.assertEqual(body.count('class="event-day"'), len(season.episodes))
        self.assertEqual(body.count("data-podcast-episode"), len(season.episodes))
        self.assertNotIn('class="row-list"', body)
        self.assertNotIn('class="play-disc"', body)
        # The card opens with its title; the rail already carries the number.
        self.assertNotIn(f"podcast · season {season.number}", body)
        # The catalogue has no duration and no global episode number; the design's
        # "58 min" and "#214" therefore have no stand-in on the page.
        self.assertNotIn(" min<", body)
        self.assertNotIn("#214", body)

    def test_episode_page_plays_and_lists_only_real_destinations(self) -> None:
        episode = _episode(AI_PRODUCTION_SLUG)
        response = self.client.get(episode["public_path"])

        # Season and episode are the quiet fact line under the title, not a
        # boxed pill above it (no eyebrows).
        self.assertNotContains(response, 'class="status-pill status-pill-mint"')
        self.assertContains(response, '<p class="mono-note episode-facts">')
        self.assertContains(response, f"Episode {episode['episode']}")
        self.assertContains(response, 'id="episode-player"')
        self.assertContains(response, f'href="{episode["links"]["youtube"]}"')
        # The player fills the artwork's visual slot, so a video-present episode
        # renders no separate artwork image alongside it.
        self.assertNotContains(response, f'src="{episode["image_path"]}"')
        for platform, label in (
            ("apple", "Apple Podcasts"),
            ("spotify", "Spotify"),
            ("youtube", "YouTube"),
        ):
            self.assertContains(response, f'href="{episode["links"][platform]}"')
            self.assertContains(response, label)
        self.assertNotContains(
            response,
            f'href="{episode["links"]["spotify_for_creators"]}"',
        )
        self.assertNotContains(response, "Spotify for Creators")
        for guest in episode["guest_profiles"]:
            self.assertContains(response, escape(guest["name"]))
            self.assertContains(response, f'href="{guest["public_path"]}"')
        # The transcript is its own page, linked from the episode.
        self.assertContains(response, f'href="{episode["public_path"]}/transcript"')
        transcript = self.client.get(episode["public_path"] + "/transcript")
        self.assertContains(transcript, 'id="transcript-heading"')
        self.assertEqual(
            transcript.content.decode().count('class="transcript-turn"'),
            sum(1 for entry in episode["transcript"] if not entry.get("header")),
        )
        # Transcript provenance stays out of the reader's pages.
        self.assertNotContains(response, episode["transcript_provenance"]["source_url"])
        self.assertNotContains(transcript, episode["transcript_provenance"]["source_url"])

    def test_episode_without_a_transcript_renders_without_the_section(self) -> None:
        silent = next(item for item in catalogue.podcasts() if not item.get("has_transcript"))
        response = self.client.get(silent["public_path"])

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, escape(silent["title"]))
        self.assertNotContains(response, f'href="{silent["public_path"]}/transcript"')
        self.assertEqual(self.client.get(silent["public_path"] + "/transcript").status_code, 404)

    def test_the_transcript_is_its_own_page_with_the_player_and_search(self) -> None:
        episode = _episode(AI_PRODUCTION_SLUG)
        path = episode["public_path"] + "/transcript"
        response = self.client.get(path)
        body = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "max-age=0")
        self.assertContains(response, f'<link rel="canonical" href="https://datatalks.club{path}">')
        self.assertNotContains(response, "noindex")
        self.assertContains(response, '<h1 id="transcript-heading">Transcript</h1>')
        # The trail ends at the episode the transcript belongs to.
        self.assertContains(response, f'href="{episode["public_path"]}"')
        # The episode's own player, so every time plays from there.
        self.assertContains(response, 'id="episode-player"')
        self.assertContains(response, "data-transcript-search")
        self.assertContains(response, f'href="{episode["public_path"]}/transcript.txt"')
        # The page scrolls as a page: no fold, no card around the transcript.
        page = body.split("</head>", 1)[1]
        self.assertNotIn("faq-fold", page)
        self.assertNotIn("panel-outlined", page)
        ld = re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', body, re.S)
        assert ld is not None
        graph = json.loads(ld[1])["@graph"]
        crumbs = next(item for item in graph if item["@type"] == "BreadcrumbList")
        self.assertEqual(crumbs["itemListElement"][-1]["item"], "https://datatalks.club" + path)

    def test_other_spellings_of_the_transcript_page_redirect_to_it(self) -> None:
        episode = _episode(AI_PRODUCTION_SLUG)
        canonical = episode["public_path"] + "/transcript"
        short = f"/podcast/s{episode['season']:02d}/e{episode['episode']:02d}/transcript"
        for spelling in (short, canonical + "/", short.replace("/transcript", "-wrong/transcript")):
            with self.subTest(spelling=spelling):
                response = self.client.get(spelling)
                self.assertEqual(response.status_code, 301)
                self.assertTrue(response["Location"].endswith(canonical))

    def test_an_ampersand_in_an_episode_title_is_escaped_on_the_page(self) -> None:
        episode = next(item for item in catalogue.podcasts() if "&" in item["title"])
        self.assertNotEqual(escape(episode["title"]), episode["title"])
        response = self.client.get(episode["public_path"])

        self.assertContains(response, f'<h1 id="episode-heading">{escape(episode["title"])}</h1>')

    def test_an_apostrophe_in_a_guest_name_is_escaped_on_the_page(self) -> None:
        episode = _episode(AI_PRODUCTION_SLUG)
        guest = next(item for item in episode["guest_profiles"] if "'" in item["name"])
        self.assertNotEqual(escape(guest["name"]), guest["name"])
        response = self.client.get(episode["public_path"])

        self.assertContains(response, escape(guest["name"]))

    def test_homepage_uses_the_same_latest_episode(self) -> None:
        latest = ordered_podcasts()[0]
        amp = next(
            episode
            for episode in ordered_podcasts()
            if "&" in episode["title"] and episode["public_path"] != latest["public_path"]
        )
        response = self.client.get("/")
        self.assertContains(response, escape(latest["title"]))
        self.assertContains(response, f'href="{latest["public_path"]}"', count=1)
        self.assertNotEqual(escape(amp["title"]), amp["title"])
        self.assertNotContains(response, escape(amp["title"]))

    def test_homepage_escapes_an_ampersand_in_the_latest_episode_title(self) -> None:
        amp = next(episode for episode in ordered_podcasts() if "&" in episode["title"])
        rest = tuple(
            episode
            for episode in ordered_podcasts()
            if episode["public_path"] != amp["public_path"]
        )
        self.assertNotEqual(escape(amp["title"]), amp["title"])
        with patch("core.views.ordered_podcasts", return_value=(amp, *rest)):
            response = self.client.get("/")
        self.assertContains(
            response,
            f'<h3><a href="{amp["public_path"]}" title="{escape(amp["title"])}">'
            f"{escape(amp['title'])}</a></h3>",
        )

    def test_get_head_post_and_credential_cache_boundaries(self) -> None:
        season = podcast_seasons()[-1].number
        csrf_client = Client(enforce_csrf_checks=True)
        get_response = csrf_client.get(f"/podcast/s{season:02d}/")
        head_response = csrf_client.head(f"/podcast/s{season:02d}/")
        self.assertEqual(get_response.status_code, 200)
        self.assertEqual(head_response.status_code, 200)
        self.assertEqual(head_response.content, b"")
        self.assertEqual(
            head_response.headers["Cache-Control"],
            get_response.headers["Cache-Control"],
        )
        self.assertEqual(
            head_response.context["canonical_url"],
            f"https://datatalks.club/podcast/s{season:02d}/",
        )

        with patch(
            "content.public_views.podcast_seasons",
            side_effect=AssertionError("POST reached catalogue work"),
        ):
            post_response = csrf_client.post(f"/podcast/s{season:02d}/")
        self.assertEqual(post_response.status_code, 405)
        self.assertEqual(post_response.headers["Allow"], "GET, HEAD")
        self.assertEqual(
            cache_directives(post_response),
            {"no-store", "max-age=0"},
        )

        credentialed = self.client.get(
            f"/podcast/s{season:02d}/",
            HTTP_AUTHORIZATION="Bearer synthetic-not-a-secret",
        )
        self.assertEqual(credentialed.status_code, 200)
        self.assertIn("private", cache_directives(credentialed))
        self.assertIn("no-store", cache_directives(credentialed))

    def test_podcast_sitemap_is_the_hub_plus_every_detail(self) -> None:
        # ... and the transcript page of every episode that has one (intake a76a3764).
        response = self.client.get("/sitemaps/podcast.xml")
        self.assertEqual(response.status_code, 200)
        document = ElementTree.fromstring(response.content)
        locations = [node.text or "" for node in document.findall("s:url/s:loc", SITEMAP_NAMESPACE)]
        expected = {
            "https://datatalks.club/podcast",
            *(
                f"https://datatalks.club{episode['public_path']}"
                for episode in catalogue.podcasts()
            ),
            *(
                f"https://datatalks.club{str(episode['public_path']).rstrip('/')}/transcript"
                for episode in catalogue.podcasts()
                if episode.get("has_transcript")
            ),
        }
        self.assertEqual(set(locations), expected)
        self.assertFalse(any("?" in location for location in locations))
        self.assertFalse(any(location.endswith("/podcast.html") for location in locations))
