"""The off-site picture rendered on demand (``content.speaker_pictures``)."""

from __future__ import annotations

import json
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import requests
from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase, override_settings

from content import catalogue, podcast_hub
from content.event_content import event_groups
from content.models import PodcastEpisodePicture
from content.speaker_pictures import (
    EPISODE_TEMPLATE,
    EPISODE_VARIANTS,
    VARIANTS,
    EpisodeSpec,
    PictureSpec,
    episode_spec,
    event_spec,
    poster_headline,
    render,
)
from core.banner_generator import BannerGeneratorError, render_png

PNG = b"\x89PNG\r\n\x1a\n" + b"rendered"
SLUG = "synthetic-episode-one"


def _any_event() -> dict:
    groups = event_groups()
    return next(event for event in (*groups.upcoming, *groups.recent) if event["speakers"])


class _Response:
    def __init__(self, status: int, content: bytes) -> None:
        self.status_code = status
        self.content = content


@override_settings(
    BANNER_GENERATOR_URL="https://renderer.invalid/",
    BANNER_GENERATOR_TOKEN="secret-token",
    BANNER_GENERATOR_TIMEOUT_SECONDS=5,
)
class RendererClientTests(SimpleTestCase):
    def test_a_render_posts_the_template_canvas_and_fields_with_the_token(self) -> None:
        with patch("core.banner_generator.requests.post", return_value=_Response(200, PNG)) as post:
            body = render_png(
                "dtc-event-speaker", {"title": "T"}, width=1000, height=1000, size="luma"
            )
        self.assertEqual(body, PNG)
        kwargs = post.call_args.kwargs
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(
            kwargs["json"],
            {
                "template": "dtc-event-speaker",
                "format": "png",
                "width": 1000,
                "height": 1000,
                "size": "luma",
                "data": {"title": "T"},
            },
        )

    def test_failures_are_named_and_never_carry_the_token(self) -> None:
        cases = [
            (requests.Timeout("slow"), "renderer_timeout"),
            (requests.ConnectionError("down"), "renderer_unreachable"),
            (_Response(502, b"bad"), "renderer_error"),
            (_Response(200, b"<html>"), "renderer_error"),
        ]
        for outcome, code in cases:
            kwargs: dict[str, Any] = (
                {"side_effect": outcome}
                if isinstance(outcome, Exception)
                else {"return_value": outcome}
            )
            with self.subTest(code=code), patch("core.banner_generator.requests.post", **kwargs):
                with self.assertRaises(BannerGeneratorError) as raised:
                    render_png("t", {}, width=10, height=10)
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("secret-token", str(raised.exception))

    @override_settings(BANNER_GENERATOR_URL="")
    def test_an_unconfigured_renderer_is_refused_before_any_call(self) -> None:
        with patch("core.banner_generator.requests.post") as post:
            with self.assertRaises(BannerGeneratorError) as raised:
                render_png("t", {}, width=10, height=10)
        self.assertEqual(raised.exception.code, "renderer_not_configured")
        post.assert_not_called()


