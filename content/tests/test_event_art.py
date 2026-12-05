"""The speaker tile drawn in HTML (``public/_event_art.html``) and its title rules."""

from __future__ import annotations

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase

from content.templatetags.event_art import art_headline, art_title_size


class ArtHeadlineTests(SimpleTestCase):
    """The tile prints the headline the off-site picture prints."""

    def test_a_short_title_is_kept_whole(self) -> None:
        self.assertEqual(art_headline("Database CI/CD"), "Database CI/CD")

    def test_a_long_title_with_a_colon_keeps_its_main_part(self) -> None:
        title = "Production AI Agents for Generative Media: Live Q&A with Mikhail Rozhkov"
        self.assertEqual(art_headline(title), "Production AI Agents for Generative Media")

    def test_a_series_episode_keeps_the_series_and_the_topic(self) -> None:
        title = (
            "Hireable With AI #3: AI Engineering for Experienced Developers: "
            "How to Build Apps on Top of LLMs"
        )
        self.assertEqual(
            art_headline(title), "Hireable With AI #3: AI Engineering for Experienced Developers"
        )

    def test_a_thin_main_part_keeps_the_whole_title(self) -> None:
        title = "AMA: " + "a long question about data engineering careers and the job market"
        self.assertEqual(art_headline(title), title)

    def test_the_size_step_follows_the_length(self) -> None:
        self.assertEqual(art_title_size("Database CI/CD"), "s")
        self.assertEqual(art_title_size("Building Reliable Data Pipelines with AI Agents"), "m")
        self.assertEqual(art_title_size("x" * 65), "l")


class TileRenderTests(TestCase):
    def _people(self, *names: str) -> list[dict[str, object]]:
        return [{"name": name, "public_path": ""} for name in names]

    def test_an_episode_tile_draws_without_an_event_record(self) -> None:
        html = render_to_string(
            "public/_event_art.html",
            {
                "kind": "podcast",
                "pill": "podcast",
                "people": self._people("Ian Vanagas"),
                "title": "The Real Cost of a Useful AI Feature",
            },
        )
        self.assertIn('class="event-art event-art-tile event-art-podcast" aria-hidden="true"', html)
        self.assertIn('<span class="event-art-pill">podcast</span>', html)
        self.assertIn(">Ian Vanagas</b>", html)
        self.assertIn('event-art-title-s">The Real Cost of a Useful AI Feature</p>', html)
        self.assertNotIn("event-art-when", html)
        self.assertNotIn("<time", html)

    def test_an_event_tile_carries_the_date_as_decorative_text(self) -> None:
        event = {
            "art_kind": "webinar",
            "type": "webinar",
            "speakers": self._people("Alexey Grigorev", "Mikhail Rozhkov"),
            "display_art_date": "Wed 9 Dec 2026",
            "display_clock": "17:00 CET",
            "starts_at": "2026-12-09T16:00:00+00:00",
        }
        html = render_to_string(
            "public/_event_art.html",
            {"event": event, "title": "Production AI Agents: Live Q&A", "tile_class": "thumb"},
        )
        self.assertIn('class="thumb event-art event-art-tile event-art-webinar"', html)
        self.assertIn("event-art-faces event-art-n2", html)
        self.assertIn("<b>Wed 9 Dec 2026</b>", html)
        # The card's own dateline is the one <time>; the tile copy is hidden text.
        self.assertNotIn("<time", html)

    def test_the_untitled_art_keeps_its_time_element(self) -> None:
        event = {
            "art_kind": "podcast",
            "type": "podcast",
            "speakers": self._people("Harish Shenoy"),
            "display_art_date": "Thu 10 Dec 2026",
            "display_clock": "17:00 CET",
            "starts_at": "2026-12-10T16:00:00+00:00",
        }
        html = render_to_string("public/_event_art.html", {"event": event})
        self.assertIn('<div class="event-art event-art-podcast">', html)
        self.assertIn('<time datetime="2026-12-10T16:00:00+00:00">', html)
        self.assertNotIn("event-art-title", html)
