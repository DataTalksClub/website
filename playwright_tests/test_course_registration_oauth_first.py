from __future__ import annotations

import re
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialApp
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.contrib.sites.models import Site
from django.core.cache import cache
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign
from onboarding.tests.helpers import answered_member

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]


def _setup_course_and_providers():
    cache.delete("available_providers")
    site = Site.objects.get_current()
    for provider, name in (("google", "Google"), ("github", "GitHub"), ("slack", "Slack")):
        app, _ = SocialApp.objects.get_or_create(
            provider=provider,
            defaults={"name": name, "client_id": f"{provider}-id", "secret": f"{provider}-secret"},
        )
        app.sites.add(site)

    family = Course.objects.create(slug="oauth-reg-zoomcamp", title="OAuth Reg Zoomcamp")
    cohort = Cohort.objects.create(
        course=family,
        slug="oauth-reg-zoomcamp-2027",
        title="OAuth Reg Zoomcamp 2027",
        description="Course description",
        year=2027,
        start_date=timezone.localdate() + timedelta(days=30),
    )
    campaign = RegistrationCampaign.objects.create(
        slug="oauth-reg-zoomcamp",
        title="OAuth Reg Zoomcamp",
        current_course=cohort,
        is_active=True,
    )
    return family, cohort, campaign


@pytest.mark.parametrize("width,height", [(1440, 900), (360, 800)])
def test_oauth_first_layout_and_prefilled_member_flow(
    page: Page, live_server, width: int, height: int
) -> None:
    family, _cohort, _campaign = _setup_course_and_providers()
    course_url = f"{live_server.url}{reverse('course_family', args=[family.slug])}#register"

    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    response = page.goto(course_url)
    assert response is not None and response.status == 200

    # Primary action: Google / GitHub / Slack buttons rendered first.
    google_btn = page.locator("#register button", has_text="Continue with Google")
    github_btn = page.locator("#register button", has_text="Continue with GitHub")
    slack_btn = page.locator("#register button", has_text="Continue with Slack")
    expect(google_btn).to_be_visible()
    expect(github_btn).to_be_visible()
    expect(slack_btn).to_be_visible()

    # Provider form carries #register in its next parameter.
    google_action = google_btn.locator("xpath=ancestor::form[1]").get_attribute("action") or ""
    assert "%23register" in google_action or "#register" in google_action

    # Secondary email form is collapsed by default.
    email_fold = page.locator("#register [data-registration-email-fold]")
    expect(email_fold).to_be_visible()
    assert email_fold.get_attribute("open") is None
    expect(email_fold.locator('input[name="email"]')).to_be_hidden()

    # No horizontal overflow at desktop or 360px mobile.
    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"Horizontal overflow {overflow}px at {width}x{height}"

    # Simulate returning from Google OAuth as a newly created verified user.
    oauth_user = User.objects.create_user(
        username=f"oauth-jane-{width}",
        email=f"jane.oauth.{width}@gmail.com",
        first_name="Jane",
        last_name="OAuth",
    )
    oauth_user.set_unusable_password()
    oauth_user.save()
    EmailAddress.objects.create(
        user=oauth_user, email=oauth_user.email, verified=True, primary=True
    )

    dj_client = Client()
    dj_client.force_login(answered_member(oauth_user))
    session_cookie = dj_client.cookies[settings.SESSION_COOKIE_NAME]
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": session_cookie.value,
                "url": live_server.url,
            }
        ]
    )

    page.reload()
    panel = page.locator('#register [data-registration-state="member"]')
    expect(panel).to_be_visible()
    expect(panel.locator("[data-registration-identity]")).to_contain_text(oauth_user.email)
    expect(panel.locator('input[name="name"]')).to_have_value("Jane OAuth")
    # Required marks on screen come with their legend (designer review 620a9e02).
    expect(panel.locator("[data-registration-required-note]")).to_be_visible()

    # Fill remaining fields once and submit.
    panel.locator('input[name="country"]').fill("Germany")
    panel.locator('select[name="role"]').select_option(CourseRegistration.Role.DATA_ENGINEER)
    panel.locator('input[name="accepted_newsletter"]').check()
    panel.locator("[data-registration-submit]").click()

    expect(page.locator('#register [data-registration-state="done"]')).to_be_visible()
    expect(page.locator("#registration-form-heading")).to_contain_text(
        "Check your inbox to finish registering"
    )

    registration = CourseRegistration.objects.get(email_normalized=oauth_user.email)
    assert registration.user_id == oauth_user.pk
    assert registration.email_confirmed is False
    assert registration.email_confirmation_token
    assert EmailDelivery.objects.filter(
        template_key="course-registration-confirmation",
        recipient_email=oauth_user.email,
    ).exists()

    # Click confirmation link -> confirmed and linked to account.
    confirm_path = reverse("registration_confirm", args=[registration.email_confirmation_token])
    page.goto(f"{live_server.url}{confirm_path}")
    expect(page.locator(".registration-panel h2")).to_contain_text("Your email is confirmed")
    registration.refresh_from_db()
    assert registration.email_confirmed is True

    # Returning to the course page shows confirmed status.
    page.goto(course_url)
    expect(page.locator("#registration-form-heading")).to_contain_text("You are already registered")
    expect(page.locator("#register a", has_text="Go to the course")).to_be_visible()
    expect(page.locator("[data-registration-done]")).to_contain_text(
        "We’ll email you course updates."
    )
    expect(page.locator("[data-registration-done]")).not_to_contain_text(oauth_user.email)


