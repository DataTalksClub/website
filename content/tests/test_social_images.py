"""In-app social cards (``content.social_images``): drawing, lazy storage, routes, og tags."""

from __future__ import annotations

import dataclasses
import io
import re
import statistics
import time
from collections.abc import Callable
from io import StringIO
from typing import Any
from unittest.mock import patch

from community_base.events.models import Event
from django.contrib.admin.sites import AdminSite
from django.core.management import CommandError, call_command
from django.test import RequestFactory, SimpleTestCase, TestCase
from PIL import Image

from content import catalogue
from content.admin import SocialImageAdmin, regenerate_selected
from content.event_content import event_groups
from content.models import SocialImage
from content.social_images import cards, render, subjects
from content.social_images.cards import CardPerson, SocialCard
from content.social_images.store import get_or_render
from core import page_cache
from courses.models import Course
from events.identity import canonical_detail_path
from events.queries import _cached_published_records
from test_support.course_catalog import make_cohort
from test_support.reference_data import load_reviewed_reference_data

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
ORIGIN = "https://datatalks.club"


def _portrait(color: tuple[int, int, int] = (90, 98, 196)) -> bytes:
    image = Image.new("RGB", (600, 520), color)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)
    return out.getvalue()


def _card(**overrides: Any) -> SocialCard:
    card = SocialCard(
        kind="webinar",
        chip="webinar",
        title="Production AI Agents for Generative Media",
        people=(CardPerson("Ada Lovelace", "a" * 64, _portrait),),
        date_line="Thu 18 Dec 2026 · 17:00 CET",
    )
    return dataclasses.replace(card, **overrides)


def _loader(color: tuple[int, int, int]) -> Callable[[], bytes]:
    return lambda: _portrait(color)


def _size(png: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(png)) as image:
        return image.size


class CardDigestTests(SimpleTestCase):
    def test_the_digest_is_stable_and_names_every_drawn_input(self) -> None:
        base = _card()
        self.assertEqual(base.digest(), _card().digest())
        self.assertRegex(base.digest(), r"^[0-9a-f]{20}$")
        changed = {
            "title": _card(title="Production AI Agents, revised"),
            "date": _card(date_line="Fri 19 Dec 2026 · 17:00 CET"),
            "speaker": _card(people=(CardPerson("Grace Hopper", "a" * 64),)),
            "photo": _card(people=(CardPerson("Ada Lovelace", "b" * 64),)),
            "kind": _card(kind="workshop"),
            "chip": _card(chip="workshop"),
            "photos_only": dataclasses.replace(_card(), photos_only=True),
        }
        for name, card in changed.items():
            with self.subTest(changed=name):
                self.assertNotEqual(card.digest(), base.digest())

    def test_the_template_version_is_part_of_the_digest(self) -> None:
        before = _card().digest()
        with patch.object(cards, "TEMPLATE_VERSION", "test-next"):
            self.assertNotEqual(_card().digest(), before)

    def test_the_photo_loader_is_not_an_input(self) -> None:
        self.assertEqual(
            _card(people=(CardPerson("Ada Lovelace", "a" * 64, lambda: b"other"),)).digest(),
            _card().digest(),
        )

    def test_names_line_follows_the_event_art(self) -> None:
        people = tuple(CardPerson(name) for name in ("A One", "B Two", "C Three", "D Four"))
        self.assertEqual(_card(people=people[:1]).names_line, "A One")
        self.assertEqual(_card(people=people[:3]).names_line, "A One, B Two & C Three")
        self.assertEqual(_card(people=people).names_line, "4 speakers")


class RenderTests(SimpleTestCase):
    def test_a_card_is_a_1200_by_630_png(self) -> None:
        for count in range(0, 6):
            people = tuple(
                CardPerson(f"Person {index}", str(index), _loader((index * 40, 80, 120)))
                if index % 2
                else CardPerson(f"Person {index}")
                for index in range(count)
            )
            with self.subTest(people=count):
                rendered = render.render_png(_card(people=people))
                self.assertTrue(rendered.png.startswith(PNG_SIGNATURE))
                self.assertEqual(_size(rendered.png), (1200, 630))

    def test_markup_in_a_title_is_escaped_text_not_svg(self) -> None:
        card = _card(title='Agents <script> & "quotes" </text></svg>', chip="A&B")
        svg = render.render_svg(card)
        self.assertIn("Agents &lt;script&gt; &amp;", svg)
        self.assertNotIn("<script>", svg)
        self.assertEqual(_size(render.render_png(card).png), (1200, 630))

    def test_the_svg_uses_only_bundled_fonts_and_no_external_reference(self) -> None:
        svg = render.render_svg(_card())
        self.assertNotRegex(svg, r'href="(?!data:|#)')
        self.assertIn("Quicksand", svg)
        for path in render.FONT_FILES:
            self.assertTrue(path.endswith(".ttf"))

    def test_a_long_title_is_wrapped_inside_the_column(self) -> None:
        context = render.layout(_card(title="Building " + "very long words " * 20 + "the end"))
        lines = context["title"]["lines"]
        self.assertLessEqual(len(lines), render.TITLE_MAX_LINES)
        self.assertTrue(lines[-1]["text"].endswith("…"))
        for line in lines:
            self.assertLessEqual(
                render.text_width(line["text"], context["title"]["size"]), render.COLUMN_W
            )
        # The title never runs into the names block below it.
        last_title = lines[-1]["y"]
        first_name = context["names"]["lines"][0]["y"]
        self.assertLess(last_title, first_name - render.NAMES_FONT)

    def test_a_short_title_takes_the_largest_size(self) -> None:
        self.assertEqual(render.layout(_card(title="Short"))["title"]["size"], 72)

    def test_an_unreadable_photo_falls_back_to_initials(self) -> None:
        card = _card(people=(CardPerson("Ada Lovelace", "x", lambda: b"not an image"),))
        svg = render.render_svg(card)
        self.assertIn(">AL</text>", svg)

    def test_render_time_benchmark(self) -> None:
        """The render budget: under ~100 ms a card on a production-class host.

        CI runners are slower and shared, so the assertion is a regression
        guard (a nested <image> SVG or resvg-py's max-compression encoder each
        roughly tripled it), not the target itself.
        """

        people = (
            CardPerson("Ada Lovelace", "a", _portrait),
            CardPerson("Grace Hopper", "b", _loader((40, 120, 60))),
        )
        samples = {
            "one speaker": _card(),
            "two speakers": _card(people=people),
            "page card": SocialCard(kind="webinar", chip="Free courses", title="Free courses"),
        }
        for name, card in samples.items():
            render.render_png(card)  # warm the font and mask caches
            timings = []
            for _ in range(5):
                started = time.perf_counter()
                render.render_png(card)
                timings.append((time.perf_counter() - started) * 1000)
            with self.subTest(card=name):
                self.assertLess(statistics.median(timings), 400, f"{name}: {timings}")


