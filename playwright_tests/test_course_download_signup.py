"""Course worksheets off the course page; the Weekly confirm page (intake c2cfa8fb).

Owner 2026-12-09: the "<Course> Roadmap Tracker" card is gone from every
course page ("please remove that from the course pages"); the worksheets keep
their course for the /resources catalogue.  Screenshots of every view land in
``.tmp/course-download/`` for the design review.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from accounts.models import CourseInterestSignup
from accounts.tests.test_course_interest import publish
from content.tests.test_download_worksheets import _worksheet
from courses.models import Course, RegistrationCampaign
from test_support.course_catalog import make_cohort

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SHOTS = Path(__file__).resolve().parents[1] / ".tmp" / "course-download"


def _shot(page: Page, name: str, *, locator=None) -> None:
    SHOTS.mkdir(parents=True, exist_ok=True)
    target = locator if locator is not None else page
    if locator is None:
        page.screenshot(path=SHOTS / name, full_page=True)
    else:
        target.screenshot(path=SHOTS / name)


def _settle(page: Page) -> None:
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
        expect(preferences).to_be_hidden()


def _go_dark(page: Page) -> None:
    page.locator("#dark-mode-toggle").first.click()
    expect(page.locator("body.dark-mode")).to_have_count(1)


def _no_overflow(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def _seed() -> Course:
    family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
    cohort = make_cohort(family, 2026, project_count=1)
    RegistrationCampaign.objects.create(
        slug="ml-zoomcamp", title=family.title, current_course=cohort
    )
    publish(
        {
            "ml-zoomcamp-roadmap-tracker": _worksheet(
                title="Machine Learning Roadmap Tracker",
                lead=(
                    "Eight modules that take you from a first model to one you can "
                    "deploy and monitor. Use it next to the free ML Zoomcamp."
                ),
                course_slug="ml-zoomcamp",
            )
        }
    )
    return family


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width,height,label", [(1440, 900, "desktop"), (360, 800, "mobile")])
def test_confirm_page_asks_before_subscribing(
    page: Page, live_server, width, height, label, theme
) -> None:
    from accounts.services import course_interest

    _seed()
    download = course_interest.resolve_download("ml-zoomcamp-roadmap-tracker")
    token = course_interest.submit(download, email="probe@example.com", consent=True)
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{live_server.url}{reverse('course_interest_confirm')}?token={token}")
    _settle(page)
    if theme == "dark":
        _go_dark(page)
    expect(page.get_by_role("heading", name="Confirm your subscription")).to_be_visible()
    expect(page.get_by_role("button", name="Yes, subscribe me")).to_be_visible()
    expect(page.locator("body")).not_to_contain_text("probe@example.com")
    _no_overflow(page)
    _shot(page, f"confirm-{label}-{theme}.png")
    assert CourseInterestSignup.objects.get().confirmed_at is None


@pytest.mark.parametrize("width,height,label", [(1440, 900, "desktop"), (360, 800, "mobile")])
def test_course_pages_have_no_tracker_chapter(
    page: Page, live_server, width, height, label
) -> None:
    _seed()
    de = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
    make_cohort(de, 2026, project_count=1)
    publish(
        {
            "ml-zoomcamp-roadmap-tracker": _worksheet(
                title="Machine Learning Roadmap Tracker", course_slug="ml-zoomcamp"
            ),
            "data-engineering-roadmap-tracker": _worksheet(
                title="Data Engineering Roadmap Tracker", course_slug="de-zoomcamp"
            ),
        }
    )
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    for slug in ("ml-zoomcamp", "de-zoomcamp"):
        response = page.goto(f"{live_server.url}{reverse('course_family', args=[slug])}")
        assert response is not None and response.status == 200
        _settle(page)
        expect(page.locator("#download, .family-download")).to_have_count(0)
        expect(page.get_by_role("heading", name="Roadmap Tracker")).to_have_count(0)
        expect(page.get_by_role("link", name="Get the tracker")).to_have_count(0)
        expect(page.locator('a[href*="-roadmap-tracker"]')).to_have_count(0)
        expect(page.locator('form[action*="/resources/"]')).to_have_count(0)
        _no_overflow(page)
        _shot(page, f"{slug}-without-tracker-{label}.png")
