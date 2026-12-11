from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from community_base.events.models import Event
from django.utils import timezone
from playwright.sync_api import Browser, Page, expect

from events.queries import _cached_published_records

pytestmark = [pytest.mark.core]
SCREENSHOTS = Path(".tmp/screenshots/card-interactions")

# ``homepage_course_catalog`` is the shared conftest fixture: the featured panel and the
# catalogue cards read the database since issue #307, and three browser modules need the
# same rows, so they request one fixture rather than keeping a copy each.

# Cards no longer move on hover or focus (owner 2026-12-09: no lift anywhere), but a
# horizontal strip that is also the scroll container still keeps a gutter between its
# clipping edge and the first card, so the card's border and its focus ring are never
# cropped off the page.  This is the smallest gutter the strips must keep.
LIFT_PX = 2

# Every homepage strip is measured the same way: where the first card sits relative to
# the box that clips it, and whether the strip's snap geometry agrees with its padding.
_STRIP_GEOMETRY = """
(node) => {
  const style = getComputedStyle(node);
  const card = node.firstElementChild;
  const box = node.getBoundingClientRect();
  const cardBox = card.getBoundingClientRect();
  const round = (value) => Math.round(value * 100) / 100;
  // ``overflow`` clips at the padding box, and these strips draw no border, so the
  // border-box rectangle is the clipping rectangle.
  const clipLeft = box.x + parseFloat(style.borderLeftWidth);
  const scrollPadding = parseFloat(style.scrollPaddingLeft);
  return {
    cardX: round(cardBox.x),
    inset: round(cardBox.x - clipLeft),
    paddingLeft: round(parseFloat(style.paddingLeft)),
    scrollPaddingLeft: Number.isNaN(scrollPadding) ? null : round(scrollPadding),
    scrollLeft: round(node.scrollLeft),
    overflowX: style.overflowX,
    overflowY: style.overflowY,
    scrollable: node.scrollWidth > node.clientWidth,
    translate: getComputedStyle(card).translate,
  };
}
"""


def _strip(page, selector: str) -> dict[str, object]:
    return page.locator(selector).evaluate(_STRIP_GEOMETRY)


def _assert_strip_keeps_its_gutter(strip: dict[str, object], expected_axis: int) -> None:
    """A homepage strip must clip nothing its cards are allowed to do.

    ``overflow-x: auto`` makes the strip a clipping box on *both* axes, so the
    resting card has to sit far enough inside it that the border and focus ring stay
    drawn.  The strip pays for that with inline padding, and only keeps it if
    ``scroll-padding`` matches: ``scroll-snap-align: start`` aligns against the
    snapport, and a zero ``scroll-padding`` snaps the first card onto the padding
    edge, spending the whole gutter and putting the card back against the clip.
    """
    assert strip["overflowX"] == "auto"
    assert strip["scrollable"] is True
    assert strip["scrollLeft"] == 0, f"the strip opened part-scrolled: {strip}"

    # What a reader sees: the resting card must stand far enough inside the
    # clipping edge for the border and focus ring, and still on the page's vertical axis.
    assert strip["inset"] >= LIFT_PX, (
        f"the strip leaves no room for the {LIFT_PX}px gutter, so a"
        f"focused card is cropped on its left edge: {strip}"
    )
    assert round(float(strip["cardX"])) == expected_axis, (
        f"the resting card left the page's vertical axis: {strip}"
    )

    # How that room survives: the gutter is only kept if the snapport matches it.
    # Device-pixel snapping moves the strip's own edge by a fraction of a pixel.
    assert strip["scrollPaddingLeft"] == strip["paddingLeft"], (
        "scroll-padding must match the strip's inline padding, or scroll snapping "
        f"spends the gutter that keeps the card whole: {strip}"
    )
    assert strip["inset"] == pytest.approx(strip["paddingLeft"], abs=0.5), (
        f"the resting card is not at the strip's content edge: {strip}"
    )


