"""Browser contracts for the rebuilt podcast episode experience (issue #216)."""

from __future__ import annotations

import re
import struct
from typing import Any

import pytest
from playwright.sync_api import Browser, Page, expect

from content import catalogue

pytestmark = [pytest.mark.core]

# The reference catalogue's fully-populated episode: a video, chaptered
# timestamps, show-note links and guests with their own profile links, which is
# what this module measures.  Read every identifier off the record below rather
# than restating one corpus's episode.
REPRESENTATIVE = "synthetic-episode-one"


def _episode(slug: str) -> dict[str, Any]:
    """The published episode a test names, which the catalogue must hold."""

    record = catalogue.podcast(slug)
    assert record is not None, slug
    return record


def _person(key: str) -> dict[str, Any]:
    """The profile record a guest credit resolves to."""

    return catalogue.people_by_slug()[key]


def _first_seconds(episode: dict[str, Any]) -> int:
    first = next(entry for entry in episode["transcript"] if "sec" in entry)
    return int(first["sec"])


def _timestamp_href(episode: dict[str, Any]) -> str:
    """The first timestamp's link: this page, cued at that second (``?t=``)."""

    return f"?t={_first_seconds(episode)}"


def _embed(episode: dict[str, Any]) -> str:
    return f"https://www.youtube-nocookie.com/embed/{episode['video']['id']}?enablejsapi=1&rel=0"


# A stand-in for the YouTube embed that speaks the IFrame API's message
# protocol: it answers "listening", reports its time and state, and records
# every seek command, so the page's player wiring is exercised offline.
FAKE_EMBED = """<html><body><script>
var state = {t: 0, s: -1, r: 1, seeks: []};
var cue = location.search.match(/start=(\\d+)/);
if (cue) { state.t = +cue[1]; }
function send(message) { parent.postMessage(JSON.stringify(message), '*'); }
function info() {
  send({event: 'infoDelivery', info: {
    currentTime: state.t, playerState: state.s, duration: 600, playbackRate: state.r
  }});
}
var ticking = false;
window.addEventListener('message', function (event) {
  var data = JSON.parse(event.data);
  if (data.event === 'listening' && !ticking) {
    ticking = true;
    state.s = 1;
    send({event: 'onReady'});
    setInterval(function () { if (state.s === 1) { state.t += 0.5; } info(); }, 250);
  }
  if (data.event === 'command') {
    if (data.func === 'seekTo') { state.t = data.args[0]; state.seeks.push(data.args[0]); }
    if (data.func === 'playVideo') { state.s = 1; }
    if (data.func === 'pauseVideo') { state.s = 2; }
    if (data.func === 'setPlaybackRate') { state.r = data.args[0]; }
    send({event: 'onStateChange', info: state.s});
    info();
  }
});
</script></body></html>"""


def _wait_for_embed(page: Page, condition: str) -> None:
    """Wait until the stand-in YouTube frame's state meets ``condition``."""

    frame = next(frame for frame in page.frames if "youtube-nocookie" in frame.url)
    frame.wait_for_function(f"() => {condition}")


def _silent_wav(seconds: int, rate: int = 4000) -> bytes:
    """A silent 8-bit mono WAV ``seconds`` long: the episode's audio, offline."""

    frames = b"\x80" * (seconds * rate)
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(frames))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate, 1, 8)
        + b"data"
        + struct.pack("<I", len(frames))
    )
    return header + frames


def _stub_audio(page: Page) -> None:
    """Serve the episode's audio file as silence of the episode's length."""

    episode = _episode(REPRESENTATIVE)
    body = _silent_wav(int(episode["duration_seconds"]))
    page.route(
        "https://anchor.fm/**",
        lambda route: route.fulfill(
            status=200,
            content_type="audio/wav",
            body=body,
            headers={"Accept-Ranges": "bytes"},
        ),
    )


def _settle_analytics_preferences(page: Page) -> None:
    dialog = page.get_by_role("dialog", name="Optional analytics")
    if dialog.is_visible():
        dialog.get_by_role("button", name="Keep analytics off").click()


def _stub_video_provider(page: Page) -> None:
    """Keep the browser suite offline while exercising the rendered iframe contract."""

    page.route(
        "https://www.youtube-nocookie.com/**",
        lambda route: route.fulfill(status=200, content_type="text/html", body=FAKE_EMBED),
    )