class _ReferenceData(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        load_reviewed_reference_data()

    def setUp(self) -> None:
        page_cache.reset_page_cache_state()
        _cached_published_records.cache_clear()
        self.addCleanup(_cached_published_records.cache_clear)

    def _event(self) -> dict:
        groups = event_groups()
        return next(item for item in (*groups.upcoming, *groups.recent) if item["speakers"])

    def _og_image(self, path: str) -> str:
        body = self.client.get(path).content.decode()
        match = re.search(r'<meta property="og:image" content="([^"]+)">', body)
        self.assertIsNotNone(match, f"no og:image on {path}")
        assert match is not None
        twitter = re.search(r'<meta name="twitter:image" content="([^"]+)">', body)
        self.assertIsNotNone(twitter, f"no twitter:image on {path}")
        assert twitter is not None
        self.assertEqual(twitter.group(1), match.group(1))
        self.assertIn('<meta name="twitter:card" content="summary_large_image">', body)
        return match.group(1)


class EventSocialImageTests(_ReferenceData):
    def test_the_bare_route_redirects_to_the_digest_url(self) -> None:
        event = self._event()
        card = subjects.event_card_from_record(event)
        response = self.client.get(f"/events/{event['public_id']}/social")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], f"/events/{event['public_id']}/social/{card.digest()}.png"
        )
        self.assertEqual(response["Cache-Control"], "public, max-age=300")

    def test_the_first_request_renders_and_stores_later_ones_read_the_store(self) -> None:
        event = self._event()
        path = subjects.image_path(
            "event", str(event["public_id"]), subjects.event_card_from_record(event).digest()
        )
        first = self.client.get(path)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first["Content-Type"], "image/png")
        self.assertEqual(first["Cache-Control"], "public, max-age=31536000, immutable")
        self.assertEqual(_size(first.content), (1200, 630))
        self.assertEqual(SocialImage.objects.count(), 1)
        self.assertNotIn("render;dur=0,", first["Server-Timing"])

        with patch("content.social_images.store.render_png") as draw:
            second = self.client.get(path)
        draw.assert_not_called()
        self.assertEqual(second.content, first.content)
        self.assertIn("render;dur=0,", second["Server-Timing"])

    def test_a_stale_or_unknown_digest_redirects_to_the_current_picture(self) -> None:
        event = self._event()
        key = str(event["public_id"])
        current = subjects.event_card_from_record(event).digest()
        response = self.client.get(f"/events/{key}/social/{'0' * 20}.png")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], subjects.image_path("event", key, current))
        self.assertFalse(SocialImage.objects.exists())

    def test_an_unknown_event_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/events/999999/social").status_code, 404)
        self.assertEqual(self.client.get(f"/events/999999/social/{'0' * 20}.png").status_code, 404)

    def test_the_event_page_names_the_digest_url_and_a_title_change_names_a_new_one(self) -> None:
        event = self._event()
        page = canonical_detail_path(event["identity_id"])
        before = self._og_image(page)
        key = str(event["public_id"])
        self.assertEqual(
            before,
            ORIGIN
            + subjects.image_path("event", key, subjects.event_card_from_record(event).digest()),
        )
        body = self.client.get(page).content.decode()
        self.assertIn('<meta property="og:image:width" content="1200">', body)
        self.assertIn('<meta property="og:image:height" content="630">', body)
        self.assertEqual(self.client.get(before.removeprefix(ORIGIN)).status_code, 200)

        row = Event.objects.get(content_id=event["identity_id"])
        row.title = f"{row.title} (rescheduled)"
        row.save(update_fields=["title"])
        _cached_published_records.cache_clear()
        page_cache.reset_page_cache_state()

        after = self._og_image(page)
        self.assertNotEqual(after, before)
        # The old URL now redirects to the new picture, and the new one renders.
        old = self.client.get(before.removeprefix(ORIGIN))
        self.assertEqual(old.status_code, 302)
        self.assertEqual(ORIGIN + old["Location"], after)
        self.assertEqual(self.client.get(after.removeprefix(ORIGIN)).status_code, 200)
        # Storing the new picture dropped the subject's older one.
        self.assertEqual(
            list(SocialImage.objects.values_list("subject_key", flat=True)),
            [key],
        )


class PageSocialImageTests(_ReferenceData):
    def test_site_pages_name_their_section_card(self) -> None:
        for path, key in (
            ("/", "home"),
            ("/events", "events"),
            ("/courses", "courses"),
            ("/podcast", "podcast"),
            ("/blog", "blog"),
        ):
            with self.subTest(path=path):
                url = self._og_image(path)
                card = subjects.page_card(key)
                assert card is not None
                self.assertEqual(url, f"{ORIGIN}/social/{key}/{card.digest()}.png")
                image = self.client.get(url.removeprefix(ORIGIN))
                self.assertEqual(image.status_code, 200)
                self.assertEqual(_size(image.content), (1200, 630))

    def test_an_unknown_page_card_is_a_404(self) -> None:
        self.assertEqual(self.client.get("/social/nope").status_code, 404)


class PodcastSocialImageTests(_ReferenceData):
    def test_an_episode_page_names_its_card(self) -> None:
        record = next(item for item in catalogue.podcasts() if item.get("public_path"))
        url = self._og_image(record["public_path"])
        card = subjects.episode_card_from_record(dict(record))
        self.assertEqual(url, f"{ORIGIN}/podcast/{record['slug']}/social/{card.digest()}.png")
        redirect = self.client.get(f"/podcast/{record['slug']}/social")
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(ORIGIN + redirect["Location"], url)
        image = self.client.get(url.removeprefix(ORIGIN))
        self.assertEqual(image.status_code, 200)
        self.assertEqual(_size(image.content), (1200, 630))