def _assert_phone_row_swipes_without_arrows(page, row, card_selector: str, subject: str) -> None:
    """On a phone a homepage row is a plain swipe: one wide card, a peek, no arrows."""
    assert page.evaluate("document.documentElement.scrollWidth") == page.viewport_size["width"]
    assert row.evaluate("node => getComputedStyle(node).overflowX") == "auto"
    assert row.evaluate("node => node.scrollWidth > node.clientWidth")
    card_width = row.locator(card_selector).first.evaluate(
        "node => node.getBoundingClientRect().width"
    )
    row_width = row.evaluate("node => node.clientWidth")
    assert 0.85 * row_width <= card_width < row_width
    expect(page.get_by_role("button", name=f"Scroll {subject} left")).to_be_hidden()
    expect(page.get_by_role("button", name=f"Scroll {subject} right")).to_be_hidden()
    row.evaluate("node => { node.scrollLeft = node.clientWidth; }")
    assert row.evaluate("node => node.scrollLeft") > 0
    row.evaluate("node => { node.scrollLeft = 0; }")


def _state(locator) -> dict[str, object]:
    return locator.evaluate(
        """(node) => {
          const style = getComputedStyle(node);
          const cue = getComputedStyle(node, '::before');
          const rect = node.getBoundingClientRect();
          return {
            x: rect.x,
            y: rect.y,
            translate: style.translate,
            borderColor: style.borderTopColor,
            background: style.backgroundColor + ' ' + style.backgroundImage,
            cueContent: cue.content,
            cueOpacity: cue.opacity,
            cueBottom: cue.bottom,
            cueRight: cue.right,
            cueTranslate: cue.translate,
          };
        }"""
    )


def test_podcast_cards_and_controls_share_hover_and_keyboard_affordances(
    browser: Browser,
    live_server,
) -> None:
    context = browser.new_context(
        viewport={"width": 1440, "height": 900},
        has_touch=False,
        reduced_motion="no-preference",
    )
    page = context.new_page()
    response = page.goto(f"{live_server.url}/podcast", wait_until="networkidle")
    assert response is not None and response.status == 200

    card = page.locator("[data-podcast-episode]").first
    title = card.locator("h3 a")
    platform = page.locator(".podcast-seasons-top .filter-pill").first
    assert "interactive-card" in (card.get_attribute("class") or "")
    assert "interactive-lift" in (card.get_attribute("class") or "")

    card.scroll_into_view_if_needed()
    initial = _state(card)
    assert initial["cueContent"] == '"→"'
    assert initial["cueOpacity"] == "0"
    assert initial["cueTranslate"] == "none"
    assert float(str(initial["cueBottom"]).removesuffix("px")) > 0
    assert float(str(initial["cueRight"]).removesuffix("px")) > 0
    assert title.evaluate("node => getComputedStyle(node).textDecorationLine") == "none"

    resting_title_color = title.evaluate("node => getComputedStyle(node).color")
    card.scroll_into_view_if_needed()
    initial = _state(card)
    card.hover()
    page.wait_for_timeout(180)
    hovered = _state(card)
    # The one shared card answer: border and title colour only.  Nothing moves,
    # no fill or overlay appears, and the arrow stays for keyboard focus.
    assert hovered["translate"] == "none"
    assert (hovered["x"], hovered["y"]) == (initial["x"], initial["y"])
    assert hovered["background"] == initial["background"]
    assert hovered["borderColor"] != initial["borderColor"]
    assert hovered["cueOpacity"] == "0"
    assert title.evaluate("node => getComputedStyle(node).color") != resting_title_color
    assert title.evaluate("node => getComputedStyle(node).textDecorationLine") == "none"

    # Controls answer with a colour wash over their fill, never a shift.
    page.mouse.move(0, 0)
    platform.scroll_into_view_if_needed()
    resting_platform = _state(platform)
    platform.hover()
    page.wait_for_timeout(180)
    hovered_platform = _state(platform)
    assert hovered_platform["translate"] == "none"
    assert (hovered_platform["x"], hovered_platform["y"]) == (
        resting_platform["x"],
        resting_platform["y"],
    )
    assert hovered_platform["background"] != resting_platform["background"]

    page.mouse.move(0, 0)
    title.focus()
    page.wait_for_timeout(180)
    focused = _state(card)
    assert focused["cueOpacity"] == "1"
    assert focused["translate"] == "none"
    assert focused["borderColor"] == hovered["borderColor"]

    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    card.screenshot(path=SCREENSHOTS / "podcast-card-desktop-hover-focus.png")
    context.close()


