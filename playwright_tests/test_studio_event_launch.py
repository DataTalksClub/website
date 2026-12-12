"""Browser walkthrough of event launch and its attendee and moderation links."""

from __future__ import annotations

from pathlib import Path

import pytest
from community_base.events.models import EventRegistration, EventSeries
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page, expect

from accounts.studio_test_support import make_studio_user
from courses.models.learner_profile import ensure_learner_profile
from events.identity import canonical_detail_path
from events.tests.cohort_fixtures import make_event

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SHOTS = Path(".tmp/b7a61c38/screenshots")
VIDEO = "https://www.youtube.com/watch?v=abcDeFG1234"


def _fits_page(page: Page) -> None:
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )


def _snapshot(page: Page, label: str, width: int, scheme: str) -> None:
    _fits_page(page)
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SHOTS / f"{label}-{width}-{scheme}.png", full_page=True)


@pytest.mark.parametrize("width", (360, 390, 1440, 1920))
@pytest.mark.parametrize("scheme", ("light", "dark"))
def test_event_page_studio_launch_browser_journey(page: Page, live_server, width, scheme) -> None:
    event = make_event(
        "MediaGen practice session for building and evaluating generative media workflows",
        description=(
            "Bring a question about your project. "
            "[Ask a question](https://qna.dtcdev.click/r/synthetic) or "
            "[review the course guide](https://example.invalid/guide)."
        ),
        fields={
            "description_html": (
                '<p>Bring a question about your project. <a href="https://qna.dtcdev.click/r/synthetic">'
                'Ask a question</a> or <a href="https://example.invalid/guide">review the course'
                " guide</a>.</p>"
            )
        },
    )
    series = EventSeries.objects.create(name="MediaGen practice sessions")
    event.event_series = series
    event.series_position = 1
    event.save(update_fields=("event_series", "series_position"))
    EventRegistration.objects.create(
        event=event,
        original_email="attendee@example.invalid",
        normalized_email="attendee@example.invalid",
        status=EventRegistration.Status.CONFIRMED,
    )
    operator = make_studio_user(username="synthetic-launch-operator", roles=("site_admin",))
    profile = ensure_learner_profile(operator)
    profile.dark_mode = scheme == "dark"
    profile.save(update_fields=["dark_mode"])
    client = Client()
    client.force_login(operator)
    page.context.add_cookies(
        [{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}]
    )
    page.set_viewport_size({"width": width, "height": 850 if width < 600 else 1000})
    page.emulate_media(color_scheme=scheme)
    event_path = canonical_detail_path(event)
    page.goto(f"{live_server.url}{event_path}")
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
    expect(page.locator("a[href*='qna.dtcdev.click']")).to_have_count(0)
    expect(page.get_by_role("link", name="review the course guide")).to_have_attribute(
        "href", "https://example.invalid/guide"
    )
    page.get_by_role("link", name="Open in Studio").click()
    expect(page.locator("body")).to_have_attribute("data-dark-mode", str(profile.dark_mode).lower())

    url = page.get_by_role("textbox", name="YouTube URL")
    button = page.get_by_role("button", name="Save and email attendees")
    expect(page.locator("main .cta-primary")).to_have_count(1)
    expect(page.locator("h1")).to_have_text(event.title)
    expect(page.locator("main time").first).to_contain_text("Europe/Berlin")
    expect(url).to_have_attribute("required", "")
    assert url.bounding_box()["height"] >= 44
    assert button.bounding_box()["height"] >= 44
    url.focus()
    expect(url).to_be_focused()
    _snapshot(page, "studio-focus", width, scheme)

    invalid = "https://youtube.com.example.invalid/watch?v=abcDeFG1234&" + "long" * 24
    url.fill(invalid)
    button.click()
    expect(page.get_by_role("alert")).to_contain_text("Enter an HTTPS YouTube")
    expect(url).to_have_value(invalid)
    expect(url).to_be_focused()
    _snapshot(page, "studio-error", width, scheme)

    url.fill("https://www.youtube.com/live/abcDeFG1234")
    button.click()
    result = page.locator(".event-launch-result")
    expect(result).to_contain_text("Launch email batch queued.")
    expect(result.get_by_role("link")).to_have_attribute("href", VIDEO)
    _snapshot(page, "studio-confirmation", width, scheme)

    page.get_by_role("link", name="Manage Q&A").click()
    expect(page.get_by_role("heading", level=1)).to_contain_text(event.title)
    _snapshot(page, "studio-qna", width, scheme)

    # The attendee's view: an upcoming event shows its join and Q&A links
    # only to a confirmed registrant (owner, 2026-12-11), so the operator
    # takes a seat (with the address the seat lookup reads) before reading
    # the page as an attendee.
    operator.email = "launch-operator@example.invalid"
    operator.save(update_fields=["email"])
    EventRegistration.objects.create(
        event=event,
        user=operator,
        original_email=operator.email,
        normalized_email=operator.email,
        status=EventRegistration.Status.CONFIRMED,
    )
    page.goto(f"{live_server.url}{event_path}")
    join = reverse("public-event-join", args=[event.public_id])
    expect(page.locator(f"a[href='{join}']").first).to_be_visible()
    current = page.request.get(f"{live_server.url}{join}", max_redirects=0)
    assert current.status == 302
    assert current.headers["location"] == VIDEO
    qna = page.get_by_test_id("event-qna-link")
    expect(qna).to_be_visible()
    _snapshot(page, "attendee-event", width, scheme)
    qna.click()
    expect(page.locator("#qna-text")).to_be_visible()
    event_header = page.locator(".qna-event")
    title_box = event_header.get_by_role("link").bounding_box()
    date_box = event_header.locator("time").bounding_box()
    assert title_box is not None and date_box is not None
    assert date_box["y"] >= title_box["y"] + title_box["height"]
    assert date_box["x"] == title_box["x"]
    expect(event_header).not_to_contain_text("·")
    _snapshot(page, "attendee-qna", width, scheme)
