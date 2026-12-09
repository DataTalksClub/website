"""The course download chapter: a direct PDF link and the optional Weekly signup (intake c2cfa8fb).

Screenshots of every view land in ``.tmp/course-download/`` for the design review.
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
def test_download_chapter_signup_and_states(
    page: Page, live_server, settings, width, height, label, theme
) -> None:
    # The course page's own card (PDF + Weekly form) is the rollout fallback
    # drawn while the Resources catalogue is off; on, it links /resources/<slug>.
    settings.DOWNLOADS_CATALOG_ENABLED = False
    settings.DOWNLOADS_GATE_LEGACY_PDF = False
    family = _seed()
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    response = page.goto(f"{live_server.url}{reverse('course_family', args=[family.slug])}")
    assert response is not None and response.status == 200
    _settle(page)

    chapter = page.locator("#download")
    expect(chapter.get_by_role("heading", name="Machine Learning Roadmap Tracker")).to_be_visible()
    pdf = chapter.get_by_role("link", name="Download the PDF")
    expect(pdf).to_have_attribute("href", "/resources/ml-zoomcamp-roadmap-tracker.pdf")
    consent = chapter.get_by_role("checkbox")
    expect(consent).not_to_be_checked()
    # One primary action per page: the chapter's buttons are secondary.
    assert chapter.locator(".cta-primary").count() == 0
    for control in (
        pdf,
        chapter.get_by_role("button", name="Subscribe"),
        chapter.get_by_label("Email"),
    ):
        assert control.bounding_box()["height"] >= 44
    assert chapter.locator(".form-check").bounding_box()["height"] >= 44
    # The confirmation email is sent at once; Weekly only after it is confirmed
    # (intake ac98c9c5).  The hint wraps inside the form, never past it.
    hint = chapter.locator(".download-interest-actions .field-hint")
    expect(hint).to_have_text("We'll email you a link to confirm. Weekly starts after you confirm.")
    form_box, hint_box = chapter.locator("form").bounding_box(), hint.bounding_box()
    assert hint_box["x"] >= form_box["x"] - 1
    assert hint_box["x"] + hint_box["width"] <= form_box["x"] + form_box["width"] + 1
    if theme == "dark":
        _go_dark(page)
    _no_overflow(page)
    chapter.scroll_into_view_if_needed()
    _shot(page, f"chapter-{label}-{theme}.png", locator=chapter)

    # The PDF needs nothing: no form, no cookie, no email.
    fetched = page.request.get(f"{live_server.url}/resources/ml-zoomcamp-roadmap-tracker.pdf")
    assert fetched.status == 200 and fetched.headers["content-type"] == "application/pdf"

    # No consent: the browser keeps the form; the server refuses it too.
    chapter.get_by_label("Email").fill("reader@example.com")
    chapter.get_by_role("button", name="Subscribe").click()
    expect(page).to_have_url(f"{live_server.url}/courses/ml-zoomcamp")
    assert not CourseInterestSignup.objects.exists()

    consent.check()
    chapter.get_by_label("Email").fill("not-an-address@")
    page.evaluate("document.querySelector('.download-interest-form').noValidate = true")
    chapter.get_by_role("button", name="Subscribe").click()
    expect(page.get_by_role("alert")).to_contain_text("Enter a valid email address")
    # The error sits under the field it names.
    expect(page.locator(".field").get_by_role("alert")).to_have_count(1)
    expect(page.get_by_role("link", name="Download the PDF without subscribing")).to_be_visible()
    _no_overflow(page)
    _shot(page, f"retry-{label}-{theme}.png")

    page.get_by_label("Email").fill("reader@example.com")
    page.get_by_role("checkbox").check()
    page.get_by_role("button", name="Subscribe").click()
    expect(page.get_by_role("heading", name="Check your inbox")).to_be_visible()
    expect(page.locator("body")).not_to_contain_text("reader@example.com")
    _no_overflow(page)
    _shot(page, f"sent-{label}-{theme}.png")
    row = CourseInterestSignup.objects.get()
    assert (row.course_slug, row.confirmed_at) == ("ml-zoomcamp", None)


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
def test_de_page_has_no_tracker_chapter(page: Page, live_server, width, height, label) -> None:
    """The owner pulled the DE tracker off /courses/de-zoomcamp (intake 49497d1f)."""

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
    response = page.goto(f"{live_server.url}{reverse('course_family', args=[de.slug])}")
    assert response is not None and response.status == 200
    _settle(page)
    expect(page.locator("#download, .family-download")).to_have_count(0)
    expect(page.get_by_role("heading", name="Data Engineering Roadmap Tracker")).to_have_count(0)
    expect(page.locator('a[href*="/resources/data-engineering-roadmap-tracker"]')).to_have_count(0)
    expect(page.locator('form[action*="/resources/"]')).to_have_count(0)
    expect(page.locator('a[href*="/resources/"]')).to_have_count(0)
    _no_overflow(page)
    _shot(page, f"de-without-tracker-{label}.png")

    # Another course keeps its worksheet chapter, linking its resource page.
    page.goto(f"{live_server.url}{reverse('course_family', args=['ml-zoomcamp'])}")
    chapter = page.locator("#download")
    expect(chapter.get_by_role("heading", name="Machine Learning Roadmap Tracker")).to_be_visible()
    expect(chapter.get_by_role("link", name="Get the tracker")).to_have_attribute(
        "href", "/resources/ml-zoomcamp-roadmap-tracker"
    )