class CourseSocialImageTests(TestCase):
    def setUp(self) -> None:
        page_cache.reset_page_cache_state()
        self.family = Course.objects.create(
            slug="practical-course",
            title="Practical Course",
            outcome="Build and publish a useful prediction service.",
            instructors=[{"name": "Ada Lovelace", "url": ""}],
        )
        make_cohort(self.family, 2026, project_count=1)

    def test_the_course_page_names_its_card_and_the_card_renders(self) -> None:
        body = self.client.get("/courses/practical-course").content.decode()
        card = subjects.course_card_from_course(self.family)
        url = f"{ORIGIN}/courses/practical-course/social/{card.digest()}.png"
        self.assertIn(f'<meta property="og:image" content="{url}">', body)
        self.assertIn(f'<meta name="twitter:image" content="{url}">', body)
        self.assertEqual(
            self.client.get("/courses/practical-course/social")["Location"],
            url.removeprefix(ORIGIN),
        )
        image = self.client.get(url.removeprefix(ORIGIN))
        self.assertEqual(image.status_code, 200)
        self.assertEqual(_size(image.content), (1200, 630))

    def test_a_hidden_course_has_no_card(self) -> None:
        Course.objects.filter(pk=self.family.pk).update(visible=False)
        self.assertEqual(self.client.get("/courses/practical-course/social").status_code, 404)

    def test_one_to_many_instructors_are_a_photographs_only_row(self) -> None:
        names = ("A One", "B Two", "C Three", "D Four")
        for count in range(1, len(names) + 1):
            with self.subTest(instructors=count):
                self.family.instructors = [{"name": name, "url": ""} for name in names[:count]]
                self.family.save(update_fields=["instructors"])
                card = subjects.course_card_from_course(self.family)
                self.assertEqual([person.name for person in card.people], list(names[:count]))
                self.assertTrue(card.photos_only)
                self.assertEqual(card.names_line, "")
                ctx = render.layout(card)
                self.assertEqual(ctx["names"]["lines"], [])
                # None of these instructors is in the people records: no row at all.
                self.assertEqual(ctx["inline_faces"], [])
                self.assertEqual(ctx["faces"], [])
                self.assertIsNotNone(ctx["illustration"])

    def test_course_card_resolves_instructor_avatar_without_full_people_catalogue(self) -> None:
        from content.person_chip import person_chip

        load_reviewed_reference_data()
        person = next(
            p
            for p in catalogue.people()
            if p.get("image_path")
            and p.get("media_available")
            and catalogue.media_at(p["image_path"]) is not None
        )
        self.family.instructors = [{"name": person["title"], "url": ""}]
        self.family.save(update_fields=["instructors"])
        expected_chip = person_chip(
            {
                "name": person["title"],
                "key": person["slug"],
                "public_path": person["public_path"],
            }
        )
        expected_ref, _ = subjects._photo(expected_chip.image_path, expected_chip.media_available)
        self.assertTrue(expected_ref)

        catalogue._raw_people_lookup.cache_clear()
        with (
            patch(
                "content.catalogue.people_by_slug",
                side_effect=AssertionError("people_by_slug must not be called"),
            ),
            patch(
                "content.catalogue.people_by_path",
                side_effect=AssertionError("people_by_path must not be called"),
            ),
            patch(
                "content.catalogue._people",
                side_effect=AssertionError("_people must not be called"),
            ),
        ):
            card = subjects.course_card_from_course(self.family)
            og = subjects.og_image_url("course", self.family.slug, card)

        self.assertEqual(len(card.people), 1)
        self.assertEqual(card.people[0].name, person["title"])
        self.assertEqual(card.people[0].photo_ref, expected_ref)
        self.assertTrue(card.photos_only)
        self.assertEqual(render.layout(card)["names"]["lines"], [])
        self.assertEqual(len(render.layout(card)["inline_faces"]), 1)
        self.assertTrue(og.endswith(f"/courses/{self.family.slug}/social/{card.digest()}.png"))


class RegenerateTests(_ReferenceData):
    def test_the_command_regenerates_one_subject(self) -> None:
        out = StringIO()
        call_command("regenerate_social_images", "--kind", "page", "--key", "home", stdout=out)
        row = SocialImage.objects.get()
        self.assertEqual((row.subject_kind, row.subject_key), ("page", "home"))
        self.assertIn(f"/social/home/{row.digest}.png", out.getvalue())
        self.assertEqual(_size(bytes(row.image)), (1200, 630))

    def test_the_command_regenerates_all_subjects(self) -> None:
        with patch(
            "content.management.commands.regenerate_social_images.all_subjects",
            return_value=[("page", "home"), ("page", "events"), ("event", "999999")],
        ):
            err = StringIO()
            call_command("regenerate_social_images", "--all", stdout=StringIO(), stderr=err)
        self.assertEqual(SocialImage.objects.count(), 2)
        self.assertIn("event:999999 no such subject", err.getvalue())

    def test_the_command_needs_a_subject(self) -> None:
        with self.assertRaises(CommandError):
            call_command("regenerate_social_images", stdout=StringIO())

    def test_the_admin_action_redraws_the_selected_subjects(self) -> None:
        card = subjects.page_card("home")
        assert card is not None
        get_or_render("page", "home", card)
        row = SocialImage.objects.get()
        SocialImage.objects.filter(pk=row.pk).update(image=b"stale")
        modeladmin = SocialImageAdmin(SocialImage, AdminSite())
        request = RequestFactory().post("/admin/")
        with patch.object(modeladmin, "message_user") as message:
            regenerate_selected(modeladmin, request, SocialImage.objects.all())
        message.assert_called_once()
        self.assertTrue(bytes(SocialImage.objects.get().image).startswith(PNG_SIGNATURE))

    def test_storing_a_picture_does_not_invalidate_the_page_cache(self) -> None:
        self.assertEqual(page_cache._write_kind(SocialImage), "private")


class CardPeopleTests(SimpleTestCase):
    def test_a_credit_with_an_off_site_link_is_drawn_by_name_and_never_fails(self) -> None:
        faces = subjects.people(
            [{"name": "Ada Lovelace", "public_path": "https://example.com/ada"}]
        )
        self.assertEqual([face.name for face in faces], ["Ada Lovelace"])
        self.assertEqual(faces[0].photo_ref, "")


