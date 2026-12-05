"""Masthead menus: switching between open groups, and the account theme row.

Two pieces of owner feedback on the header:

* With one navigation group open (clicked), pointing at another group should
  switch to it, the way a desktop menu bar behaves.  Left/Right does the same
  from the keyboard.
* A signed-in member's account dropdown carries a "Dark mode" switch, since
  the masthead theme pill is only shown to signed-out visitors.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/header-menus")


def _group(page: Page, label: str):
    return page.locator(".nav-group-toggle").filter(has_text=label)


def test_hovering_another_group_switches_the_open_menu(page: Page, live_server) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(live_server.url)

    learn, community, read = (_group(page, label) for label in ("Learn", "Community", "Read"))

    # Hover alone never opens the first panel.
    community.hover()
    expect(community).to_have_attribute("aria-expanded", "false")

    learn.click()
    expect(learn).to_have_attribute("aria-expanded", "true")

    community.hover()
    expect(community).to_have_attribute("aria-expanded", "true")
    expect(learn).to_have_attribute("aria-expanded", "false")
    expect(page.locator(".nav-group.is-open")).to_have_count(1)

    read.hover()
    expect(read).to_have_attribute("aria-expanded", "true")
    expect(community).to_have_attribute("aria-expanded", "false")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / "hover-switch-desktop.png")

    # Closing with Escape ends the menu-bar mode: hover opens nothing again.
    page.keyboard.press("Escape")
    expect(read).to_have_attribute("aria-expanded", "false")
    learn.hover()
    expect(learn).to_have_attribute("aria-expanded", "false")


def test_arrow_keys_move_an_open_menu_to_the_neighbouring_group(page: Page, live_server) -> None:
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(live_server.url)

    learn, community = _group(page, "Learn"), _group(page, "Community")

    learn.focus()
    page.keyboard.press("Enter")
    expect(learn).to_have_attribute("aria-expanded", "true")

    page.keyboard.press("ArrowRight")
    expect(community).to_be_focused()
    expect(community).to_have_attribute("aria-expanded", "true")
    expect(learn).to_have_attribute("aria-expanded", "false")

    page.keyboard.press("ArrowLeft")
    expect(learn).to_be_focused()
    expect(learn).to_have_attribute("aria-expanded", "true")

    # With nothing open, the arrows only move focus.
    page.keyboard.press("Escape")
    page.keyboard.press("ArrowRight")
    expect(community).to_be_focused()
    expect(community).to_have_attribute("aria-expanded", "false")
