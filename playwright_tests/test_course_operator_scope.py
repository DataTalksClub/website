"""Browser verification for per-course Studio operator scope (desktop + mobile)."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.contrib.auth import get_user_model
from playwright.sync_api import expect

from courses.models import Cohort, Course
from courses.services.operator_scopes import grant_course_operator_scope
from playwright_tests.test_studio_foundation import authenticated_cookie

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOT_DIR = Path(".tmp/course-operator-scope-screenshots")


@pytest.mark.parametrize("width,height", [(360, 800), (390, 844), (1440, 900), (1920, 1080)])
def test_scoped_operator_courses_and_launch_layout(page, live_server, width, height):
    sma_course = Course.objects.create(
        slug=f"sma-zoomcamp-{width}",
        title="Stock Markets Analytics Zoomcamp",
    )
    de_course = Course.objects.create(
        slug=f"de-zoomcamp-{width}",
        title="Data Engineering Zoomcamp",
    )
    sma_cohort = Cohort.objects.create(
        course=sma_course,
        slug=f"sma-zoomcamp-2026-{width}",
        identifier="2026",
        title="Stock Markets Analytics Zoomcamp 2026",
        description="SMA 2026",
        year=2026,
        visible=True,
    )
    de_cohort = Cohort.objects.create(
        course=de_course,
        slug=f"de-zoomcamp-2026-{width}",
        identifier="2026",
        title="Data Engineering Zoomcamp 2026",
        description="DE 2026",
        year=2026,
        visible=True,
    )
    user = get_user_model().objects.create_user(
        username=f"scoped-op-{width}",
        email=f"scoped-op-{width}@example.com",
        is_active=True,
        is_staff=False,
    )
    grant_course_operator_scope(user, sma_course)
    authenticated_cookie(page, live_server, user)

    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": width, "height": height})

    # 1. Studio Courses list
    page.goto(live_server.url + "/studio/courses")
    banner = page.get_by_role("button", name="Keep analytics off")
    if banner.is_visible():
        banner.click()
        expect(banner).to_be_hidden()

    expect(page.get_by_text(sma_cohort.title)).to_be_visible()
    expect(page.get_by_text(de_cohort.title)).to_have_count(0)
    expect(page.get_by_role("link", name="CloudWatch")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.screenshot(
        path=str(SCREENSHOT_DIR / f"studio-courses-{width}px.png"),
        full_page=True,
    )

    # 2. Studio Course Launch
    page.goto(live_server.url + "/studio/course-launch/")
    expect(page.get_by_role("heading", name="Course announcements")).to_be_visible()
    expect(page.get_by_text("Create course with announcement templates")).to_have_count(0)
    expect(page.get_by_text("Announcement templates")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
    page.screenshot(
        path=str(SCREENSHOT_DIR / f"studio-course-launch-{width}px.png"),
        full_page=True,
    )