def test_event_card_uses_the_same_bottom_right_cue(
    page: Page,
    live_server,
    stable_public_event_clock,
) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": 1440, "height": 900})
    response = page.goto(f"{live_server.url}/events", wait_until="networkidle")
    assert response is not None and response.status == 200

    card = page.locator(".event-item").first
    title = card.locator("h4 a")
    card.hover()
    page.wait_for_timeout(180)

    state = _state(card)
    assert state["cueContent"] == '"→"'
    assert state["cueOpacity"] == "0"
    assert state["translate"] == "none"
    assert title.evaluate("node => getComputedStyle(node).textDecorationLine") == "none"
    card.screenshot(path=SCREENSHOTS / "event-card-desktop-hover.png")


def test_homepage_cards_keep_the_viewport_aligned_and_use_the_static_cue(
    browser: Browser,
    live_server,
    homepage_course_catalog: None,
) -> None:
    # The shell gutter is --space-4 below 40rem and --space-5 from there.
    axis_by_width = {1440: 136, 1280: 56, 1024: 24, 768: 24, 390: 16}
    for width, height in ((1440, 900), (1280, 900), (1024, 800), (768, 1000), (390, 844)):
        context = browser.new_context(viewport={"width": width, "height": height})
        page = context.new_page()
        response = page.goto(f"{live_server.url}/", wait_until="networkidle")
        assert response is not None and response.status == 200
        assert page.evaluate("document.documentElement.scrollWidth") == width

        card = page.locator(".course-card").first
        link = card.locator(".course-link")
        featured = page.locator("[data-featured-course]")
        expected_axis = axis_by_width[width]
        assert round(featured.bounding_box()["x"]) == expected_axis
        assert round(card.bounding_box()["x"]) == expected_axis
        assert link.inner_text() == "View course"

        # Member stories stay a horizontal carousel with its gutter.
        _assert_strip_keeps_its_gutter(_strip(page, ".stories-scroller"), expected_axis)

        # The course catalogue is a horizontal carousel too (no grid): same room for
        # the gutter, same vertical axis as the featured panel.
        _assert_strip_keeps_its_gutter(_strip(page, ".catalog-scroller"), expected_axis)

        card.hover()
        page.wait_for_timeout(220)
        assert card.evaluate("node => getComputedStyle(node).translate") == "none"
        assert round(card.bounding_box()["x"]) == expected_axis
        link.focus()
        page.wait_for_timeout(220)
        assert card.evaluate("node => getComputedStyle(node).translate") == "none"

        state = _state(card)
        assert state["cueOpacity"] == "1"
        assert state["cueTranslate"] == "none"
        context.close()


def test_homepage_course_controls_page_only_the_course_row(
    page: Page, live_server, homepage_course_catalog: None
) -> None:
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(live_server.url)
    page.get_by_role("button", name="Keep analytics off").click()
    _assert_phone_row_swipes_without_arrows(
        page, page.get_by_role("group", name="Course catalogue"), ".course-card", "catalogue"
    )
    expect(page.locator("#courses").get_by_role("link", name="see all courses")).to_be_visible()
    # From the tablet tier up the row pages with the arrow pair under it.
    page.set_viewport_size({"width": 1024, "height": 800})
    courses = page.locator("#courses")
    spotlight = courses.locator("[data-featured-course]")
    row = courses.get_by_role("group", name="Course catalogue")
    previous = courses.get_by_role("button", name="Scroll catalogue left")
    next_button = courses.get_by_role("button", name="Scroll catalogue right")
    catalogue_link = courses.get_by_role("link", name="see all courses")
    stories = page.get_by_role("group", name="Member stories")

    assert row.evaluate("row => row.nextElementSibling.classList.contains('catalog-footer')")
    row_box = row.bounding_box()
    button_box = previous.bounding_box()
    link_box = catalogue_link.bounding_box()
    assert row_box and button_box and link_box
    assert button_box["y"] >= row_box["y"] + row_box["height"]
    assert link_box["x"] < button_box["x"]
    expect(spotlight.get_by_role("link", name="View the syllabus")).to_have_attribute(
        "href", "/courses/ai-dev-tools-zoomcamp#course-program"
    )
    expect(row.get_by_role("link", name="View course")).to_have_count(5)
    expect(row.locator('a[href="/courses/de-zoomcamp"]')).to_have_text("View course")
    expect(next_button).to_have_attribute("aria-controls", "catalog-scroller")
    expect(previous).to_be_disabled()
    expect(next_button).to_be_enabled()

    next_button.focus()
    spotlight_x = spotlight.evaluate("node => node.getBoundingClientRect().x")
    page.keyboard.press("Enter")
    expect(previous).to_be_enabled()
    assert row.evaluate("node => node.scrollLeft") > 0
    assert spotlight.evaluate("node => node.getBoundingClientRect().x") == spotlight_x
    assert stories.evaluate("node => node.scrollLeft") == 0

    row.evaluate("node => { node.scrollLeft = node.scrollWidth; }")
    expect(next_button).to_be_disabled()
    expect(next_button).to_be_focused()
    page.keyboard.press("Enter")
    expect(next_button).to_be_disabled()
    previous.click()
    expect(next_button).to_be_enabled()
    row.evaluate("node => { node.scrollLeft = 0; }")
    expect(previous).to_be_disabled()