class SpecTests(TestCase):
    def test_an_event_spec_comes_from_the_record_the_html_tile_reads(self) -> None:
        event = _any_event()
        spec = event_spec(event)
        square = spec.data(VARIANTS["card"])
        wide = spec.data(VARIANTS["social"])
        self.assertEqual(square["title"], event["title"])
        self.assertEqual(square["kind"], event["art_kind"])
        self.assertEqual(square["date_label"], event["display_art_date"])
        self.assertEqual(wide["time_label"], event["display_clock"])
        names = [speaker["name"] for speaker in json.loads(square["speakers"])]
        self.assertEqual(names, [speaker["name"] for speaker in event["speakers"]])

    def test_an_episode_is_drawn_by_its_own_dateless_template(self) -> None:
        record = catalogue.podcast(SLUG)
        assert record is not None
        spec = episode_spec(record)
        self.assertIsInstance(spec, EpisodeSpec)
        self.assertEqual(spec.template, EPISODE_TEMPLATE)
        self.assertEqual(spec.title, record["title"])
        series = f"DataTalks.Club · S{record['season']} E{record['episode']}"
        # No canvas of an episode carries a date or a time: the spec has none to
        # send, so the dated live event that recorded it can never leak in.
        for name in EPISODE_VARIANTS:
            fields = spec.data(EPISODE_VARIANTS[name])
            with self.subTest(variant=name):
                self.assertNotIn("date_label", fields)
                self.assertNotIn("time_label", fields)
                self.assertEqual(fields["series"], series)
        # The guests are the episode's own, exactly as its card names them.
        item = podcast_hub.hub_episode(dict(record))
        self.assertEqual(
            [speaker["name"] for speaker in json.loads(spec.data(VARIANTS["card"])["speakers"])],
            [guest.name for guest in item.people],
        )

    def test_an_event_keeps_its_dated_template_and_cannot_take_the_episode_cover(self) -> None:
        event = _any_event()
        spec = event_spec(event)
        self.assertEqual(spec.template, "dtc-event-speaker")
        self.assertEqual(set(spec.variants), {"card", "poster", "social"})
        with patch("content.speaker_pictures.render_png", return_value=PNG) as fake:
            render(spec, ["card"])
        self.assertEqual(fake.call_args.args[0], "dtc-event-speaker")
        with self.assertRaises(ValueError):
            render(spec, ["spotify"])
        fake.assert_called_once()

    def test_a_long_title_sends_the_headline_the_tile_prints_on_card_and_social(self) -> None:
        title = "Production AI Agents for Generative Media: Live Q&A with Mikhail Rozhkov"
        spec = PictureSpec(kind="webinar", title=title, speakers=())
        self.assertEqual(
            spec.data(VARIANTS["card"])["headline"], "Production AI Agents for Generative Media"
        )
        self.assertEqual(
            spec.data(VARIANTS["social"])["headline"], "Production AI Agents for Generative Media"
        )
        self.assertEqual(spec.data(VARIANTS["poster"])["headline"], title)

    def test_poster_preserves_distinguishing_titles_for_series_events(self) -> None:
        cases = [
            "Production AI Agents for Generative Media: Live Q&A with Mikhail Rozhkov",
            "Production AI Agents for Generative Media: Pre-Course Live Q&A",
            (
                "Building an AI Platform: Memory, Tools, Guardrails, Observability"
                " & Shipping a Production Agent"
            ),
            "Building an AI Platform: SDK Design, Model Routing, Vector Search & Evals",
            "Production AI Agents for Generative Media: Live Q&A",
            "Answers you can question: Building a verifiable AI analytics agent",
        ]
        for title in cases:
            with self.subTest(title=title):
                spec = PictureSpec(kind="webinar", title=title, speakers=())
                self.assertEqual(spec.data(VARIANTS["poster"])["headline"], title)

    def test_poster_favors_differentiating_topic_when_colon_series_exceeds_fit_limit(self) -> None:
        long_series = (
            "Production AI Agents for Generative Media Series: "
            "Memory, Tools, Guardrails, Observability & Shipping a Production Agent"
        )
        self.assertEqual(
            poster_headline(long_series),
            "Memory, Tools, Guardrails, Observability & Shipping a Production Agent",
        )
        very_long_nested = (
            "Production AI Agents for Generative Media Series: "
            "Memory, Tools, Guardrails, Observability: "
            "Deep Dive Into Shipping a Production Agent Safely at Scale in 2026"
        )
        self.assertEqual(
            poster_headline(very_long_nested),
            "Memory, Tools, Guardrails, Observability",
        )

    def test_render_draws_each_variant_on_its_own_canvas(self) -> None:
        spec = PictureSpec(kind="podcast", title="T", speakers=())
        with patch("content.speaker_pictures.render_png", return_value=PNG) as fake:
            pictures = render(spec, ["card", "social"])
        self.assertEqual(pictures, {"card": PNG, "social": PNG})
        canvases = sorted(
            (call.kwargs["width"], call.kwargs["height"]) for call in fake.call_args_list
        )
        self.assertEqual(canvases, [(1000, 1000), (1200, 630)])
        with self.assertRaises(ValueError):
            render(spec, ["banner"])

    def test_the_episode_cover_is_rendered_at_its_own_size_by_the_episode_template(self) -> None:
        record = catalogue.podcast(SLUG)
        assert record is not None
        spec = episode_spec(record)
        cover = EPISODE_VARIANTS["spotify"]
        self.assertEqual((cover.width, cover.height), (1400, 1400))
        with patch("content.speaker_pictures.render_png", return_value=PNG) as fake:
            pictures = render(spec, ["spotify"])
        self.assertEqual(pictures, {"spotify": PNG})
        template, fields = fake.call_args.args
        self.assertEqual(template, EPISODE_TEMPLATE)
        self.assertNotIn("date_label", fields)
        self.assertNotIn("time_label", fields)
        # Drawn at 1400 x 1400 by the renderer, never a 1000 card resized.
        self.assertEqual(
            (fake.call_args.kwargs["width"], fake.call_args.kwargs["height"]), (1400, 1400)
        )


