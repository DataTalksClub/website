"""The "registered with another email" journey in a real browser, at three widths.

Registered and approved as one address, signed in as another: the wall offers
"Find your registration", the form sends the link, the link's confirm page
moves the registration, and the homework form opens.
"""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    Homework,
    HomeworkState,
    RegistrationCampaign,
)
from courses.services.registration_claim import CLAIM_PURPOSE
from onboarding.tests.helpers import answered_member

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SHOTS = os.environ.get("REGISTRATION_CLAIM_SHOTS", "")


def _shot(page: Page, name: str, width: int) -> None:
    if not SHOTS:
        return
    Path(SHOTS).mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(Path(SHOTS) / f"{name}-{width}.png"), full_page=True)


def _no_sideways_scroll(page: Page, where: str) -> None:
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"Horizontal overflow {overflow}px on {where}"


@pytest.mark.parametrize("width,height", [(390, 844), (1440, 900), (1920, 1080)])
def test_claim_moves_an_approved_registration_to_the_signed_in_account(
    page: Page, live_server, width: int, height: int
) -> None:
    first = f"first-{width}@example.com"
    second = f"second-{width}@example.com"
    family = Course.objects.create(slug=f"claim-zoomcamp-{width}", title="Claim Zoomcamp")
    cohort = Cohort.objects.create(
        course=family,
        slug=f"claim-zoomcamp-{width}-2027",
        title="Claim Zoomcamp 2027",
        description="Course description",
        year=2027,
        start_date=timezone.localdate() - timedelta(days=3),
        requires_registration_approval=True,
    )
    campaign = RegistrationCampaign.objects.create(
        slug=f"claim-zoomcamp-{width}",
        title="Claim Zoomcamp",
        current_course=cohort,
        requires_approval=True,
        is_active=True,
    )
    registration = CourseRegistration.objects.create(
        campaign=campaign,
        email=first,
        name="Learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        status=CourseRegistration.Status.APPROVED,
        email_confirmed=True,
    )
    homework = Homework.objects.create(
        course=cohort,
        slug="hw1",
        title="Homework 1",
        description="First homework",
        due_date=timezone.now() + timedelta(days=7),
        state=HomeworkState.OPEN.value,
    )
    account = User.objects.create_user(username=second, email=second, password="pw")
    EmailAddress.objects.create(user=account, email=second, verified=True, primary=True)

    client = Client()
    client.force_login(answered_member(account))
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")

    homework_url = live_server.url + reverse("homework", args=[cohort.slug, homework.slug])
    page.goto(homework_url)
    wall_link = page.locator("[data-registration-claim-link] a").first
    expect(wall_link).to_be_visible()
    _no_sideways_scroll(page, "homework wall")
    _shot(page, "1-homework-wall", width)

    cohort_url = live_server.url + reverse(
        "cohort",
        kwargs={"course_slug": family.slug, "cohort_identifier": cohort.identifier},
    )
    page.goto(cohort_url)
    expect(page.locator("[data-registration-claim-link] a").first).to_be_visible()
    _no_sideways_scroll(page, "cohort wall")
    _shot(page, "2-cohort-wall", width)

    page.goto(live_server.url + reverse("account_settings"))
    expect(page.locator("[data-registration-claim-link] a")).to_be_visible()
    _no_sideways_scroll(page, "account settings")
    _shot(page, "3-account-settings", width)

    # Applied again with the second address: the "pending review" wall.
    second_application = CourseRegistration.objects.create(
        campaign=campaign,
        user=account,
        email=second,
        name="Learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        status=CourseRegistration.Status.PENDING,
        email_confirmed=True,
    )
    page.goto(homework_url)
    expect(page.locator("body")).to_contain_text("Application pending review")
    _shot(page, "3b-pending-wall", width)
    second_application.delete()

    page.goto(homework_url)
    page.locator("[data-registration-claim-link] a").first.click()
    panel = page.locator("[data-registration-claim]")
    expect(panel).to_have_attribute("data-registration-claim", "form")
    expect(panel).to_contain_text(second)
    _no_sideways_scroll(page, "claim form")
    _shot(page, "4-claim-form", width)

    panel.locator('input[name="email"]').fill(first)
    panel.locator("[data-registration-submit]").click()
    expect(page.locator('[data-registration-claim="requested"]')).to_be_visible()
    _no_sideways_scroll(page, "claim requested")
    _shot(page, "5-claim-requested", width)

    confirm_url = EmailDelivery.objects.get(
        template_key=CLAIM_PURPOSE, recipient_email=first
    ).context_data["confirm_url"]
    page.goto(live_server.url + "/" + confirm_url.split("/", 3)[3])
    ready = page.locator('[data-registration-claim="ready"]')
    expect(ready).to_contain_text("Claim Zoomcamp")
    _no_sideways_scroll(page, "claim confirm")
    _shot(page, "6-claim-confirm", width)
    registration.refresh_from_db()
    assert registration.email_normalized == first

    ready.locator('button[type="submit"]').click()
    done = page.locator('[data-registration-claim="completed"]')
    expect(done).to_contain_text("Claim Zoomcamp: approved")
    _no_sideways_scroll(page, "claim completed")
    _shot(page, "7-claim-completed", width)
    registration.refresh_from_db()
    assert registration.email_normalized == second
    assert registration.user_id == account.pk

    page.goto(homework_url)
    expect(page.locator("[data-registration-claim-link]")).to_have_count(0)
    expect(page.locator("body")).not_to_contain_text("Approval required to enroll")
    _shot(page, "8-homework-open", width)
