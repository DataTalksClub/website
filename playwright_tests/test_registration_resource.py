from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urljoin

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import Page, expect

from accounts.models import RegistrationResourceCount, User
from accounts.tests.test_course_interest import publish
from content.tests.test_download_worksheets import _worksheet
from courses.models import CourseRegistration
from playwright_tests.test_course_registration_oauth_first import _setup_course_and_providers

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]
SLUG = "data-engineering-roadmap-tracker"


@pytest.mark.parametrize("width", [390, 1440, 1920])
@pytest.mark.parametrize("existing_account", [False, True])
@override_settings(DOWNLOADS_CATALOG_ENABLED=True)
def test_confirmation_resource_download(page: Page, live_server, width, existing_account):
    family, _, _ = _setup_course_and_providers()
    publish({SLUG: _worksheet(title="Data Engineering Roadmap Tracker")})
    email = "registration-resource@example.com"
    if existing_account:
        user = User.objects.create_user(username="resource-qa", email=email)
        EmailAddress.objects.create(user=user, email=email, verified=False, primary=True)

    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    path = reverse("course_family", args=[family.slug])
    with patch("courses.email_validation.email_domain_has_mx", return_value=True):
        page.goto(f"{live_server.url}{path}#register")
        expect(page.locator("[data-registration-resource]")).to_have_count(0)
        form = page.locator("#register [data-registration-email-fold]")
        form.locator("summary").click()
        form.locator('input[name="email"]').fill(email)
        form.locator('input[name="name"]').fill("Test Learner")
        form.locator('input[name="country"]').fill("Germany")
        form.locator('select[name="role"]').select_option(CourseRegistration.Role.DATA_ENGINEER)
        form.locator('input[name="accepted_newsletter"]').check()
        form.locator("[data-registration-submit]").click()
        page.wait_for_url("**/onboarding/course/")
        page.get_by_label("Short bio").fill("Test course signup")
        page.get_by_role("button", name="Register", exact=True).click()
        expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()

    delivery = EmailDelivery.objects.filter(
        template_key="onboarding-verify", recipient_email=email
    ).latest("pk")
    confirm_url = delivery.context_data["confirm_url"]
    page.goto(f"{live_server.url}{confirm_url[confirm_url.index('/onboarding/') :]}")
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    card = page.locator("[data-registration-resource]")
    expect(card).to_have_count(1)
    expect(card.get_by_role("heading", name="Data Engineering Roadmap Tracker")).to_be_visible()
    if existing_account:
        expect(page.get_by_role("link", name="Open the course page")).to_be_visible()
    else:
        expect(page.locator("#register a", has_text="Go to the course")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")

    if screenshot_dir := os.environ.get("REGISTRATION_RESOURCE_SCREENSHOT_DIR"):
        output = Path(screenshot_dir)
        output.mkdir(parents=True, exist_ok=True)
        suffix = "existing" if existing_account else "new"
        target = (
            page.locator(".text-page-shell").last if existing_account else page.locator("#register")
        )
        target.screenshot(path=output / f"confirmation-{suffix}-{width}.png")

    # Use this browser's session to follow the card's URL. The shared test
    # context blocks native downloads; exercise bytes through its request API.
    href = card.get_by_role("link", name="Download the PDF").get_attribute("href")
    assert href
    attachment = page.request.get(urljoin(page.url, href))
    assert attachment.status == 200
    assert attachment.headers["content-type"] == "application/pdf"
    assert attachment.headers["content-disposition"] == f'attachment; filename="{SLUG}.pdf"'
    assert attachment.body().startswith(b"%PDF-")
    assert dict(RegistrationResourceCount.objects.values_list("metric", "total")) == {
        "view": 1,
        "click": 1,
        "download": 1,
    }
    if existing_account:
        page.get_by_role("link", name="Open the course page").click()
        expect(page.locator("[data-registration-resource]")).to_have_count(0)