def test_homepage_story_controls_page_only_the_story_row(
    page: Page, live_server, homepage_course_catalog: None
) -> None:
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(live_server.url)
    page.get_by_role("button", name="Keep analytics off").click()
    stories = page.get_by_role("group", name="Member stories")
    row = stories
    # Widened mobile card: almost the full content width, with a peek of next.
    _assert_phone_row_swipes_without_arrows(page, row, "figure.card", "member stories")
    # Quotes, bylines and links survive the widening.
    expect(stories.locator("blockquote").first).to_be_visible()
    expect(stories.locator("figcaption").first).to_be_visible()
    # From the tablet tier up the row pages with the arrow pair under it.
    page.set_viewport_size({"width": 1024, "height": 800})
    previous = page.get_by_role("button", name="Scroll member stories left")
    next_button = page.get_by_role("button", name="Scroll member stories right")
    courses = page.get_by_role("group", name="Course catalogue")

    assert row.evaluate("row => row.nextElementSibling.classList.contains('stories-footer')")
    row_box = row.bounding_box()
    button_box = previous.bounding_box()
    assert row_box and button_box
    assert button_box["y"] >= row_box["y"] + row_box["height"]
    # End-aligned under the cards: the pair sits on the row's right half.
    assert button_box["x"] > row_box["x"] + row_box["width"] / 2
    expect(next_button).to_have_attribute("aria-controls", "stories-scroller")
    expect(previous).to_be_disabled()
    expect(next_button).to_be_enabled()

    next_button.focus()
    page.keyboard.press("Enter")
    expect(previous).to_be_enabled()
    assert row.evaluate("node => node.scrollLeft") > 0
    assert courses.evaluate("node => node.scrollLeft") == 0

    row.evaluate("node => { node.scrollLeft = node.scrollWidth; }")
    expect(next_button).to_be_disabled()
    expect(next_button).to_be_focused()
    page.keyboard.press("Enter")
    expect(next_button).to_be_disabled()
    previous.click()
    expect(next_button).to_be_enabled()
    row.evaluate("node => { node.scrollLeft = 0; }")
    expect(previous).to_be_disabled()