class CourseCardTests(SimpleTestCase):
    """A course card shows its instructors as photographs and nothing else (owner, 2026-12-11)."""

    @staticmethod
    def _course(
        people: tuple[CardPerson, ...],
        date_line: str = "Next cohort starts 18 Jan 2027",
        *,
        title: str = "Data Engineering Zoomcamp",
    ) -> SocialCard:
        return SocialCard(
            kind="course",
            chip="Free course",
            title=title,
            people=people,
            photos_only=True,
            date_line=date_line,
            illustration="core/illustrations/course-de-zoomcamp.webp",
        )

    def test_instructors_are_drawn_as_photographs_never_as_words(self) -> None:
        for count in range(0, 7):
            people = tuple(
                CardPerson(f"Person {index}", str(index), _loader((index * 40, 80, 120)))
                for index in range(count)
            )
            with self.subTest(instructors=count):
                card = self._course(people)
                ctx = render.layout(card)
                self.assertEqual(ctx["names"]["lines"], [])
                self.assertEqual(ctx["faces"], [])
                # Every instructor with a photograph, never a capped subset.
                self.assertEqual(len(ctx["inline_faces"]), count)
                svg = render.render_svg(card)
                self.assertNotIn("instructor", svg)
                self.assertNotIn("Person", svg)
                self.assertNotRegex(svg, r">P\d</text>")
                self.assertIn("Data Engineering Zoomcamp", svg)
                self.assertIn("Next cohort starts 18 Jan 2027", svg)
                self.assertEqual(_size(render.render_png(card).png), (1200, 630))

    def test_an_instructor_without_a_usable_photograph_is_not_drawn_at_all(self) -> None:
        people = (
            CardPerson("Ada Lovelace", "a", _portrait),
            CardPerson("Grace Hopper"),  # the people records hold no portrait
            CardPerson("Alan Turing", "t", lambda: b"not an image"),  # unreadable
            CardPerson("Mary Jackson", "m", _loader((40, 120, 60))),
        )
        ctx = render.layout(self._course(people))
        self.assertEqual(len(ctx["inline_faces"]), 2)
        self.assertTrue(all(face.photo_uri and not face.initials for face in ctx["inline_faces"]))
        # The second photograph takes the next slot: no gap where the others fell out.
        self.assertEqual(
            [face.x for face in ctx["inline_faces"]],
            [render.COLUMN_X, render.COLUMN_X + render.INLINE_FACE_STEP],
        )
        self.assertEqual(ctx["names"]["lines"], [])

    def test_four_instructors_with_photographs_are_four_faces(self) -> None:
        # The Data Engineering Zoomcamp has four instructors: all four are drawn.
        people = tuple(
            CardPerson(f"Person {index}", str(index), _loader((index * 50, 90, 140)))
            for index in range(4)
        )
        faces = render.layout(self._course(people))["inline_faces"]
        self.assertEqual(
            [face.x for face in faces],
            [render.COLUMN_X + index * render.INLINE_FACE_STEP for index in range(4)],
        )
        self.assertEqual(len({face.photo_uri for face in faces}), 4)

    def test_a_long_roster_tightens_the_overlap_and_stays_in_the_column(self) -> None:
        for count in (8, 14, 20):
            people = tuple(
                CardPerson(f"Person {index}", str(index), _portrait) for index in range(count)
            )
            with self.subTest(instructors=count):
                faces = render.layout(self._course(people))["inline_faces"]
                self.assertEqual(len(faces), count)
                self.assertEqual({face.d for face in faces}, {render.INLINE_FACE_D})
                steps = {b.x - a.x for a, b in zip(faces, faces[1:], strict=False)}
                self.assertEqual(len(steps), 1)
                self.assertGreater(min(steps), 0)
                self.assertLessEqual(min(steps), render.INLINE_FACE_STEP)
                right = faces[-1].x + faces[-1].d + faces[-1].shadow
                self.assertLessEqual(right, render.WIDTH - render.MARGIN)

    def test_instructors_without_any_photograph_leave_no_row(self) -> None:
        card = self._course((CardPerson("Ada Lovelace"), CardPerson("Grace Hopper")))
        ctx = render.layout(card)
        self.assertEqual(ctx["inline_faces"], [])
        self.assertEqual(ctx["names"]["lines"], [])
        self.assertEqual(ctx["faces"], [])
        self.assertIsNotNone(ctx["illustration"])
        self.assertIn("Next cohort starts 18 Jan 2027", render.render_svg(card))

    def test_short_title_and_photos_form_a_centered_stack(self) -> None:
        photos = tuple(CardPerson(f"Person {index}", str(index), _portrait) for index in range(3))
        ctx = render.layout(self._course(photos, date_line="", title="LLM Zoomcamp"))
        title, portrait = ctx["title"], ctx["inline_faces"][0]
        self.assertEqual(len(title["lines"]), 1)
        self.assertEqual(title["x"], portrait.x)
        headline_top = title["lines"][0]["y"] - title["size"] * 0.78
        self.assertAlmostEqual(
            portrait.y - headline_top - title["size"], render.COURSE_PHOTO_GAP, delta=1
        )
        self.assertGreaterEqual(portrait.d, 80)
        self.assertAlmostEqual(
            (headline_top + portrait.y + portrait.d + portrait.shadow) / 2,
            render.ILLUSTRATION_Y + render.ILLUSTRATION_SIZE / 2,
            delta=1,
        )
        self.assertIsNone(ctx["date"]["line"])

    def test_date_sits_just_below_the_photographs(self) -> None:
        ctx = render.layout(self._course((CardPerson("Ada Lovelace", "a", _portrait),)))
        portrait = ctx["inline_faces"][0]
        date_top = ctx["date"]["line"]["y"] - render.DATE_FONT * 0.78
        self.assertAlmostEqual(
            date_top - (portrait.y + portrait.d + portrait.shadow),
            render.COURSE_DATE_GAP,
            delta=1,
        )

    def test_long_title_keeps_every_word_and_four_photographs(self) -> None:
        title = "Production AI Agents for Generative Media"
        photos = tuple(CardPerson(f"Person {index}", str(index), _portrait) for index in range(4))
        ctx = render.layout(self._course(photos, date_line="", title=title))
        self.assertEqual(" ".join(line["text"] for line in ctx["title"]["lines"]), title)
        self.assertEqual(len(ctx["inline_faces"]), 4)
        self.assertLess(ctx["title"]["lines"][-1]["y"], ctx["inline_faces"][0].y)
        self.assertLess(
            ctx["inline_faces"][-1].x + ctx["inline_faces"][-1].d, render.WIDTH - render.MARGIN
        )

    def test_only_a_photos_only_card_drops_the_names_line(self) -> None:
        people = tuple(CardPerson(name) for name in ("A One", "B Two", "C Three", "D Four"))
        for kind in ("webinar", "podcast", "article", "series"):
            with self.subTest(kind=kind):
                svg = render.render_svg(_card(kind=kind, people=people[:3]))
                self.assertIn("A One, B Two &amp; C Three", svg)
        self.assertIn("4 speakers", render.render_svg(_card(people=people)))
        # The courses index shares the course kind and keeps its own subline.
        index = subjects.page_card("courses")
        assert index is not None
        self.assertFalse(index.photos_only)
        lines = render.layout(index)["names"]["lines"]
        self.assertEqual(
            " ".join(line["text"] for line in lines), "Homework, peer review & certificates"
        )
        self.assertEqual(self._course(people[:2]).names_line, "")


