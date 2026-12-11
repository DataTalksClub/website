"""The event detail registration form, drawn and used in a real browser.

Every outcome the POST handler redirects to is reached by submitting the form,
then checked for the shared form primitives' computed treatment and for the
accessibility gate, light and dark, at desktop and mobile widths.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from community_base.events.models import EventRegistration
from community_base.mail.models import EmailDelivery
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from events.identity import canonical_detail_path, create_event_identity
from playwright_tests.accessibility_support import (
    assert_accessible_page,
    axe_issues,
    control_state_issues,
)
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/event-register-form")
# The card keeps Register disabled until the form can succeed (and a click would
# blur the field, re-running that gate), so the server's own checks are reached
# by submitting the form directly, past the browser's validation.
SUBMIT_PAST_BROWSER_CHECKS = "f => { f.noValidate = true; f.requestSubmit(); }"


def _assert_accessible_dialog(page: Page, state: str) -> None:
    # The page behind an open modal dialog is inert (so its skip link cannot
    # take focus); the dialog itself answers to axe and the control-state checks.
    assert axe_issues(page, state) + control_state_issues(page, state) == []


def _event_path(*, title: str, days: int) -> str:
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title=title,
        starts_at=timezone.now() + timedelta(days=days),
        source_repository="synthetic/event-register-form",
        source_revision="r1",
        source_key=title,
        event_type="webinar",
        status="upcoming" if days > 0 else "completed",
    )
    return canonical_detail_path(event.content_id)


def _settle(page: Page, dark: bool, name: str) -> None:
    # An open registration modal makes the page behind it (including the
    # theme toggle) inert: close it for the toggle, then open it again for
    # the screenshot.
    dialog = page.locator("dialog#event-register-dialog")
    was_open = dialog.is_visible()
    if was_open:
        page.keyboard.press("Escape")
    dark_on = page.evaluate("document.body.classList.contains('dark')")
    if dark_on != dark:
        page.locator("#dark-mode-toggle").first.click()
    if was_open:
        page.get_by_test_id("event-register-open").click()
        expect(dialog).to_be_visible()
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.locator("#event-register-heading").scroll_into_view_if_needed()
    page.screenshot(path=SCREENSHOTS / f"{name}.png")


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1440, "height": 900}, "desktop"),
        ({"width": 390, "height": 844}, "mobile"),
    ],
)
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_event_register_form_states_use_the_shared_form_primitives(
    page: Page,
    live_server,
    viewport: ViewportSize,
    suffix: str,
    dark: bool,
) -> None:
    page.set_viewport_size(viewport)
    theme = "dark" if dark else "light"
    from allauth.socialaccount.models import SocialApp
    from django.contrib.sites.models import Site
    from django.core.cache import cache

    cache.delete("available_providers")
    site = Site.objects.get_current()
    for provider, name in (("google", "Google"), ("github", "GitHub"), ("slack", "Slack")):
        app, _ = SocialApp.objects.get_or_create(
            provider=provider,
            defaults={"name": name, "client_id": f"{provider}-id", "secret": f"{provider}-sec"},
        )
        app.sites.add(site)

    upcoming = _event_path(title="Synthetic register form webinar", days=10)
    past = _event_path(title="Synthetic finished webinar", days=-10)

    page.goto(f"{live_server.url}{upcoming}")
    # The registration form lives in a modal: the page shows a Register call
    # to action that opens it.
    closed_trigger = page.get_by_role("button", name="Register for this event")
    expect(closed_trigger).to_be_visible()
    expect(page.locator("dialog#event-register-dialog")).not_to_be_visible()
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"modal-closed-{suffix}-{theme}.png")
    assert_accessible_page(page, f"event register closed {suffix} {theme}")
    closed_trigger.click()
    dialog = page.locator("dialog#event-register-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_have_attribute("aria-labelledby", "event-register-dialog-title")
    assert dialog.evaluate("d => d.matches(':modal')")
    assert dialog.evaluate("d => d.contains(document.activeElement)")
    form = dialog.locator("form.event-register-form")
    email = form.locator("#id_reg_email")
    # Social logins sit directly above the email form so visitors never lose them.
    expect(page.get_by_role("button", name="Continue with Google")).to_be_visible()
    expect(page.get_by_role("button", name="Continue with GitHub")).to_be_visible()
    expect(page.get_by_role("button", name="Continue with Slack")).to_be_visible()
    expect(form).to_be_visible()
    _settle(page, dark, f"empty-{suffix}-{theme}")
    # The shared signup form's `.form-control` treatment, not the browser default control.
    assert email.evaluate("e => getComputedStyle(e).borderTopWidth") == "1px"
    assert email.evaluate("e => e.getBoundingClientRect().height") >= 40
    assert email.evaluate("e => e.getBoundingClientRect().width") >= 200
    # The shared signup form's 24px consent square (forms/_signup_form.html).
    assert form.locator(".checkbox-row input[type=checkbox]").first.evaluate(
        "e => e.getBoundingClientRect().width"
    ) == pytest.approx(24, abs=1)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _assert_accessible_dialog(page, f"event register empty {suffix} {theme}")

    # Register stays disabled until the form can succeed: a valid-looking email
    # and the newsletter agreement.
    register = form.get_by_role("button", name="Register")
    expect(register).to_be_disabled()
    email.fill("gate@example.com")
    expect(register).to_be_disabled()
    form.locator("#id_reg_newsletter_consent").check()
    expect(register).to_be_enabled()
    form.locator("#id_reg_newsletter_consent").uncheck()
    expect(register).to_be_disabled()

    # The server's own email check: bypass the browser's so the redirect is reached.
    email.fill("not-an-email")
    form.evaluate(SUBMIT_PAST_BROWSER_CHECKS)
    page.wait_for_url("**registered=invalid_email")
    # The outcome carries its errors in the dialog, which opens on page load.
    expect(dialog).to_be_visible()
    summary = page.locator(".a11y-error-summary")
    expect(summary).to_be_focused()
    expect(summary.get_by_role("link")).to_have_attribute("href", "#id_reg_email")
    expect(email).to_have_attribute("aria-invalid", "true")
    expect(page.locator("#id_reg_email-error")).to_contain_text("Please enter a valid email")
    _settle(page, dark, f"invalid-email-{suffix}-{theme}")
    _assert_accessible_dialog(page, f"event register invalid {suffix} {theme}")

    # Registering means agreeing to the newsletter; the server enforces it too.
    email.fill("event-form@example.com")
    form.evaluate(SUBMIT_PAST_BROWSER_CHECKS)
    page.wait_for_url("**registered=newsletter_required")
    expect(dialog).to_be_visible()
    summary = page.locator(".a11y-error-summary")
    expect(summary).to_be_focused()
    expect(summary.get_by_role("link")).to_have_attribute("href", "#id_reg_newsletter_consent")
    expect(page.locator("#id_reg_newsletter_consent")).to_have_attribute("aria-invalid", "true")
    _settle(page, dark, f"newsletter-required-{suffix}-{theme}")
    _assert_accessible_dialog(page, f"event register newsletter {suffix} {theme}")

    # A valid email with the agreement goes on to the onboarding questionnaire
    # (issue #670); the seat is taken only when its emailed link is confirmed.
    email.fill("event-form@example.com")
    form.locator("#id_reg_newsletter_consent").check()
    form.get_by_role("button", name="Register").click()
    page.wait_for_url("**/onboarding/event/")
    expect(page.locator("#id_email")).to_have_value("event-form@example.com")
    page.get_by_label("Short bio").fill("Synthetic work")
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert not EventRegistration.objects.filter(normalized_email="event-form@example.com").exists()

    # Following the emailed link takes the seat and returns to the event page
    # with the registered notice in place of the form.
    delivery = EmailDelivery.objects.filter(
        purpose="onboarding-verify", recipient_email="event-form@example.com"
    ).latest("pk")
    confirm_url = delivery.context_data["confirm_url"]
    page.goto(f"{live_server.url}{confirm_url[confirm_url.index('/onboarding/') :]}")
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    page.wait_for_url("**registered=ok")
    notice = page.get_by_role("alert").filter(has_text="You're registered")
    expect(notice).to_be_visible()
    expect(notice).to_be_focused()
    expect(page.locator(".a11y-error-summary")).to_have_count(0)
    expect(page.locator("#event-register-email-form")).to_have_count(0)
    registration = EventRegistration.objects.get(normalized_email="event-form@example.com")
    assert registration.status == EventRegistration.Status.CONFIRMED
    # The confirm click signed the new member in; a member's theme is an
    # account setting (there is no theme pill), so set it there.
    from courses.models.learner_profile import ensure_learner_profile

    profile = ensure_learner_profile(registration.user)
    profile.dark_mode = dark
    profile.save(update_fields=["dark_mode"])
    page.reload()
    # The confirmed seat is remembered: the notice stays, still in place of
    # any form, now for the signed-in member.
    notice = page.get_by_role("alert").filter(has_text="You're registered")
    expect(notice).to_be_visible()
    expect(page.locator("#event-register-email-form")).to_have_count(0)
    expect(page.locator("dialog#event-register-dialog")).to_have_count(0)
    _settle(page, dark, f"registered-{suffix}-{theme}")
    assert_accessible_page(page, f"event register ok {suffix} {theme}")

    page.goto(f"{live_server.url}{past}")
    expect(page.locator("#event-register-heading")).to_have_count(0)
    page.goto(f"{live_server.url}{past}?registered=closed")
    closed = page.get_by_role("alert").filter(has_text="Registration for this event is closed")
    expect(closed).to_be_visible()
    expect(closed).to_be_focused()
    expect(page.locator("form.event-register-form")).to_have_count(0)
    _settle(page, dark, f"closed-{suffix}-{theme}")
    assert_accessible_page(page, f"event register closed {suffix} {theme}")
