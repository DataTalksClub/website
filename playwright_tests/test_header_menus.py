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
from django.conf import settings
from django.test import Client
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models.learner_profile import LearnerProfile

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/header-menus")


def _sign_in(page: Page, live_server, user: User) -> None:
    client = Client()
    client.force_login(user)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )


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


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    (({"width": 1440, "height": 900}, "desktop"), ({"width": 390, "height": 844}, "mobile")),
)
def test_the_account_menu_switches_the_theme_on_the_account(
    page: Page,
    live_server,
    viewport: dict[str, int],
    suffix: str,
) -> None:
    page.set_viewport_size(viewport)
    email = f"menu-theme-{suffix}@example.invalid"
    member = User.objects.create_user(username=email, email=email)
    LearnerProfile.objects.create(user=member, dark_mode=False)
    _sign_in(page, live_server, member)

    page.goto(live_server.url)
    page.locator('summary[aria-label="Account menu"]').click()
    toggle = page.locator("#account-theme-toggle")
    expect(toggle).to_be_visible()
    expect(toggle).to_have_attribute("aria-pressed", "false")

    toggle.click()
    expect(page.locator("body")).to_have_attribute("data-dark-mode", "true")
    expect(toggle).to_have_attribute("aria-pressed", "true")
    expect(toggle.locator(".user-menu-theme-state")).to_have_text("On")
    # The menu stays open for a second switch.
    expect(page.locator("details.user-menu")).to_have_attribute("open", "")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"account-menu-dark-{suffix}.png")
    assert LearnerProfile.objects.get(user=member).dark_mode is True

    # The account is the store: the next page is served dark.
    page.reload()
    expect(page.locator("body")).to_have_attribute("data-dark-mode", "true")

    page.locator('summary[aria-label="Account menu"]').click()
    page.locator("#account-theme-toggle").click()
    expect(page.locator("body")).to_have_attribute("data-dark-mode", "false")
    assert LearnerProfile.objects.get(user=member).dark_mode is False