class RedesignAndNewKindsTests(SimpleTestCase):
    def test_page_cards_use_illustrations_or_motifs_not_lone_logo_disc(self) -> None:
        for key in ("home", "events", "courses", "podcast", "blog"):
            card = subjects.page_card(key)
            assert card is not None
            ctx = render.layout(card)
            self.assertEqual(ctx["faces"], [], msg=f"{key} should not fall back to lone logo disc")
            self.assertTrue(
                ctx["illustration"] is not None or bool(ctx["motif_svg"]),
                msg=f"{key} must have an illustration or vector motif",
            )
            png = render.render_png(card).png
            self.assertEqual(_size(png), (1200, 630))

    def test_series_card_renders_from_plain_inputs(self) -> None:
        card = subjects.series_card(
            title="Modern Data Engineering",
            subtitle="with Alexey Grigorev",
            session_summary="6 sessions · from 14 Dec 2026",
            host=CardPerson("Alexey Grigorev", "ref1", _portrait),
        )
        svg = render.render_svg(card)
        self.assertIn("FREE LIVE SERIES", svg)
        self.assertIn("Modern Data Engineering", svg)
        self.assertIn("with Alexey Grigorev", svg)
        self.assertIn("6 sessions · from 14 Dec 2026", svg)
        self.assertEqual(_size(render.render_png(card).png), (1200, 630))

    def test_article_uses_in_app_social_card_rule(self) -> None:
        # Static navy cover.png -> in-app card
        self.assertTrue(
            subjects.article_uses_in_app_social_card(
                {"social_image_path": "/images/posts/2026-12-06-modern-data-engineering/cover.png"}
            )
        )
        # 1000x1000 square cover-illustration.png -> in-app card
        self.assertTrue(
            subjects.article_uses_in_app_social_card(
                {
                    "social_image_path": (
                        "/images/posts/2023-11-18-data-engineering-zoomcamp/cover-illustration.png"
                    ),
                    "card_width": 1000,
                    "card_height": 1000,
                }
            )
        )
        # Legacy Lambda preview_og_path -> in-app card
        self.assertTrue(
            subjects.article_uses_in_app_social_card(
                {
                    "social_image_path": "/images/posts/a/preview-og.png",
                    "preview_og_path": "/images/posts/a/preview-og.png",
                }
            )
        )
        # Real designed landscape illustration -> keep post's own illustration
        self.assertFalse(
            subjects.article_uses_in_app_social_card(
                {
                    "social_image_path": "/images/posts/2026-01-01-x/architecture-diagram.png",
                    "card_width": 1600,
                    "card_height": 900,
                }
            )
        )


class SeriesAndArticleRouteTests(_ReferenceData):
    def test_series_route_renders_modern_data_engineering(self) -> None:
        from datetime import UTC, datetime

        from community_base.events.models import Event, EventSeries

        series = EventSeries.objects.create(
            name="Modern Data Engineering",
            slug="modern-data-engineering",
            cadence="none",
            is_active=True,
        )
        Event.objects.create(
            public_id=9481,
            slug="what-does-a-data-engineer-do",
            title="What Does a Data Engineer Do?",
            start_datetime=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
            status="upcoming",
            event_series=series,
            series_position=1,
        )
        card = subjects.card_for("series", "modern-data-engineering")
        assert card is not None
        redirect = self.client.get("/series/modern-data-engineering/social")
        self.assertEqual(redirect.status_code, 302)
        self.assertEqual(
            redirect["Location"],
            f"/series/modern-data-engineering/social/{card.digest()}.png",
        )
        image = self.client.get(redirect["Location"])
        self.assertEqual(image.status_code, 200)
        self.assertEqual(_size(image.content), (1200, 630))