def _assert_no_horizontal_overflow(page: Page) -> None:
    dimensions = page.evaluate(
        """() => ({
          viewport: document.documentElement.clientWidth,
          content: document.documentElement.scrollWidth,
        })"""
    )
    assert dimensions["content"] <= dimensions["viewport"], dimensions


def test_episode_sections_player_and_guest_links_are_keyboard_reachable(
    page: Page,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    _stub_video_provider(page)
    _stub_audio(page)
    page.goto(f"{live_server.url}{episode['public_path']}", wait_until="networkidle")
    _settle_analytics_preferences(page)

    expect(page.locator("#episode-heading")).to_have_text(episode["title"])
    # The player bar: one round play button, and nothing fetched from YouTube
    # or the audio host until the reader asks.
    play = page.get_by_role("button", name=f"Play {episode['title']}")
    expect(play).to_be_visible()
    expect(page.locator("iframe")).to_have_count(0)
    expect(page.locator("[data-player] audio")).to_have_count(0)
    expect(page.locator("[data-mode='audio']")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-player-video]")).to_be_hidden()
    # One reading column, no tabs: every section is on the page in order.
    expect(page.get_by_role("tab")).to_have_count(0)
    for heading in ("What we talked about", "Chapters"):
        expect(page.get_by_role("heading", level=2, name=heading)).to_be_visible()
    # The transcript is its own page, one link away.
    expect(page.get_by_role("link", name="Read the transcript →")).to_have_attribute(
        "href", f"{episode['public_path']}/transcript"
    )
    guests = episode["guest_profiles"]
    expect(page.locator(".episode-guests .person-chip-name").first).to_have_text(guests[0]["name"])
    # Every guest's "About" block carries their own profile links, labelled.
    links = page.locator(".person-about-links a[target='_blank']")
    expect(links).to_have_count(sum(len(_person(guest["key"])["links"]) for guest in guests))
    if links.count():
        assert links.first.inner_text().strip(), "a guest link names where it goes"
    expect(page.locator(".chapter-link").first).to_have_attribute("href", _timestamp_href(episode))
    _assert_no_horizontal_overflow(page)


def _audio_time(page: Page) -> float:
    return page.evaluate("document.querySelector('[data-player] audio').currentTime")


def test_the_bar_plays_seeks_changes_speed_switches_to_video_and_docks(
    page: Page,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    _stub_video_provider(page)
    _stub_audio(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{live_server.url}{episode['public_path']}", wait_until="networkidle")
    _settle_analytics_preferences(page)
    card = page.locator("[data-player]")
    dock = page.locator("[data-player-dock]")
    docked = re.compile(r"\bis-docked\b")
    title = page.locator("[data-player-title]")
    time = page.locator("[data-player-time]")

    # Play: the episode's audio file plays and the clock runs.
    page.get_by_role("button", name=f"Play {episode['title']}").click()
    expect(card).to_have_class(re.compile(r"\bis-playing\b"))
    expect(time).not_to_have_text(re.compile(r"^00:00 /"), timeout=10_000)
    expect(page.get_by_role("button", name=f"Pause {episode['title']}")).to_be_visible()

    # A chapter seeks the audio in place and is marked as the one playing.
    target = page.locator("#timestamps .chapter-row").nth(3)
    seconds = int(float(target.get_attribute("data-chapter-start") or "0"))
    target.locator("a").click()
    page.wait_for_function(
        "(s) => document.querySelector('[data-player] audio').currentTime >= s", arg=seconds
    )
    page.wait_for_function(
        "(s) => { const row = document.querySelector('.chapter-row.is-current');"
        " return row && Number(row.dataset.chapterStart) === s; }",
        arg=seconds,
    )
    expect(title).to_have_text(target.get_attribute("data-chapter-title") or "")

    # Chapter clicks can scroll the player out of view. Return to the inline
    # bar before measuring its scrub track and checking its title visibility.
    dock.scroll_into_view_if_needed()
    expect(card).not_to_have_class(docked)
    scrub = page.locator("[data-player-scrub]")
    box = scrub.bounding_box()
    assert box is not None
    page.mouse.click(box["x"] + box["width"] * 0.75, box["y"] + box["height"] / 2)
    duration = page.evaluate("document.querySelector('[data-player] audio').duration")
    assert abs(_audio_time(page) - duration * 0.75) < 15, (_audio_time(page), duration)
    # A tick marks each chapter start on the bar.
    expect(page.locator("[data-player-ticks] [data-tick]")).to_have_count(
        page.locator("#timestamps .chapter-row").count()
    )
    # Each tick is named for its chapter, and the inline bar does not repeat
    # the episode's title (the H1 above says it); only the dock shows it.
    second = page.locator("#timestamps .chapter-row").nth(1)
    expect(page.locator("[data-player-ticks] [data-tick]").nth(1)).to_contain_text(
        second.get_attribute("data-chapter-title") or ""
    )
    expect(title).to_be_hidden()

    # Speed: 1x, 1.25x, 1.5x, 2x, then round again; the scrub bar keeps its
    # length whatever the speed's label.
    speed = page.locator("[data-player-speed]")
    expect(speed).to_have_text("1×")
    widths = set()
    for label in ("1.25×", "1.5×", "2×", "1×", "1.25×"):
        widths.add(round(scrub.bounding_box()["width"], 1))
        speed.click()
        expect(speed).to_have_text(label)
    widths.add(round(scrub.bounding_box()["width"], 1))
    assert len(widths) == 1, widths
    assert page.evaluate("document.querySelector('[data-player] audio').playbackRate") == 1.25

    # Video opens the recording under the bar at the same place and speed,
    # and the bar drives it.
    at = _audio_time(page)
    page.locator("[data-mode='video']").click()
    expect(page.locator("[data-mode='video']")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("[data-player-video]")).to_be_visible()
    player = page.locator("#podcast-video-player")
    expect(player).to_have_attribute("src", re.compile(rf"&autoplay=1&start={int(at)}$"))
    assert page.evaluate("document.querySelector('[data-player] audio').paused")
    _wait_for_embed(page, "state.r === 1.25")
    first = page.locator("#timestamps .chapter-row").nth(1)
    first_seconds = int(float(first.get_attribute("data-chapter-start") or "0"))
    first.locator("a").click()
    _wait_for_embed(page, f"state.seeks.indexOf({first_seconds}) >= 0")
    expect(time).to_contain_text(f"0{first_seconds // 60}:")

    # Back to audio: the picture folds away and the audio takes up the place.
    page.locator("[data-mode='audio']").click()
    expect(page.locator("[data-player-video]")).to_be_hidden()
    page.wait_for_function(
        "(s) => { const a = document.querySelector('[data-player] audio');"
        " return !a.paused && a.currentTime >= s; }",
        arg=first_seconds,
    )

    # Scrolled away while playing, the same bar docks; closing puts it back.
    dock.scroll_into_view_if_needed()
    expect(card).not_to_have_class(docked)
    page.locator("#guests").scroll_into_view_if_needed()
    expect(card).to_have_class(docked)
    expect(title).to_be_visible()
    page.get_by_role("button", name="Close the docked player").click()
    expect(card).not_to_have_class(docked)


def test_a_t_link_opens_the_page_with_the_player_cued_there(
    page: Page,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    _stub_video_provider(page)
    _stub_audio(page)
    page.goto(f"{live_server.url}{episode['public_path']}?t=95", wait_until="networkidle")
    _settle_analytics_preferences(page)
    expect(page.locator("[data-player-time]")).to_contain_text("01:35 /")
    cued = page.locator("#timestamps .chapter-row").nth(1)
    expect(page.locator("[data-player-title]")).to_have_text(
        cued.get_attribute("data-chapter-title") or ""
    )
    page.get_by_role("button", name=f"Play {episode['title']}").click()
    page.wait_for_function("() => document.querySelector('[data-player] audio').currentTime >= 95")


def test_the_transcript_page_searches_and_its_times_play_the_episode(
    page: Page,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    _stub_video_provider(page)
    _stub_audio(page)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{live_server.url}{episode['public_path']}/transcript", wait_until="networkidle")
    _settle_analytics_preferences(page)

    expect(page.get_by_role("heading", level=1, name="Transcript")).to_be_visible()
    expect(page.get_by_role("link", name="Download (.txt)")).to_be_visible()
    # The page scrolls as a page: the conversation sits in no scrolling box.
    assert (
        page.evaluate(
            "getComputedStyle(document.querySelector('[data-transcript-body]')).overflowY"
        )
        == "visible"
    )
    total = page.locator("[data-transcript-line]").count()
    word = next(
        word
        for entry in episode["transcript"]
        if entry.get("line")
        for word in entry["line"].split()
        if len(word) > 5 and word.isalpha()
    )
    search = page.get_by_role("searchbox", name="Search the transcript")
    search.fill(word)
    count = page.locator("[data-transcript-count]")
    expect(count).to_contain_text("match")
    expect(page.locator("[data-transcript-body] mark").first).to_be_visible()
    visible = page.locator("[data-transcript-line]:not([hidden])").count()
    assert 0 < visible <= total
    search.fill("zzzz-no-such-words")
    expect(count).to_have_text("0 matches")
    search.fill("")
    expect(page.locator("[data-transcript-line]:not([hidden])")).to_have_count(total)

    # A time in the conversation plays the episode from there, in place, and
    # the player marks the chapter it falls in.
    time_link = page.locator("[data-transcript-body] a.transcript-time-link").nth(5)
    seconds = int(time_link.get_attribute("data-seconds") or "0")
    time_link.click()
    page.wait_for_function(
        "(s) => { const a = document.querySelector('[data-player] audio');"
        " return a && a.currentTime >= s; }",
        arg=seconds,
    )
    expect(page.locator("[data-chapter-start].is-current")).to_have_count(1)
    # No chapter rail: the conversation is the episode page's one column.
    expect(page.locator(".transcript-rail")).to_have_count(0)
    # The conversation opens on its first part; "Load more" shows the rest.
    more = page.get_by_role("button", name="Load more")
    if total > 40:
        expect(page.locator("[data-transcript-line]").last).to_be_hidden()
        while more.is_visible():
            more.click()
    expect(more).to_be_hidden()
    expect(page.locator("[data-transcript-line]").last).to_be_visible()
    # Scrolled down while playing, the bar docks at the foot of the screen.
    page.locator("[data-transcript-line]").last.scroll_into_view_if_needed()
    expect(page.locator("[data-player]")).to_have_class(re.compile(r"\bis-docked\b"))
    _assert_no_horizontal_overflow(page)


def test_chapters_fold_past_eight(
    page: Page,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    _stub_video_provider(page)
    page.goto(f"{live_server.url}{episode['public_path']}", wait_until="networkidle")
    _settle_analytics_preferences(page)

    rows = page.locator("#timestamps .chapter-row")
    total = rows.count()
    more = page.locator("[data-chapters-more]")
    if total > 10:
        # The script folds the list past the eighth chapter and offers the rest.
        expect(rows.nth(7)).to_be_visible()
        expect(rows.nth(8)).to_be_hidden()
        expect(more).to_have_text(f"Show all {total} chapters")
        more.click()
        expect(rows.nth(total - 1)).to_be_visible()
        expect(rows.nth(8).locator("a")).to_be_focused()
    else:
        expect(more).to_have_count(0)
        expect(rows.nth(total - 1)).to_be_visible()


def test_timestamp_and_section_links_remain_native_without_javascript(
    browser: Browser,
    live_server,
) -> None:
    episode = _episode(REPRESENTATIVE)
    context = browser.new_context(
        java_script_enabled=False,
        viewport={"width": 320, "height": 800},
        reduced_motion="reduce",
    )
    page = context.new_page()
    _stub_video_provider(page)
    try:
        response = page.goto(
            f"{live_server.url}{episode['public_path']}",
            wait_until="domcontentloaded",
        )
        assert response is not None and response.status == 200
        expect(page.locator("#overview-heading")).to_have_count(1)
        expect(page.locator("#timestamps-heading")).to_have_count(1)
        expect(page.locator("#transcript-heading")).to_have_count(0)
        expect(page.locator("#overview")).to_be_visible()
        # No JavaScript ran, so nothing is folded: every chapter shows.
        expect(page.locator("#timestamps")).to_be_visible()
        expect(page.locator("#timestamps .chapter-row").last).to_be_visible()
        expect(page.locator("[data-chapters-more]")).to_be_hidden()
        expect(page.locator("#timestamps .chapter-link").first).to_have_attribute(
            "href", _timestamp_href(episode)
        )
        # Without JavaScript the play button is a plain link to the YouTube
        # watch page, and the bar's controls stay hidden.
        expect(page.locator("#podcast-video-player")).to_have_count(0)
        expect(page.locator("[data-player-play]")).to_have_attribute(
            "href", f"https://www.youtube.com/watch?v={episode['video']['id']}"
        )
        expect(page.locator("[data-player-scrub]")).to_be_hidden()
        expect(page.locator("[data-player-speed]")).to_be_hidden()
        expect(page.locator("[data-player-mode]")).to_be_hidden()
        _assert_no_horizontal_overflow(page)
    finally:
        context.close()
