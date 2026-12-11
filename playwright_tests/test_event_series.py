"""Core browser journey for public EventSeries pages and event series badges."""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from community_base.events.models import VISIBILITY_PUBLIC, Event, EventHost, EventSeries, Host
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models.learner_profile import LearnerProfile
from events.queries import _cached_published_records

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]


def _seed_series_fixture() -> tuple[EventSeries, Event, Event]:
    _cached_published_records.cache_clear()
    now = timezone.now()
    series = EventSeries.objects.create(
        name="Modern Data Engineering: Free Live Sessions",
        slug="modern-data-engineering",
        description=(
            "Six free live sessions by Alexey Grigorev on what data engineers do, "
            "what employers ask for in 2027, interviews, and portfolio projects."
        ),
        cadence="none",
        is_active=True,
        visibility=VISIBILITY_PUBLIC,
    )
    host = Host.objects.create(
        name="Alexey Grigorev",
        slug="alexey-grigorev-pw",
        external_ref="alexey-grigorev",
    )
    upcoming = Event.objects.create(
        content_id=uuid.uuid4(),
        public_id=9477,
        slug="forward-deployed-engineering-in-data",
        title="Forward Deployed Engineering in Data",
        description="Forward deployed engineers put data and AI systems into production.",
        start_datetime=now + timedelta(days=10),
        end_datetime=now + timedelta(days=10, hours=1),
        status="upcoming",
        tags=["type:webinar"],
        event_series=series,
        series_position=1,
    )
    past = Event.objects.create(
        content_id=uuid.uuid4(),
        public_id=9481,
        slug="what-does-a-data-engineer-do",
        title="What Does a Data Engineer Do?",
        description="A practical walkthrough of real data engineering job postings.",
        start_datetime=now - timedelta(days=4),
        end_datetime=now - timedelta(days=4, hours=-1),
        status="completed",
        tags=["type:webinar"],
        event_series=series,
        series_position=2,
    )
    EventHost.objects.create(event=upcoming, host=host, position=0, role="speaker")
    EventHost.objects.create(event=past, host=host, position=0, role="speaker")
    _cached_published_records.cache_clear()
    return series, upcoming, past


