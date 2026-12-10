"""Studio "Signup events": a cohort's kickoff and series, in a real browser.

Desktop and 360px mobile: one primary action (Save), no
horizontal overflow, the accessibility gate, and screenshots for the design
review (intake 19573163).
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from community_base.events.models import Event, EventSeries
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from accounts.models import User
from accounts.studio_test_support import grant_studio_role
from event_registrants.models import CohortSignupEvents
from events.identity import create_event_identity
from playwright_tests.accessibility_support import assert_accessible_page
from test_support.course_catalog import make_cohort, make_family
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/studio-signup-events")


def _event(title: str, days: int) -> Event:
    starts = timezone.now() + timedelta(days=days)
    return create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title=title,
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
        source_repository="synthetic/studio-signup-events",
        source_revision="r1",
        source_key=title,
        event_type="webinar",
        status="upcoming" if days > 0 else "completed",
    )


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1440, "height": 900}, "desktop"),
        ({"width": 360, "height": 800}, "mobile"),
    ],
)
def test_signup_events_page_has_one_primary_action_and_fits(
    page: Page, live_server, viewport: ViewportSize, suffix: str
) -> None:
    cohort = make_cohort(make_family("synthetic-zoomcamp", "Synthetic Zoomcamp"), 2027)
    series = EventSeries.objects.create(name="Synthetic Zoomcamp live sessions", cadence="none")
    kickoff = _event("Synthetic Zoomcamp 2027 launch stream", 12)
    for position, (title, days) in enumerate(
        [
            ("Synthetic Zoomcamp 2027 launch stream", None),
            ("Office hours: building your first pipeline end to end", 19),
            ("Office hours: orchestration and scheduling", 26),
            ("Last year's recap session", -30),
        ],
        start=1,
    ):
        event = kickoff if days is None else _event(title, days)
        Event.objects.filter(pk=event.pk).update(event_series=series, series_position=position)
    CohortSignupEvents.objects.create(cohort=cohort, kickoff_event=kickoff, event_series=series)

    operator = User.objects.create_user(
        username="synthetic-operator", email="operator@example.com", is_staff=True
    )
    grant_studio_role(operator, "course_operator")
    client = Client()
    client.force_login(operator)
    page.set_viewport_size(viewport)
    page.context.add_cookies(
        [{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}]
    )
    page.goto(f"{live_server.url}/studio/courses/{cohort.slug}/signup-events/")

    expect(page.locator("h1")).to_have_text("Signup events")
    expect(page.locator("main .cta-primary")).to_have_count(1)
    expect(page.locator("main .cta-primary")).to_have_text("Save")
    expect(page.locator(".row-list .list-row")).to_have_count(3)
    expect(page.get_by_text("1 linked event skipped")).to_be_visible()
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0, f"horizontal overflow of {overflow}px"
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
        expect(preferences).to_be_hidden()
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"{suffix}.png", full_page=True)
    assert_accessible_page(page, f"studio signup events {suffix}")
