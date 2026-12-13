"""Signed-in home: a "Your courses" row is a list row, not a card.

Owner feedback 2026-12-09: "this is not a card (home page authenticated) but it
stands out on the hover over".  The hovered row shifted two pixels up and left
(the shared lift) while its neighbours stayed put.  Hover now answers only with
the shared clickable colour change (indigo title, soft indigo rule): nothing
moves, no fill appears, and the countdown is separated from the deadline it
follows by the line's own " · ".
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models.cohort import Enrollment
from courses.models.homework import Homework, HomeworkState
from test_support.course_catalog import make_cohort, make_family

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/member-home-rows")

_ROW_STATE = """(node) => {
  const style = getComputedStyle(node);
  const rect = node.getBoundingClientRect();
  const title = node.querySelector('.course-link');
  return {
    x: rect.x,
    y: rect.y,
    translate: style.translate,
    background: style.backgroundColor + ' ' + style.backgroundImage,
    shadow: style.boxShadow,
    title: getComputedStyle(title).color,
    cue: getComputedStyle(node, '::before').opacity,
  };
}"""


def _sign_in(page: Page, live_server, user) -> None:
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


def _enrol(member, slug: str, title: str) -> None:
    year = timezone.now().year
    cohort = make_cohort(
        make_family(slug, title),
        year,
        start_date=date(year, 1, 6),
        homework_count=2,
        module_titles=("Module one", "Module two"),
    )
    Enrollment.objects.create(student=member, course=cohort)
    Homework.objects.filter(course=cohort).update(
        state=HomeworkState.OPEN.value,
        due_date=timezone.now() + timedelta(days=5, hours=2),
    )


def test_a_hovered_course_row_does_not_move_or_turn_into_a_card(page: Page, live_server) -> None:
    member = get_user_model().objects.create_user(
        username="rows@example.invalid", email="rows@example.invalid"
    )
    _enrol(member, "ml-zoomcamp", "ML Zoomcamp")
    _enrol(member, "agents-course", "Production AI Agents")
    _sign_in(page, live_server, member)

    page.set_viewport_size({"width": 1440, "height": 900})
    response = page.goto(f"{live_server.url}/", wait_until="networkidle")
    assert response is not None and response.status == 200
    keep_off = page.get_by_role("button", name="Keep analytics off")
    if keep_off.count():
        keep_off.click()

    rows = page.locator(".your-course-row")
    expect(rows).to_have_count(2)
    first, second = rows.nth(0), rows.nth(1)
    first.scroll_into_view_if_needed()
    page.mouse.move(1, 1)
    page.wait_for_timeout(200)
    resting = first.evaluate(_ROW_STATE)
    neighbour = second.evaluate(_ROW_STATE)
    assert resting["cue"] == "1", "the row keeps its arrow in view at rest"
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.get_by_role("region", name="Your courses").screenshot(
        path=SCREENSHOTS / "your-courses-desktop-rest.png"
    )

    first.hover()
    page.wait_for_timeout(300)
    hovered = first.evaluate(_ROW_STATE)
    assert hovered["translate"] == "none"
    assert (hovered["x"], hovered["y"]) == (resting["x"], resting["y"])
    assert hovered["x"] == neighbour["x"], "the hovered row left the list's column"
    assert hovered["background"] == resting["background"]
    assert hovered["shadow"] == resting["shadow"]
    assert hovered["title"] != resting["title"], "the title answers the pointer"
    page.get_by_role("region", name="Your courses").screenshot(
        path=SCREENSHOTS / "your-courses-desktop-hover.png"
    )

    # Keyboard focus keeps a visible ring on the row's link and never moves the row.
    page.mouse.move(1, 1)
    link = first.locator(".course-link")
    link.focus()
    # Reach the link from the keyboard so the browser treats it as :focus-visible.
    page.keyboard.press("Shift+Tab")
    page.keyboard.press("Tab")
    page.wait_for_timeout(200)
    focused = first.evaluate(_ROW_STATE)
    assert focused["translate"] == "none"
    assert (focused["x"], focused["y"]) == (resting["x"], resting["y"])
    assert link.evaluate("node => node.matches(':focus-visible')")
    assert float(link.evaluate("node => parseFloat(getComputedStyle(node).outlineWidth)")) >= 2

    # "… 00:59 · 5 days 2 hours left": inline countdown with trailing separator on .deadline-stamp.
    countdown = first.locator(".time-left.time-left--inline")
    expect(countdown).to_have_text(re.compile(r"^\d+ (days?|hours?|minutes?)\b.* left$"))
    assert countdown.evaluate("node => getComputedStyle(node).display") == "inline"
    assert "·" in first.locator(".deadline-stamp").evaluate(
        "node => getComputedStyle(node, '::after').content"
    )
