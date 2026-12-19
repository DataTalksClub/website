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
from urllib.parse import urlsplit

import pytest
import yaml
from community_base.mail.models import EmailDelivery
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import CourseInterestSignup
from accounts.services import course_interest, newsletter_relay
from accounts.tests.test_course_interest import publish
from content.tests.test_download_worksheets import _worksheet
from core.mail_resend import build_plan, send_plan
from courses.models import Cohort, Course, RegistrationCampaign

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


def test_resent_weekly_confirmation_submits_in_a_browser(page: Page, live_server, monkeypatch):
    _seed()
    monkeypatch.setattr(newsletter_relay, "relay_batch_opt_out_reasons", lambda emails: [None])
    monkeypatch.setattr(newsletter_relay, "push_consent", lambda email, tags: None)
    download = course_interest.resolve_download(DE)
    assert download is not None
    old = timezone.now() - timedelta(days=8)
    original_token = course_interest.submit(
        download, email="weekly-confirm@example.com", consent=True, now=old, admit=False
    )
    assert original_token
    signup = CourseInterestSignup.objects.get()
    course_interest.send_confirmation_mail(signup, download, original_token)
    original = EmailDelivery.objects.get(purpose=course_interest.CONFIRM_PURPOSE)
    EmailDelivery.objects.filter(pk=original.pk).update(
        state=EmailDelivery.State.DEAD, reason_code="relay_http_error", created_at=old
    )
    plan = build_plan(purposes=[course_interest.CONFIRM_PURPOSE], since=old, check_templates=False)
    assert send_plan(plan, per_minute=0)["queued"] == 1
    resent = EmailDelivery.objects.get(idempotency_key=f"resend:{original.pk}")
    link = resent.context_data["confirm_url"]
    assert link != original.context_data["confirm_url"]

    target = urlsplit(link)
    response = page.goto(f"{live_server.url}{target.path}?{target.query}")
    assert response is not None and response.status == 200
    signup.refresh_from_db()
    assert signup.confirmed_at is None
    _settle(page)
    with page.expect_navigation() as submitted:
        page.get_by_role("button", name="Yes, subscribe me").click()
    response = submitted.value
    assert response is not None and response.status == 200
    assert response.request.header_value("referer") == f"{live_server.url}/"
    expect(page.get_by_role("heading", name="You're subscribed")).to_be_visible()
    signup.refresh_from_db()
    assert signup.outcome == CourseInterestSignup.Outcome.SYNCED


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

    de = sheets[DE]
    page.get_by_role("link", name=de["title"], exact=True).click()
    expect(page).to_have_url(f"{live_server.url}/resources/{DE}")
    expect(page.get_by_role("heading", level=1)).to_have_text(de["title"])
    expect(page.locator(".registration-hero-pills .chip")).to_have_count(4)
    expect(page.locator(".resource-block")).to_have_count(min(2, len(de["modules"])))
    expect(page.locator(".resource-block").first).to_contain_text(de["modules"][0]["checks"][0])
    expect(page.locator(".resource-toc li")).to_have_count(len(de["modules"]))
    expect(page.locator(".resource-steps li")).to_have_count(len(de["how_to"]))
    expect(page.locator(".resource-figure")).to_have_count(0)
    expect(page.locator("main")).not_to_contain_text("certificate")
    expect(page.locator("main")).to_contain_text(
        "We send one email, and the link in it opens the PDF."
    )

    # Open the email fold if providers are configured; email-only form (Decision 3).
    email_fold = page.locator("[data-registration-email-fold] summary")
    if email_fold.count():
        email_fold.click()
    newsletter = page.get_by_label("Subscribe to the newsletter")
    expect(newsletter).not_to_be_checked()
    expect(page.locator("[name=enroll]")).to_have_count(0)
    expect(page.locator("[name=name]")).to_have_count(0)
    download = page.get_by_role("button", name="Send confirmation email")
    assert download.bounding_box()["height"] >= 44
    _check(page, f"detail-{label}-{theme}.png")

    # Submit email only -> inline "Check your inbox" on the same page.
    page.get_by_label("Email").fill("reader@example.com")
    download.click()
    expect(page.locator("[data-resource-card]")).to_contain_text("Check your inbox")
    expect(page.locator("[data-resource-card]")).to_contain_text("reader@example.com")
    assert page.locator("a[href*='/file?token=']").count() == 0
    _check(page, f"check-inbox-{label}-{theme}.png")


@pytest.mark.parametrize("width,height,label", VIEWPORTS)
def test_signed_out_resource_asks_for_email_only(
    page: Page, live_server, width, height, label
) -> None:
    sheets = _seed()
    slug = "ml-zoomcamp-roadmap-tracker"
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{live_server.url}/resources/{slug}")
    _settle(page)
    expect(page.get_by_role("heading", level=1)).to_have_text(sheets[slug]["title"])
    email_fold = page.locator("[data-registration-email-fold] summary")
    if email_fold.count():
        email_fold.click()
    expect(page.get_by_label("Email")).to_be_visible()
    expect(page.get_by_label("Subscribe to the newsletter")).not_to_be_checked()
    assert page.locator("[name=enroll]").count() == 0
    for name in ("name", "company_name", "country", "role"):
        assert page.locator(f"[name={name}]").count() == 0
    _check(page, f"no-cohort-{label}-light.png")