def test_event_series_core_journey_desktop_and_mobile(page: Page, live_server) -> None:
    series, upcoming, past = _seed_series_fixture()
    from allauth.socialaccount.models import SocialApp
    from django.contrib.sites.models import Site
    from django.core.cache import cache

    cache.delete("available_providers")
    site = Site.objects.get_current()
    for provider, name in (("google", "Google"), ("github", "GitHub"), ("slack", "Slack")):
        app, _ = SocialApp.objects.get_or_create(
            provider=provider,
            defaults={"name": name, "client_id": f"{provider}-id", "secret": f"{provider}-sec"},
        )
        app.sites.add(site)
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    )
    screenshots_dir = Path(".tmp/event-series-review")
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    # Desktop (1280x800)
    page.set_viewport_size({"width": 1280, "height": 800})
    page.goto(f"{live_server.url}/events/series/{series.slug}", wait_until="networkidle")

    expect(page.get_by_role("heading", level=1, name=series.name)).to_be_visible()
    register = page.get_by_test_id("series-register-cta")
    expect(register).to_be_visible()
    expect(register).to_have_text("Register for all sessions")
    # The registration form lives in the shared modal: the button opens it.
    expect(page.locator("dialog#series-register-dialog")).not_to_be_visible()
    page.screenshot(path=str(screenshots_dir / "series-closed.png"), full_page=False)
    register.click()
    series_dialog = page.locator("dialog#series-register-dialog")
    expect(series_dialog).to_be_visible()
    expect(series_dialog.get_by_role("heading", name="Register for all sessions")).to_be_visible()
    assert series_dialog.evaluate("d => d.matches(':modal')")
    # The shared unified form: the social logins on top, "or", the email form.
    expect(series_dialog.get_by_role("button", name="Continue with Google")).to_be_visible()
    expect(series_dialog.get_by_role("button", name="Continue with GitHub")).to_be_visible()
    expect(series_dialog.get_by_role("button", name="Continue with Slack")).to_be_visible()
    # The no-JS path: the Sign in link in the dialog goes to the login page,
    # coming back to this series.
    expect(series_dialog.get_by_role("link", name="Sign in")).to_have_attribute(
        "href", f"{reverse('login')}?next=%2Fevents%2Fseries%2F{series.slug}"
    )
    expect(series_dialog.locator("form.series-register-email")).to_be_visible()
    page.screenshot(path=str(screenshots_dir / "series-dialog.png"), full_page=False)
    # Esc closes the modal and gives focus back to the Register trigger.
    page.keyboard.press("Escape")
    expect(series_dialog).not_to_be_visible()
    expect(register).to_be_focused()
    expect(page.get_by_test_id("series-upcoming-section")).to_contain_text(upcoming.title)
    expect(page.get_by_test_id("series-past-section")).to_contain_text(past.title)
    page.screenshot(path=str(screenshots_dir / "series-desktop.png"), full_page=True)

    # Navigate to upcoming event and verify series badge links back
    page.get_by_role("link", name=upcoming.title).first.click()
    page.wait_for_load_state("networkidle")
    expect(page.get_by_role("heading", level=1, name=upcoming.title)).to_be_visible()
    series_chip = page.get_by_test_id("event-series-chip")
    expect(series_chip).to_be_visible()
    expect(series_chip).to_have_attribute("href", f"/events/series/{series.slug}")
    page.screenshot(path=str(screenshots_dir / "event-detail-badge-desktop.png"), full_page=False)

    # Mobile (360x800) — check no horizontal overflow on series page and event detail
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(f"{live_server.url}/events/series/{series.slug}", wait_until="networkidle")
    overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, f"Horizontal overflow on 360px mobile: {overflow}px"
    page.screenshot(path=str(screenshots_dir / "series-mobile-360.png"), full_page=True)

    # Click through to /events and verify series badge on event card with zero overflow/overlap
    page.goto(f"{live_server.url}/events", wait_until="networkidle")
    list_chip = page.get_by_test_id("event-series-chip").first
    expect(list_chip).to_be_visible()
    list_overflow = page.evaluate(
        "() => document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert list_overflow <= 1, f"Horizontal overflow on /events 360px mobile: {list_overflow}px"
    chip_box = list_chip.bounding_box()
    card_box = list_chip.locator("xpath=ancestor::article[1]").bounding_box()
    assert chip_box is not None and card_box is not None
    assert chip_box["x"] + chip_box["width"] <= card_box["x"] + card_box["width"] + 1
    page.screenshot(path=str(screenshots_dir / "events-list-badge-mobile-360.png"), full_page=False)


def test_signed_in_series_registration_design_and_cancel(page: Page, live_server) -> None:
    series, upcoming, _past = _seed_series_fixture()
    member = get_user_model().objects.create_user(
        username="synthetic-series-member", email="synthetic-series-member@example.test"
    )
    EmailAddress.objects.create(user=member, email=member.email, verified=True)
    LearnerProfile.objects.create(user=member, about_me="Study data engineering")
    client = Client()
    client.force_login(member)
    cookie = settings.SESSION_COOKIE_NAME
    page.context.add_cookies(
        [
            {"name": cookie, "value": client.cookies[cookie].value, "url": live_server.url},
            {"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url},
        ]
    )
    series_url = f"{live_server.url}/events/series/{series.slug}"
    page.goto(series_url)
    page.get_by_test_id("series-register-cta").click()
    series_dialog = page.locator("dialog#series-register-dialog")
    expect(series_dialog).to_be_visible()
    series_dialog.get_by_role("button", name="Register for all sessions").click()
    expect(page.get_by_test_id("series-registration-active")).to_be_visible()
    skip = page.get_by_role("button", name=f"Skip this session: {upcoming.title}")
    expect(skip).to_be_visible()

    screenshots_dir = Path(".tmp/event-series-review")
    screenshots_dir.mkdir(parents=True, exist_ok=True)
    for width, height in ((1440, 900), (1920, 1080), (390, 844), (360, 800)):
        page.set_viewport_size({"width": width, "height": height})
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(
            path=str(screenshots_dir / f"series-registered-{width}.png"), full_page=True
        )
        if width in (1440, 360):
            page.screenshot(
                path=str(screenshots_dir / f"series-registered-{width}x{height}-viewport.png")
            )

    skip.click()
    expect(page.get_by_test_id("series-upcoming-section")).to_contain_text("Skipped")
    page.get_by_role("button", name="Cancel series registration").click()
    expect(page.get_by_test_id("series-register-cta")).to_be_visible()
    expect(page.get_by_test_id("series-registration-active")).to_have_count(0)
