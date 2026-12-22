"""The Agent Evaluation Tool Finder in a browser: filtering, the address, near misses."""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from core.tests.test_agent_eval_tool_finder import _publish

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

PATH = "/tools/agent-evaluation-tool-finder/"
VIEWPORTS = (
    ({"width": 390, "height": 844}, "phone-390"),
    ({"width": 1440, "height": 900}, "desktop-1440"),
    ({"width": 1920, "height": 1080}, "wide-1920"),
)
SCREENSHOTS = Path(".tmp/screenshots/agent-eval-tool-finder")


def _open(page: Page, live_server, query: str = "") -> None:
    page.goto(f"{live_server.url}{PATH}{query}")
    expect(page.get_by_role("heading", level=1)).to_be_visible()
    page.get_by_role("button", name="Close without changing").or_(
        page.get_by_text("Close without changing")
    ).first.click()


def _visible_tools(page: Page) -> list[str]:
    return page.locator("[data-finder-tool]:visible .finder-tool-name").all_inner_texts()


def test_default_list_renders_without_javascript(browser: Browser, live_server) -> None:
    _publish()
    context = browser.new_context(java_script_enabled=False)
    page = context.new_page()
    page.goto(f"{live_server.url}{PATH}?criteria=tool-calling")
    # Without the script the list is complete, whatever the address says, and
    # the controls that would do nothing are not shown.
    assert _visible_tools(page) == ["Alpha", "Beta", "Gamma"]
    expect(page.locator("[data-finder-form]")).to_be_hidden()
    expect(page.get_by_text("The criteria filter needs JavaScript.")).to_be_visible()
    expect(page.get_by_role("link", name="Register for LLM Zoomcamp (free)")).to_be_visible()
    context.close()


def test_ticking_criteria_filters_and_updates_the_address(page: Page, live_server) -> None:
    _publish()
    _open(page, live_server)
    assert _visible_tools(page) == ["Alpha", "Beta", "Gamma"]
    expect(page.get_by_text("The criteria filter needs JavaScript.")).to_be_hidden()
    expect(page.get_by_role("heading", name="All 3 tools")).to_be_visible()

    page.get_by_label("Tool-calling accuracy measurement").check()
    assert _visible_tools(page) == ["Alpha", "Gamma"]
    assert page.url.endswith(f"{PATH}?criteria=tool-calling")
    expect(page.get_by_role("heading", name="2 of 3 tools match")).to_be_visible()
    expect(page.locator("#tool-alpha [data-finder-match]")).to_have_text("Tool-calling accuracy ✓")

    page.get_by_role("button", name="Hosted", exact=True).click()
    assert _visible_tools(page) == ["Gamma"]
    assert page.url.endswith(f"{PATH}?deployment=hosted&criteria=tool-calling")
    expect(page.locator("#tool-gamma [data-finder-match]")).to_have_text(
        "Hosted ✓ · Tool-calling accuracy ✓"
    )

    page.get_by_role("button", name="Clear criteria").click()
    assert _visible_tools(page) == ["Alpha", "Beta", "Gamma"]
    assert page.url.endswith(PATH)
    expect(page.locator("#tool-alpha [data-finder-match]")).to_be_hidden()


def test_a_preset_address_opens_with_its_criteria_ticked(page: Page, live_server) -> None:
    _publish()
    _open(page, live_server, "?deployment=open-source&criteria=tool-calling,custom-metrics")
    expect(page.get_by_label("Tool-calling accuracy measurement")).to_be_checked()
    expect(page.get_by_label("Custom metrics and evaluators")).to_be_checked()
    expect(page.get_by_label("Runs evals against my own test dataset")).not_to_be_checked()
    expect(page.get_by_role("button", name="Open source", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    assert _visible_tools(page) == ["Alpha", "Gamma"]
    # A campaign tag on the link survives the first change.
    _open(page, live_server, "?criteria=tool-calling&utm_source=newsletter")
    page.get_by_label("Custom metrics and evaluators").check()
    assert page.url.endswith("?criteria=custom-metrics,tool-calling&utm_source=newsletter")


def test_no_match_shows_the_closest_tools_and_names_what_each_lacks(
    page: Page, live_server
) -> None:
    _publish()
    # No tool is hosted and fully free: Gamma's cloud is a free tier.
    _open(page, live_server, "?deployment=hosted&criteria=fully-free")
    expect(page.get_by_role("heading", name="No tool matches all 2 criteria")).to_be_visible()
    assert _visible_tools(page) == ["Alpha", "Beta", "Gamma"]
    expect(page.locator("#tool-alpha [data-finder-match]")).to_have_text("No hosted version")
    expect(page.locator("#tool-beta [data-finder-match]")).to_have_text(
        "Free tier of a paid platform"
    )
    expect(page.locator("#tool-gamma [data-finder-match]")).to_have_text(
        "Free tier of a paid platform"
    )
    expect(page.locator("[data-finder-status]")).to_contain_text("Closest matches: 3 tools")

    # Only the nearest tools are listed: with tool calling added, Beta is two short.
    page.get_by_label("Tool-calling accuracy measurement").check()
    assert _visible_tools(page) == ["Alpha", "Gamma"]

    # A single criterion no documentation states still lists tools, never a blank page.
    _open(page, live_server, "?criteria=ab-testing")
    expect(page.get_by_role("heading", name="No tool matches that criterion")).to_be_visible()
    assert _visible_tools(page) == ["Alpha", "Beta", "Gamma"]
    expect(page.locator("#tool-beta [data-finder-match]")).to_have_text("No A/B testing")


@pytest.mark.parametrize(("viewport", "name"), VIEWPORTS)
def test_page_fits_every_width(page: Page, live_server, viewport, name) -> None:
    _publish()
    page.set_viewport_size(viewport)
    _open(page, live_server, "?criteria=tool-calling")
    page.locator("#tool-alpha summary").click()
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)
