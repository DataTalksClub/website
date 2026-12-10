"""The Resources catalogue in a browser (intakes 97facc21, a4b29400).

Seeds the worksheets from a DataTalksClub/content checkout when
``DOWNLOADS_CONTENT_CHECKOUT`` names one (the design review's captures use the
real seven trackers), else from synthetic worksheets.  Screenshots of every
view land in ``.tmp/downloads-catalog/``.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from community_base.mail.models import EmailDelivery
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import CourseInterestSignup
from accounts.tests.test_course_interest import publish
from content.tests.test_download_worksheets import _worksheet
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from courses.models.pending_registration import PendingCourseRegistration

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SHOTS = Path(__file__).resolve().parents[1] / ".tmp" / "downloads-catalog"
DE = "data-engineering-roadmap-tracker"
VIEWPORTS = [(1440, 900, "desktop"), (820, 1180, "tablet"), (360, 800, "mobile")]
#: Course family titles for the synthetic database (the site's family names).
FAMILIES = {
    "de-zoomcamp": "Data Engineering Zoomcamp",
    "ml-zoomcamp": "Machine Learning Zoomcamp",
    "mlops-zoomcamp": "MLOps Zoomcamp",
    "llm-zoomcamp": "LLM Zoomcamp",
    "ai-dev-tools-zoomcamp": "AI Dev Tools Zoomcamp",
    "production-ai-agents-generative-media": "Production AI Agents for Generative Media",
    "sma-zoomcamp": "Stock Markets Analytics Zoomcamp",
}


def _worksheets() -> dict[str, dict]:
    checkout = os.environ.get("DOWNLOADS_CONTENT_CHECKOUT", "")
    if checkout:
        folder = Path(checkout) / "downloads"
        return {
            path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
            for path in sorted(folder.glob("*.yaml"))
        }
    return {
        DE: _worksheet(
            title="Data Engineering Roadmap Tracker",
            course_slug="de-zoomcamp",
            category="Data engineering",
        ),
        "ml-zoomcamp-roadmap-tracker": _worksheet(
            title="ML Zoomcamp Roadmap Tracker",
            course_slug="ml-zoomcamp",
            category="Machine learning",
        ),
        "standalone-checklist": _worksheet(title="Standalone Checklist"),
    }


def _seed() -> dict[str, dict]:
    for slug, title in FAMILIES.items():
        Course.objects.create(slug=slug, title=title)
    family = Course.objects.get(slug="de-zoomcamp")
    cohort = Cohort.objects.create(
        course=family,
        slug="de-zoomcamp-2027",
        title="Data Engineering Zoomcamp 2027",
        description="x",
        year=2027,
        start_date=timezone.localdate() + timedelta(days=40),
    )
    RegistrationCampaign.objects.create(
        slug="de-zoomcamp", title=family.title, current_course=cohort, is_active=True
    )
    sheets = _worksheets()
    publish(sheets)
    return sheets


def _settle(page: Page) -> None:
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
        expect(preferences).to_be_hidden()


def _theme(page: Page, theme: str) -> None:
    if theme == "dark":
        page.locator("#dark-mode-toggle").first.click()
        expect(page.locator("body.dark-mode")).to_have_count(1)


def _check(page: Page, name: str) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), name
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SHOTS / name, full_page=True)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width,height,label", VIEWPORTS)
def test_catalogue_detail_and_download(
    page: Page, live_server, monkeypatch, width, height, label, theme
) -> None:
    monkeypatch.setattr("courses.email_validation.email_domain_has_mx", lambda email: True)
    sheets = _seed()
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")

    page.goto(f"{live_server.url}/resources?utm_source=pw")
    expect(page).to_have_url(f"{live_server.url}/resources?utm_source=pw")
    _settle(page)
    _theme(page, theme)
    expect(page.get_by_role("heading", level=1)).to_have_text("Resources")
    for sheet in sheets.values():
        expect(page.get_by_role("link", name=sheet["title"], exact=True)).to_be_visible()
    _check(page, f"index-{label}-{theme}.png")

    # One column: the lede, the worksheet's counts and its first blocks as
    # real text, the form.  No full module list, no meta line; one primary
    # action.
    de = sheets[DE]
    page.get_by_role("link", name=de["title"], exact=True).click()
    expect(page).to_have_url(f"{live_server.url}/resources/{DE}")
    expect(page.get_by_role("heading", level=1)).to_have_text(de["title"])
    expect(page.locator(".resource-block")).to_have_count(min(2, len(de["modules"])))
    expect(page.locator(".resource-block").first).to_contain_text(de["modules"][0]["checks"][0])
    expect(page.locator("main img")).to_have_count(0)
    expect(page.locator("main")).not_to_contain_text("A detail from the PDF")
    for module in de["modules"][2:]:
        expect(page.locator("main")).not_to_contain_text(module["title"])
    expect(page.locator("main")).not_to_contain_text("Free PDF ·")
    expect(page.locator("main")).not_to_contain_text("certificate")
    expect(page.locator(".resource-form")).to_contain_text("Confirm your email to get the PDF.")
    enroll = page.get_by_label("Add me to the next cohort of Data Engineering Zoomcamp")
    newsletter = page.get_by_label("Subscribe to the newsletter")
    expect(enroll).to_be_checked()
    expect(newsletter).not_to_be_checked()
    assert page.locator(".cta-primary").count() == 1
    download = page.get_by_role("button", name="Send confirmation email")
    assert download.bounding_box()["height"] >= 44
    # The ticked box's tick is anchored on the middle of its square (and
    # translated by half its own size).
    centre = enroll.evaluate(
        """box => {
          const square = box.getBoundingClientRect();
          const after = getComputedStyle(box, "::after");
          const width = parseFloat(after.width), height = parseFloat(after.height);
          // The ::after's offsets are from the padding box, inside the border.
          const own = getComputedStyle(box);
          const left = parseFloat(after.left) + parseFloat(own.borderLeftWidth);
          const top = parseFloat(after.top) + parseFloat(own.borderTopWidth);
          return [square.width, square.height, left, top, width, height];
        }"""
    )
    assert abs(centre[2] - centre[0] / 2) < 1.5 and abs(centre[3] - centre[1] / 2) < 1.5, centre
    _check(page, f"detail-{label}-{theme}.png")

    # Without the newsletter box: refused, the error names the box.
    page.get_by_label("Email").fill("reader@example.com")
    page.get_by_label("Full name").fill("Reader Person")
    # The shared country combobox, by keyboard alone.
    country = page.locator("[data-country-combobox-input]")
    country.focus()
    expect(page.locator("[data-country-combobox-panel]")).to_be_visible()
    country.fill("Germ")
    page.keyboard.press("Enter")
    expect(country).to_have_value("Germany")
    expect(page.locator("[data-country-combobox-panel]")).to_be_hidden()
    page.locator("[name=role]").select_option("data_engineer")
    download.click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    expect(page.locator("body")).to_contain_text("Tick this box to get the download.")
    assert not PendingCourseRegistration.objects.exists()
    _check(page, f"detail-error-{label}-{theme}.png")

    page.get_by_label("Subscribe to the newsletter").check()
    page.get_by_role("button", name="Send confirmation email").click()
    # The onboarding questionnaire comes next (issue #670); the reply never
    # carries the file, only the one emailed link's confirmation does.
    page.wait_for_url("**/onboarding/download/")
    assert page.locator("a[href*='/file?token=']").count() == 0
    page.get_by_label("Who are you?").fill("A synthetic reader")
    page.get_by_label("What do you do?").fill("Synthetic reading")
    page.get_by_label("Where do you work or study?").fill("Synthetic University")
    page.get_by_role("button", name="Get the worksheet", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Check your email")
    _check(page, f"ready-{label}-{theme}.png")
    assert not PendingCourseRegistration.objects.exists()
    assert not CourseInterestSignup.objects.exists()

    # The emailed onboarding link: confirm, registered for the cohort, the file.
    delivery = EmailDelivery.objects.filter(
        purpose="onboarding-verify", recipient_email="reader@example.com"
    ).latest("pk")
    confirm_url = delivery.context_data["confirm_url"]
    page.goto(f"{live_server.url}{confirm_url[confirm_url.index('/onboarding/') :]}")
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_have_text("Your email is confirmed")
    link = page.get_by_role("link", name="Download the worksheet")
    expect(link).to_be_visible()
    assert page.locator(".cta-primary").count() == 1
    assert CourseRegistration.objects.get().campaign.slug == "de-zoomcamp"
    _check(page, f"confirmed-{label}-{theme}.png")
    fetched = page.request.get(f"{live_server.url}{link.get_attribute('href')}")
    assert fetched.status == 200 and fetched.body().startswith(b"%PDF")
    assert "no-store" in fetched.headers["cache-control"]


@pytest.mark.parametrize("width,height,label", VIEWPORTS)
def test_a_resource_without_an_eligible_cohort_still_asks_for_contact_fields(
    page: Page, live_server, width, height, label
) -> None:
    sheets = _seed()
    slug = "ml-zoomcamp-roadmap-tracker"
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{live_server.url}/resources/{slug}")
    _settle(page)
    expect(page.get_by_role("heading", level=1)).to_have_text(sheets[slug]["title"])
    expect(page.get_by_label("Subscribe to the newsletter")).not_to_be_checked()
    assert page.locator("[name=enroll]").count() == 0
    for name in ("email", "name", "company_name", "country", "role"):
        expect(page.locator(f"[name={name}]")).to_be_visible()
    _check(page, f"no-cohort-{label}-light.png")