def test_homepage_event_controls_page_only_the_event_row(
    page: Page, live_server, homepage_course_catalog: None
) -> None:
    _cached_published_records.cache_clear()
    now = timezone.now()
    for index in range(1, 5):
        Event.objects.create(
            content_id=uuid.uuid4(),
            public_id=9800 + index,
            slug=f"upcoming-event-{index}",
            title=f"Upcoming Event {index}: Building Production AI Pipelines",
            description="Practical walkthrough.",
            start_datetime=now + timedelta(days=index),
            end_datetime=now + timedelta(days=index, hours=1),
            status="upcoming",
            tags=["type:webinar"],
        )
    _cached_published_records.cache_clear()

    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(live_server.url)
    page.get_by_role("button", name="Keep analytics off").click()
    events = page.locator("#events")
    row = events.get_by_role("group", name="Upcoming events")
    _assert_phone_row_swipes_without_arrows(page, row, "article.home-event", "events")
    expect(events.get_by_role("link", name="see all events")).to_be_visible()
    # From the tablet tier up the row pages with the arrow pair under it.
    page.set_viewport_size({"width": 1024, "height": 800})
    previous = events.get_by_role("button", name="Scroll events left")
    next_button = events.get_by_role("button", name="Scroll events right")
    events_link = events.get_by_role("link", name="see all events")
    courses = page.get_by_role("group", name="Course catalogue")
    stories = page.get_by_role("group", name="Member stories")

    assert row.evaluate("row => row.nextElementSibling.classList.contains('events-footer')")
    row_box = row.bounding_box()
    button_box = previous.bounding_box()
    link_box = events_link.bounding_box()
    assert row_box and button_box and link_box
    assert button_box["y"] >= row_box["y"] + row_box["height"]
    assert link_box["x"] < button_box["x"]
    expect(row.locator("article.home-event")).to_have_count(4)
    expect(next_button).to_have_attribute("aria-controls", "events-scroller")
    expect(previous).to_be_disabled()
    expect(next_button).to_be_enabled()

    next_button.focus()
    page.keyboard.press("Enter")
    expect(previous).to_be_enabled()
    assert row.evaluate("node => node.scrollLeft") > 0
    assert courses.evaluate("node => node.scrollLeft") == 0
    assert stories.evaluate("node => node.scrollLeft") == 0

    row.evaluate("node => { node.scrollLeft = node.scrollWidth; }")
    expect(next_button).to_be_disabled()
    expect(next_button).to_be_focused()
    page.keyboard.press("Enter")
    expect(next_button).to_be_disabled()
    previous.click()
    expect(next_button).to_be_enabled()
    row.evaluate("node => { node.scrollLeft = 0; }")
    expect(previous).to_be_disabled()

    # Tablet (768px): two cards per view; desktop (1280px): three cards with the fourth reachable.
    page.set_viewport_size({"width": 768, "height": 900})
    page.wait_for_timeout(100)
    tablet_card = row.locator("article.home-event").first.evaluate(
        "node => node.getBoundingClientRect().width"
    )
    tablet_row = row.evaluate("node => node.clientWidth")
    assert 0.44 * tablet_row <= tablet_card <= 0.52 * tablet_row
    expect(next_button).to_be_enabled()

    page.set_viewport_size({"width": 1280, "height": 900})
    page.wait_for_timeout(100)
    desktop_card = row.locator("article.home-event").first.evaluate(
        "node => node.getBoundingClientRect().width"
    )
    desktop_row = row.evaluate("node => node.clientWidth")
    assert 0.30 * desktop_row <= desktop_card <= 0.35 * desktop_row
    expect(next_button).to_be_enabled()


def test_touch_and_reduced_motion_keep_layout_still_but_keyboard_cue_available(
    browser: Browser,
    live_server,
) -> None:
    reduced_context = browser.new_context(
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce",
    )
    reduced_page = reduced_context.new_page()
    reduced_page.goto(f"{live_server.url}/podcast", wait_until="networkidle")
    card = reduced_page.locator("[data-podcast-episode]").first
    title = card.locator("h3 a")

    card.hover()
    assert _state(card)["translate"] == "none"
    title.focus()
    focused = _state(card)
    assert focused["translate"] == "none"
    assert focused["cueOpacity"] == "1"
    card.screenshot(path=SCREENSHOTS / "podcast-card-mobile-reduced-motion-focus.png")
    reduced_context.close()

    touch_context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        is_mobile=True,
    )
    touch_page = touch_context.new_page()
    touch_page.goto(f"{live_server.url}/podcast", wait_until="networkidle")
    assert touch_page.evaluate("matchMedia('(hover: hover) and (pointer: fine)').matches") is False
    touch_card = touch_page.locator("[data-podcast-episode]").first
    assert _state(touch_card)["translate"] == "none"
    assert _state(touch_card)["cueOpacity"] == "0"
    touch_context.close()
