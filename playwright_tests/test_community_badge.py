from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

VIEWPORTS = (
    ({"width": 360, "height": 800}, "phone-360"),
    ({"width": 1440, "height": 900}, "desktop-1440"),
    ({"width": 1920, "height": 1080}, "wide-1920"),
)
SCREENSHOTS = Path(".tmp/screenshots/community-badge")


@pytest.mark.parametrize(("viewport", "name"), VIEWPORTS)
def test_badge_page_fits_every_width(page: Page, live_server, viewport, name) -> None:
    # The test settings drop WhiteNoise, which serves root_static in production.
    badge = Path("core/root_static/images/badges/dtc-community-member.svg")
    page.route(
        "**/images/badges/*.svg",
        lambda route: route.fulfill(body=badge.read_bytes(), content_type="image/svg+xml"),
    )
    page.set_viewport_size(viewport)
    page.goto(f"{live_server.url}/badge")
    expect(page.get_by_role("heading", level=1)).to_be_visible()
    page.get_by_role("button", name="Close without changing").or_(
        page.get_by_text("Close without changing")
    ).first.click()
    expect(page.get_by_role("button", name="Copy HTML")).to_be_visible()
    expect(page.get_by_role("button", name="Copy Markdown")).to_be_visible()
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)
