"""Minimal gating Playwright core user journeys (AC6).

Covers the essential browser journeys that gate production promotion alongside
``test_homework_steps_save_resume_and_submit_at_desktop_and_mobile``:

1. Course registration on the course page, the onboarding questionnaire,
   then clicking and confirming the emailed confirmation link.
2. Email + password sign-in from ``/accounts/login/?next=...`` landing cleanly
   without redirect loops.
3. Viewing a public course family page and navigating into its cohort page.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign

pytestmark = [
    pytest.mark.core,
    pytest.mark.core_gate,
    pytest.mark.django_db(transaction=True),
]


def _dismiss_analytics(page: Page) -> None:
    button = page.get_by_role("button", name="Keep analytics off")
    if button.count() and button.first.is_visible():
        button.first.click()


def _create_open_course(slug: str, title: str) -> tuple[Course, Cohort, RegistrationCampaign]:
    family = Course.objects.create(
        slug=slug,
        title=title,
        outcome="Build and deploy a production system end to end.",
    )
    cohort = Cohort.objects.create(
        course=family,
        slug=f"{slug}-2027",
        title=f"{title} 2027",
        description="Hands-on cohort syllabus and assignments.",
        year=2027,
        start_date=timezone.localdate() + timedelta(days=30),
    )
    campaign = RegistrationCampaign.objects.create(
        slug=slug,
        title=title,
        current_course=cohort,
        is_active=True,
    )
    return family, cohort, campaign


def test_course_registration_with_email_confirm_journey(page: Page, live_server, settings) -> None:
    settings.REGISTRATION_REQUIRES_ACCOUNT = True
    settings.PUBLIC_BASE_URL = live_server.url
    family, _cohort, _campaign = _create_open_course(
        "core-reg-zoomcamp",
        "Core Registration Zoomcamp",
    )
    family_path = reverse("course_family", args=[family.slug])
    learner_email = "core.journey.learner@example.com"

    with patch(
        "courses.email_validation._mx_records_for_domain",
        return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
    ):
        response = page.goto(f"{live_server.url}{family_path}")
        assert response is not None and response.status == 200
        _dismiss_analytics(page)

        panel = page.locator("#register .registration-panel")
        expect(panel).to_have_attribute("data-registration-state", "new_visitor")

        panel.locator('input[name="email"]').fill(learner_email)
        panel.locator('input[name="name"]').fill("Core Journey Learner")
        combobox_input = panel.locator("[data-country-combobox-input]")
        if combobox_input.count():
            combobox_input.click()
            combobox_input.fill("Germ")
            panel.locator("[data-country-combobox-panel]").get_by_text(
                "Germany", exact=True
            ).click()
            expect(combobox_input).to_have_value("Germany")
        else:
            panel.locator('[name="country"]').fill("Germany")
        panel.locator('select[name="role"]').select_option(CourseRegistration.Role.DATA_ENGINEER)
        panel.locator('input[name="accepted_newsletter"]').check()

        panel.locator("[data-registration-submit]").click()
        # The shared onboarding entrance (issue #670): the three questions,
        # then the emailed link.
        expect(page).to_have_url(f"{live_server.url}/onboarding/course/")
        expect(
            page.get_by_role("heading", name="Register for Core Registration Zoomcamp", level=1)
        ).to_be_visible()
        expect(page.locator("#id_email")).to_have_value(learner_email)
        page.get_by_label("Who are you?").fill("A core journey learner")
        page.get_by_label("What do you do?").fill("Synthetic pipelines")
        page.get_by_label("Where do you work or study?").fill("Synthetic University")
        page.get_by_role("button", name="Register", exact=True).click()
        expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
        expect(page.get_by_text(learner_email).first).to_be_visible()
        assert not CourseRegistration.objects.filter(user__email=learner_email).exists()

        delivery = EmailDelivery.objects.filter(
            template_key="onboarding-verify",
            recipient_email=learner_email,
        ).latest("pk")
        confirm_url = str(delivery.context_data["confirm_url"])
        confirm_path = confirm_url[confirm_url.index("/onboarding/") :]

        confirm_resp = page.goto(f"{live_server.url}{confirm_path}")
        assert confirm_resp is not None and confirm_resp.status == 200
        expect(page.get_by_role("heading", name="Confirm your email")).to_be_visible()
        # Opening the emailed link via GET never registers a learner (mail-scanner safe).
        assert not CourseRegistration.objects.filter(user__email=learner_email).exists()

        page.get_by_role("button", name="Confirm my email", exact=True).click()
        expect(page.locator("#register .registration-panel")).to_have_attribute(
            "data-registration-state",
            "done",
        )

    registration = CourseRegistration.objects.get(user__email=learner_email)
    assert registration.email_confirmed is True
    assert registration.status == CourseRegistration.Status.APPROVED


def test_sign_in_journey(page: Page, live_server) -> None:
    family, _cohort, _campaign = _create_open_course("core-signin-course", "Core Sign-In Course")
    email = "signin.journey@example.com"
    password = "StrongJourneyPassword!2026"
    user = User.objects.create_user(username=email, email=email, password=password)
    EmailAddress.objects.create(user=user, email=email, verified=True, primary=True)

    target_path = reverse("course_family", args=[family.slug])
    login_response = page.goto(f"{live_server.url}/accounts/login/?next={target_path}")
    assert login_response is not None and login_response.status == 200
    _dismiss_analytics(page)

    expect(page.get_by_role("heading", name="Sign In", exact=True)).to_be_visible()
    page.get_by_role("textbox", name="Email").fill(email)
    page.locator('input[type="password"]').first.fill(password)
    page.get_by_role("button", name="Sign in").click()

    expect(page).to_have_url(f"{live_server.url}{target_path}")
    expect(page.get_by_role("heading", name=family.title, level=1)).to_be_visible()


def test_view_course_page_journey(page: Page, live_server) -> None:
    family, cohort, _campaign = _create_open_course(
        "core-view-zoomcamp",
        "Core View Course Zoomcamp",
    )
    family_path = reverse("course_family", args=[family.slug])
    cohort_path = reverse(
        "cohort",
        kwargs={"course_slug": family.slug, "cohort_identifier": cohort.identifier},
    )

    family_resp = page.goto(f"{live_server.url}{family_path}")
    assert family_resp is not None and family_resp.status == 200
    _dismiss_analytics(page)
    expect(page.get_by_role("heading", name=family.title, level=1)).to_be_visible()
    expect(page.locator("#register")).to_be_visible()

    cohort_resp = page.goto(f"{live_server.url}{cohort_path}")
    assert cohort_resp is not None and cohort_resp.status == 200
    expect(page.get_by_role("heading", name=cohort.title, level=1)).to_be_visible()