class CommandTests(TestCase):
    def _run(self, *args: str) -> list[dict]:
        out = StringIO()
        with patch("content.speaker_pictures.render_png", return_value=PNG):
            call_command("render_speaker_pictures", *args, stdout=out)
        return json.loads(out.getvalue())

    def test_an_episode_is_rendered_to_files_and_stored_for_its_routes(self) -> None:
        with TemporaryDirectory() as tmp:
            report = self._run("episode", SLUG, "--output-dir", tmp, "--store")
            files = sorted(path.name for path in Path(tmp).iterdir())
        self.assertEqual(files, [f"{SLUG}-{name}.png" for name in sorted(VARIANTS)])
        self.assertEqual(report[0]["stored"], sorted(VARIANTS))
        stored = PodcastEpisodePicture.objects.filter(episode_slug=SLUG)
        self.assertEqual(sorted(stored.values_list("variant", flat=True)), sorted(VARIANTS))
        self.assertEqual(bytes(stored.get(variant="social").image), PNG)

    def test_an_event_card_is_stored_through_the_banner_service(self) -> None:
        event = _any_event()
        with patch("events.admin_services.upload_event_banner") as upload:
            report = self._run("event", str(event["public_id"]), "--variants", "card", "--store")
        self.assertEqual(report[0]["stored"], ["card"])
        self.assertEqual(upload.call_args.kwargs["event_id"], event["identity_id"])

    def test_an_episode_cover_is_written_on_request_and_never_stored(self) -> None:
        with TemporaryDirectory() as tmp:
            report = self._run(
                "episode", SLUG, "--variants", "spotify", "--output-dir", tmp, "--store"
            )
            self.assertEqual(
                sorted(path.name for path in Path(tmp).iterdir()), [f"{SLUG}-spotify.png"]
            )
        self.assertEqual(report[0]["stored"], [])  # the public routes keep card, poster, social
        self.assertFalse(PodcastEpisodePicture.objects.exists())

    def test_an_event_is_refused_the_episode_cover(self) -> None:
        event = _any_event()
        with self.assertRaises(CommandError):
            self._run("event", str(event["public_id"]), "--variants", "spotify")

    def test_without_store_nothing_is_written(self) -> None:
        self._run("episode", SLUG)
        self.assertFalse(PodcastEpisodePicture.objects.exists())

    def test_unknown_targets_and_variants_are_refused(self) -> None:
        for args in (
            ("episode", "no-such-episode"),
            ("event", "999999"),
            ("event", "--variants", "x"),
            ("event", "471", "--variants", "spotify"),
        ):
            with self.subTest(args=args), self.assertRaises(CommandError):
                self._run(*args)

    def test_a_renderer_failure_is_reported_and_fails_the_command(self) -> None:
        out = StringIO()
        error = BannerGeneratorError("renderer_unreachable", "down")
        with patch("content.speaker_pictures.render_png", side_effect=error):
            with self.assertRaises(CommandError):
                call_command("render_speaker_pictures", "episode", SLUG, stdout=out)
        self.assertEqual(json.loads(out.getvalue())[0]["error"], "renderer_unreachable")