class WorkerRegenerationAndFallbackTests(_ReferenceData):
    def test_regenerate_missing_stores_only_missing_cards_and_serves_without_resvg(self) -> None:
        from content.social_images.store import regenerate_missing

        with patch(
            "content.social_images.store.all_subjects",
            return_value=[("page", "home"), ("page", "events")],
        ):
            first = regenerate_missing()
            self.assertEqual(first, {"rendered": 2, "skipped": 0})
            with patch("content.social_images.store.render_png") as draw:
                second = regenerate_missing()
                draw.assert_not_called()
            self.assertEqual(second, {"rendered": 0, "skipped": 2})

        card = subjects.page_card("home")
        assert card is not None
        expected_png = render.render_png(card).png
        with patch("content.social_images.store.render_png") as draw:
            response = self.client.get(f"/social/home/{card.digest()}.png")
            draw.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIn("render;dur=0", response["Server-Timing"])
        self.assertEqual(response.content, expected_png)

    def test_fallback_renders_and_stores_when_missing(self) -> None:
        card = subjects.page_card("home")
        assert card is not None
        SocialImage.objects.all().delete()
        response = self.client.get(f"/social/home/{card.digest()}.png")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(SocialImage.objects.filter(digest=card.digest()).exists())
        with patch("content.social_images.store.render_png") as draw:
            second = self.client.get(f"/social/home/{card.digest()}.png")
            draw.assert_not_called()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.content, response.content)

    def test_ci_sync_success_enqueues_worker_job_without_relay_submit(self) -> None:
        from community_base.content_sync.models import ContentSource as EngineContentSource
        from community_base.content_sync.models import SyncLog, SyncStatus
        from community_base.jobs.models import JobIntent
        from django.utils import timezone

        from content.jobs import SOCIAL_IMAGES_REGENERATE_HANDLER
        from content_sync import ci_trigger

        source, _ = EngineContentSource.objects.get_or_create(
            slug="social-sync-test",
            defaults={"repo_name": "DataTalksClub/test"},
        )
        log = SyncLog.objects.create(
            source=source,
            status=SyncStatus.SUCCESS,
            finished_at=timezone.now(),
        )
        with (
            patch.object(ci_trigger, "reap_interrupted_sync", return_value=0),
            patch.object(ci_trigger, "sync_content_source", return_value=log),
            patch.object(ci_trigger.connections, "close_all"),
        ):
            ci_trigger.run_sync(source.pk, force=False)
        intent = JobIntent.objects.get(handler=SOCIAL_IMAGES_REGENERATE_HANDLER)
        self.assertEqual(intent.status, JobIntent.Status.PENDING)
        self.assertGreater(intent.available_at, log.finished_at)

    def test_worker_job_handler_runs_regenerate_missing(self) -> None:
        from content.jobs import regenerate_social_images_job

        with patch("content.social_images.store.regenerate_missing") as regen:
            regenerate_social_images_job(None, {"reason": "content_sync"})
        regen.assert_called_once()

    def test_podcast_course_event_blog_social_routes_serve_pregenerated_without_resvg(self) -> None:
        from content.social_images.store import regenerate_missing

        family = Course.objects.create(
            slug="social-course",
            title="Social Course",
            outcome="Learn fast.",
            instructors=[{"name": "Ada Lovelace", "url": ""}],
        )
        make_cohort(family, 2026, project_count=1)
        podcast_record = next(item for item in catalogue.podcasts() if item.get("slug"))
        test_subjects = [
            ("podcast", str(podcast_record["slug"])),
            ("course", "social-course"),
            ("event", "9"),
        ]
        article_record = next(
            (
                item
                for item in catalogue.articles()
                if item.get("slug") and subjects.article_uses_in_app_social_card(item)
            ),
            None,
        )
        if article_record is not None:
            test_subjects.append(("article", str(article_record["slug"])))

        with patch("content.social_images.store.all_subjects", return_value=test_subjects):
            result = regenerate_missing()
            self.assertEqual(result["rendered"], len(test_subjects))

        with patch("content.social_images.store.render_png") as draw:
            for kind, key in test_subjects:
                redirect = self.client.get(subjects.base_path(kind, key))
                self.assertEqual(redirect.status_code, 302)
                image = self.client.get(redirect["Location"])
                self.assertEqual(image.status_code, 200)
                self.assertIn("render;dur=0", image["Server-Timing"])
            draw.assert_not_called()