def test_secondary_email_only_path_end_to_end(page: Page, live_server) -> None:
    family, _cohort, _campaign = _setup_course_and_providers()
    course_url = f"{live_server.url}{reverse('course_family', args=[family.slug])}#register"

    page.set_viewport_size({"width": 360, "height": 800})
    page.emulate_media(reduced_motion="reduce")

    with patch(
        "courses.email_validation._mx_records_for_domain",
        return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
    ):
        page.goto(course_url)
        email_fold = page.locator("#register [data-registration-email-fold]")
        expect(email_fold.locator('input[name="email"]')).to_be_hidden()

        email_fold.locator("summary").click()
        expect(email_fold.locator('input[name="email"]')).to_be_visible()

        email_fold.locator('input[name="email"]').fill("secondary.email@example.com")
        email_fold.locator('input[name="name"]').fill("Secondary Person")
        email_fold.locator('input[name="country"]').fill("Germany")
        email_fold.locator('select[name="role"]').select_option(
            CourseRegistration.Role.DATA_SCIENTIST
        )
        email_fold.locator('input[name="accepted_newsletter"]').check()
        email_fold.locator("[data-registration-submit]").click()

        # The onboarding questionnaire, then its one emailed link (issue #670).
        page.wait_for_url("**/onboarding/course/")
        expect(page.locator("#id_email")).to_have_value("secondary.email@example.com")
        page.get_by_label("Short bio").fill("Synthetic data science")
        page.get_by_role("button", name="Register", exact=True).click()
        expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()

        delivery = EmailDelivery.objects.filter(
            template_key="onboarding-verify",
            recipient_email="secondary.email@example.com",
        ).latest("pk")
        confirm_url = delivery.context_data["confirm_url"]
        confirm_path = confirm_url[confirm_url.index("/onboarding/") :]

        page.goto(f"{live_server.url}{confirm_path}")
        page.get_by_role("button", name="Confirm my email", exact=True).click()

        expect(page.locator('#register [data-registration-state="done"]')).to_be_visible()
        expect(page.locator("#register a", has_text="Go to the course")).to_be_visible()

        registration = CourseRegistration.objects.get(
            email_normalized="secondary.email@example.com"
        )
        assert registration.user_id is not None
        assert registration.email_confirmed is True


@pytest.mark.parametrize("width,height", [(1440, 900), (360, 800)])
def test_client_validation_message_spans_text_column_and_keeps_submit_label(
    page: Page, live_server, width: int, height: int
) -> None:
    """Designer review 620a9e02, finding 1: an empty submit puts the consent
    message under the checkbox row (not in its 24px box column) and leaves the
    submit button's label alone, since nothing was sent."""
    family, _cohort, _campaign = _setup_course_and_providers()
    course_url = f"{live_server.url}{reverse('course_family', args=[family.slug])}#register"

    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    page.goto(course_url)
    email_fold = page.locator("#register [data-registration-email-fold]")
    email_fold.locator("summary").click()
    submit = email_fold.locator("[data-registration-submit]")
    label_before = (submit.text_content() or "").strip()
    submit.click()

    checkbox = email_fold.locator('input[name="accepted_newsletter"]')
    describedby = checkbox.get_attribute("aria-describedby") or ""
    error = email_fold.locator(f"#{describedby.split()[-1]}")
    expect(error).to_contain_text("Please tick this box to continue.")
    assert error.evaluate("el => el.closest('.checkbox-row') === null")
    label_box = email_fold.locator("label.checkbox-label").last.bounding_box()
    error_box = error.bounding_box()
    assert label_box is not None and error_box is not None
    assert error_box["width"] >= label_box["width"] * 0.9, error_box
    assert error_box["height"] < 40, error_box

    # Field errors carry the danger status colour, not the hint colour.
    hint_color = email_fold.locator(".a11y-help").first.evaluate("el => getComputedStyle(el).color")
    error_color = error.evaluate("el => getComputedStyle(el).color")
    assert hint_color != error_color

    # Client validation stopped the submit: no busy label, no aria-busy.
    expect(submit).to_have_text(label_before)
    assert submit.get_attribute("aria-busy") is None
    assert not CourseRegistration.objects.exists()


def test_signed_out_visitor_follows_os_dark_preference(page: Page, live_server) -> None:
    """Designer review 620a9e02, finding 3: with no stored theme the OS
    preference decides on the first load; an explicit stored choice wins."""
    family, _cohort, _campaign = _setup_course_and_providers()
    course_url = f"{live_server.url}{reverse('course_family', args=[family.slug])}"

    page.emulate_media(color_scheme="dark")
    page.goto(course_url)
    expect(page.locator("body")).to_have_class(re.compile(r"\bdark-mode\b"))
    expect(page.locator("#dark-mode-toggle")).to_have_attribute("aria-pressed", "true")

    page.evaluate("localStorage.setItem('darkMode', 'false')")
    page.reload()
    expect(page.locator("body")).not_to_have_class(re.compile(r"\bdark-mode\b"))