class SocialImageCachingTests(_ReferenceData):
    def test_person_social_card_skips_person_view_and_caches_png_bytes(self) -> None:
        from django.test import override_settings

        person = next(item for item in catalogue.people() if item.get("slug"))
        path = f"/people/{person['slug']}/social.png"

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            with patch(
                "content.person_content.person_view",
                side_effect=AssertionError("person_view must not be called for social PNG"),
            ):
                first = self.client.get(path)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(first["Content-Type"], "image/png")
            self.assertEqual(_size(first.content), (1200, 630))

            with (
                patch(
                    "content.person_social.render_person_social_card",
                    side_effect=AssertionError("warm person social card must hit shared cache"),
                ),
                patch(
                    "content.catalogue.person",
                    side_effect=AssertionError("warm person social card must not scan catalogue"),
                ),
            ):
                second = self.client.get(path)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.content, first.content)

    def test_podcast_social_card_skips_wiki_topics_and_caches_digest_and_png(self) -> None:
        from django.test import override_settings

        record = next(item for item in catalogue.podcasts() if item.get("slug"))
        slug = str(record["slug"])
        with patch(
            "content.podcast_hub.hub_episode",
            side_effect=AssertionError("episode_card_from_record must not call hub_episode"),
        ):
            card = subjects.episode_card_from_record(dict(record))
        digest = card.digest()
        path = f"/podcast/{slug}/social/{digest}.png"

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            first = self.client.get(path)
            self.assertEqual(first.status_code, 200)
            self.assertEqual(_size(first.content), (1200, 630))

            with (
                patch(
                    "content.social_images.subjects.card_for",
                    side_effect=AssertionError("warm social image must not rebuild card"),
                ),
                patch(
                    "content.social_images.store.render_png",
                    side_effect=AssertionError("warm social image must not re-render"),
                ),
            ):
                second = self.client.get(path)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(second.content, first.content)
            self.assertIn("render;dur=0,", second["Server-Timing"])

    def test_person_social_card_persists_pregenerates_and_serves_cold_without_s3_or_pillow(
        self,
    ) -> None:
        from django.db import connection
        from django.test import override_settings
        from django.test.utils import CaptureQueriesContext

        from content.social_images.cards import PERSON_TEMPLATE_VERSION
        from content.social_images.store import regenerate_missing

        person = next(item for item in catalogue.people() if item.get("slug"))
        slug = str(person["slug"])
        path = f"/people/{slug}/social.png"

        self.assertIn("person", subjects.KINDS)
        self.assertIn(("person", slug), list(subjects.all_subjects()))
        self.assertEqual(subjects.image_path("person", slug, "0" * 20), path)

        with patch("content.media_store.read_media_object") as read_media:
            card = subjects.card_for("person", slug)
            assert card is not None
            digest = card.digest()
            read_media.assert_not_called()
        self.assertEqual(card.template_version, PERSON_TEMPLATE_VERSION)

        with patch(
            "content.social_images.store.all_subjects",
            return_value=[("person", slug)],
        ):
            first_run = regenerate_missing()
            self.assertEqual(first_run, {"rendered": 1, "skipped": 0})
            with patch("content.person_social.render_person_social_card") as draw:
                second_run = regenerate_missing()
                draw.assert_not_called()
            self.assertEqual(second_run, {"rendered": 0, "skipped": 1})

        row = SocialImage.objects.get(subject_kind="person", subject_key=slug)
        self.assertEqual(row.digest, digest)
        self.assertEqual(row.template_version, PERSON_TEMPLATE_VERSION)

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            # Simulate a content sync bumping CONTENT_FAMILY so the digest key misses.
            page_cache.reset_page_cache_state()
            with (
                patch(
                    "content.catalogue.person",
                    side_effect=AssertionError("cold pregen person card must not scan catalogue"),
                ),
                patch(
                    "content.public_views._person_portrait_bytes",
                    side_effect=AssertionError("cold pregen person card must not fetch portrait"),
                ),
                patch(
                    "content.person_social.render_person_social_card",
                    side_effect=AssertionError("cold pregen person card must not render Pillow"),
                ),
                CaptureQueriesContext(connection) as cold_queries,
            ):
                cold = self.client.get(path)
            self.assertEqual(cold.status_code, 200)
            self.assertEqual(cold["Content-Type"], "image/png")
            self.assertEqual(cold.content, bytes(row.image))
            app_queries = [
                q["sql"]
                for q in cold_queries
                if "django_anonymous_page_cache" not in q["sql"]
                and "django_migrations" not in q["sql"]
                and not q["sql"].startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
            ]
            self.assertEqual(len(app_queries), 1, app_queries)
            self.assertIn("content_socialimage", app_queries[0])

            # Warm hit serves from digest cache + social-image:v1:<digest> with 0 app SQL.
            with (
                patch(
                    "content.person_social.render_person_social_card",
                    side_effect=AssertionError("warm person social card must not render"),
                ),
                CaptureQueriesContext(connection) as warm_queries,
            ):
                warm = self.client.get(path)
            self.assertEqual(warm.status_code, 200)
            self.assertEqual(warm.content, cold.content)
            warm_app_queries = [
                q["sql"]
                for q in warm_queries
                if "django_anonymous_page_cache" not in q["sql"]
                and "django_migrations" not in q["sql"]
                and not q["sql"].startswith(("SAVEPOINT ", "RELEASE SAVEPOINT "))
            ]
            self.assertEqual(len(warm_app_queries), 0, warm_app_queries)

    def test_person_social_card_digest_tracks_slug_title_role_portrait_and_version(self) -> None:
        base = {
            "slug": "ada-lovelace",
            "title": "Ada Lovelace",
            "roles": ["speaker"],
            "image_path": "",
        }
        d_base = subjects.person_card_from_record(base).digest()
        self.assertNotEqual(
            d_base,
            subjects.person_card_from_record({**base, "slug": "other-slug"}).digest(),
        )
        self.assertNotEqual(
            d_base,
            subjects.person_card_from_record({**base, "title": "Ada Byron"}).digest(),
        )
        self.assertNotEqual(
            d_base,
            subjects.person_card_from_record({**base, "roles": ["guest"]}).digest(),
        )
        card_a = SocialCard(
            kind="person",
            chip="Speaker",
            title="Ada Lovelace",
            people=(CardPerson(name="Ada Lovelace", photo_ref="sha-a"),),
            people_line="Speaker",
            date_line="ada-lovelace",
        )
        card_b = SocialCard(
            kind="person",
            chip="Speaker",
            title="Ada Lovelace",
            people=(CardPerson(name="Ada Lovelace", photo_ref="sha-b"),),
            people_line="Speaker",
            date_line="ada-lovelace",
        )
        self.assertNotEqual(card_a.digest(), card_b.digest())

    def test_person_social_card_unknown_slug_404_skips_catalogue_scan(self) -> None:
        with patch(
            "content.catalogue.person",
            side_effect=AssertionError("unknown person slug must not load full catalogue"),
        ):
            response = self.client.get("/people/does-not-exist-anywhere/social.png")
        self.assertEqual(response.status_code, 404)

    def test_person_social_card_self_heals_when_stored_digest_is_replaced(self) -> None:
        from django.test import override_settings

        from content.social_images.store import _store

        person = next(item for item in catalogue.people() if item.get("slug"))
        slug = str(person["slug"])
        path = f"/people/{slug}/social.png"

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            page_cache.reset_page_cache_state()
            first = self.client.get(path)
            self.assertEqual(first.status_code, 200)
            old_row = SocialImage.objects.get(subject_kind="person", subject_key=slug)

            updated_card = subjects.person_card_from_record(
                {**dict(person), "title": "Updated Name"}
            )
            stored_new = _store("person", slug, updated_card, updated_card.digest())
            self.assertNotEqual(stored_new.digest, old_row.digest)

            healed = self.client.get(path)
            self.assertEqual(healed.status_code, 200)
            self.assertEqual(healed.content, stored_new.png)

    def test_event_and_blog_digest_pngs_hit_two_tier_cache_with_zero_sql_and_at_most_one_cache_op(
        self,
    ) -> None:
        from django.core.cache import caches
        from django.db import connection
        from django.test import override_settings
        from django.test.utils import CaptureQueriesContext

        from content.social_images.store import (
            clear_local_social_image_cache,
            clear_social_image_cache,
        )

        event = self._event()
        event_key = str(event["public_id"])
        event_digest = subjects.event_card_from_record(event).digest()
        event_path = f"/events/{event_key}/social/{event_digest}.png"

        article = next(item for item in catalogue.articles() if item.get("slug"))
        article_key = str(article["slug"])
        article_digest = subjects.article_card_from_record(article).digest()
        blog_path = f"/blog/{article_key}/social/{article_digest}.png"

        with override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True):
            clear_social_image_cache(shared=True)
            page_cache.reset_page_cache_state()

            default_backend = caches["default"]
            anon_backend = caches["anonymous_pages"]
            cache_ops = 0
            in_batch = False
            orig_get = default_backend.get
            orig_get_many = default_backend.get_many
            orig_set = default_backend.set
            orig_set_many = default_backend.set_many

            def count_get(*args: Any, **kwargs: Any) -> Any:
                nonlocal cache_ops
                if not in_batch:
                    cache_ops += 1
                return orig_get(*args, **kwargs)

            def count_get_many(*args: Any, **kwargs: Any) -> Any:
                nonlocal cache_ops, in_batch
                cache_ops += 1
                prev = in_batch
                in_batch = True
                try:
                    return orig_get_many(*args, **kwargs)
                finally:
                    in_batch = prev

            def count_set(*args: Any, **kwargs: Any) -> Any:
                nonlocal cache_ops
                if not in_batch:
                    cache_ops += 1
                return orig_set(*args, **kwargs)

            def count_set_many(*args: Any, **kwargs: Any) -> Any:
                nonlocal cache_ops, in_batch
                cache_ops += 1
                prev = in_batch
                in_batch = True
                try:
                    return orig_set_many(*args, **kwargs)
                finally:
                    in_batch = prev

            for label, path, digest in (
                ("event", event_path, event_digest),
                ("blog", blog_path, article_digest),
            ):
                with self.subTest(route=label):
                    etag = f'"{digest}"'
                    first = self.client.get(path)
                    self.assertEqual(first.status_code, 200)
                    self.assertEqual(first["Content-Type"], "image/png")
                    self.assertEqual(first["Cache-Control"], "public, max-age=31536000, immutable")
                    self.assertEqual(first["ETag"], etag)
                    self.assertNotIn("cookie", first.get("Vary", "").casefold())
                    self.assertEqual(_size(first.content), (1200, 630))

                    # Tier 1 (process LRU warm): 0 SQL, 0 cache ops, no card rebuild or resvg.
                    with (
                        patch.object(
                            default_backend,
                            "get",
                            side_effect=AssertionError("Tier 1 hit touched default cache"),
                        ),
                        patch.object(
                            default_backend,
                            "get_many",
                            side_effect=AssertionError("Tier 1 hit touched default cache"),
                        ),
                        patch.object(
                            anon_backend,
                            "get",
                            side_effect=AssertionError("Tier 1 hit touched anonymous_pages cache"),
                        ),
                        patch.object(
                            anon_backend,
                            "get_many",
                            side_effect=AssertionError("Tier 1 hit touched anonymous_pages cache"),
                        ),
                        patch(
                            "content.social_images.subjects.card_for",
                            side_effect=AssertionError("Tier 1 hit rebuilt card"),
                        ),
                        patch(
                            "content.social_images.store.render_png",
                            side_effect=AssertionError("Tier 1 hit rendered PNG"),
                        ),
                        CaptureQueriesContext(connection) as tier1_queries,
                    ):
                        tier1 = self.client.get(path)
                        tier1_304 = self.client.get(path, HTTP_IF_NONE_MATCH=etag)

                    self.assertEqual(tier1_queries.captured_queries, [])
                    self.assertEqual(tier1.status_code, 200)
                    self.assertEqual(tier1.content, first.content)
                    self.assertEqual(tier1["ETag"], etag)
                    self.assertEqual(tier1["Cache-Control"], "public, max-age=31536000, immutable")
                    self.assertNotIn("cookie", tier1.get("Vary", "").casefold())
                    self.assertIn("render;dur=0,", tier1["Server-Timing"])
                    self.assertEqual(tier1_304.status_code, 304)
                    self.assertEqual(tier1_304.content, b"")
                    self.assertEqual(tier1_304["ETag"], etag)
                    self.assertEqual(
                        tier1_304["Cache-Control"], "public, max-age=31536000, immutable"
                    )

                    # Tier 2 (cold worker: drop process LRU, shared cache warm): 0 SQL, <=1 op.
                    clear_local_social_image_cache()
                    cache_ops = 0

                    with (
                        patch.object(default_backend, "get", side_effect=count_get),
                        patch.object(default_backend, "get_many", side_effect=count_get_many),
                        patch.object(default_backend, "set", side_effect=count_set),
                        patch.object(default_backend, "set_many", side_effect=count_set_many),
                        patch.object(
                            anon_backend,
                            "get",
                            side_effect=AssertionError("Tier 2 hit touched anonymous_pages"),
                        ),
                        patch.object(
                            anon_backend,
                            "get_many",
                            side_effect=AssertionError("Tier 2 hit touched anonymous_pages"),
                        ),
                        patch(
                            "content.social_images.subjects.card_for",
                            side_effect=AssertionError("Tier 2 hit rebuilt card"),
                        ),
                        patch(
                            "content.social_images.store.render_png",
                            side_effect=AssertionError("Tier 2 hit rendered PNG"),
                        ),
                        CaptureQueriesContext(connection) as tier2_queries,
                    ):
                        tier2 = self.client.get(path)

                    self.assertEqual(tier2_queries.captured_queries, [])
                    self.assertLessEqual(cache_ops, 1)
                    self.assertEqual(tier2.status_code, 200)
                    self.assertEqual(tier2.content, first.content)
                    self.assertEqual(tier2["ETag"], etag)
                    self.assertEqual(tier2["Cache-Control"], "public, max-age=31536000, immutable")
                    self.assertNotIn("cookie", tier2.get("Vary", "").casefold())
                    self.assertIn("render;dur=0,", tier2["Server-Timing"])

                    # Conditional GET on a cold worker also runs 0 SQL and <=1 cache op.
                    clear_local_social_image_cache()
                    cache_ops = 0
                    with (
                        patch.object(default_backend, "get", side_effect=count_get),
                        patch.object(default_backend, "get_many", side_effect=count_get_many),
                        patch.object(default_backend, "set", side_effect=count_set),
                        patch.object(default_backend, "set_many", side_effect=count_set_many),
                        CaptureQueriesContext(connection) as tier2_304_queries,
                    ):
                        tier2_304 = self.client.get(path, HTTP_IF_NONE_MATCH=etag)

                    self.assertEqual(tier2_304_queries.captured_queries, [])
                    self.assertLessEqual(cache_ops, 1)
                    self.assertEqual(tier2_304.status_code, 304)
                    self.assertEqual(tier2_304["ETag"], etag)

            # Stale digest with matching If-None-Match still redirects 302 to current digest.
            stale_digest = "0" * 20
            stale_resp = self.client.get(
                f"/events/{event_key}/social/{stale_digest}.png",
                HTTP_IF_NONE_MATCH=f'"{stale_digest}"',
            )
            self.assertEqual(stale_resp.status_code, 302)
            self.assertEqual(stale_resp["Location"], event_path)

            # Unknown blog/event keys remain 404s.
            self.assertEqual(
                self.client.get(
                    f"/blog/not-a-published-article/social/{stale_digest}.png"
                ).status_code,
                404,
            )
            self.assertEqual(
                self.client.get(f"/events/999999/social/{stale_digest}.png").status_code,
                404,
            )

            # Unrelated Course writes do not churn event or blog social PNG caches.
            Course.objects.create(slug="unrelated-family", title="Unrelated Family")
            clear_local_social_image_cache()
            with (
                patch(
                    "content.social_images.subjects.card_for",
                    side_effect=AssertionError("Course write churned event/blog social cache"),
                ),
                CaptureQueriesContext(connection) as after_course_queries,
            ):
                self.assertEqual(self.client.get(event_path).status_code, 200)
                self.assertEqual(self.client.get(blog_path).status_code, 200)
            self.assertEqual(after_course_queries.captured_queries, [])
