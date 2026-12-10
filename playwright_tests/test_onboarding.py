"""The onboarding engine in a real browser (issue #670, workstream W2a).

Two journeys with synthetic ``dev+...@dtcdev.click`` visitors, at desktop and
phone widths:

* a direct Slack visitor opens ``/community/slack/``, answers the entrance
  questionnaire, checks their email, opens the emailed link (the page asks
  for one click) and lands back on their pending Slack request;
* a newsletter reader opens the newsletter questionnaire, ticks the explicit
  consent box, confirms, and sees the result with the
  **Join DataTalks.Club Slack** button.

Each page passes the accessibility gate.  Screenshots of every step and of
both emails go to ``.tmp/screenshots/onboarding`` for the design review.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from playwright.sync_api import Page, expect

from accounts.models import User
from onboarding import services
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access.models import Application

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/onboarding")
CONFIRM_PATH = re.compile(r"(/onboarding/confirm/[^/]+/)")


def _shot(page: Page, name: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{width}.png"), full_page=True)


def _confirm_path(email: str) -> str:
    delivery = EmailDelivery.objects.filter(
        purpose=services.VERIFY_PURPOSE, recipient_email=email
    ).latest("created_at")
    match = CONFIRM_PATH.search(delivery.context_data["confirm_url"])
    assert match is not None
    return match.group(1)


def _email_shot(page: Page, purpose: str, email: str, name: str, width: int) -> None:
    delivery = EmailDelivery.objects.filter(purpose=purpose, recipient_email=email).latest(
        "created_at"
    )
    context = {"user_name": "there", "site_name": "DataTalks.Club", **delivery.context_data}
    rendered = render_delivery(delivery, context)
    page.set_content(rendered.html, wait_until="domcontentloaded")
    _shot(page, name, width)


@pytest.mark.parametrize("width", [1440, 390])
def test_direct_slack_visitor_returns_to_their_request(page: Page, live_server, width):
    email = f"dev+onboarding-slack-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + "/community/slack/")
    expect(page).to_have_url(re.compile(r"/onboarding/slack/(#[\w-]*)?$"))
    expect(page.get_by_role("heading", name="Join DataTalks.Club Slack", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.start.slack.{width}")

    page.get_by_role("button", name="Request access", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    _shot(page, "questionnaire-errors", width)
    page.get_by_label("Email").fill(email)
    page.get_by_label("Who are you?").fill("A synthetic analyst")
    page.get_by_label("What do you do?").fill("Synthetic dashboards")
    page.get_by_label("I’m not currently working or studying").check()
    _shot(page, "questionnaire", width)
    page.get_by_role("button", name="Request access", exact=True).click()

    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.sent.{width}")
    _shot(page, "check-your-email", width)
    assert not User.objects.filter(email=email).exists()
    _email_shot(page, services.VERIFY_PURPOSE, email, "email-verify", width)

    page.goto(live_server.url + _confirm_path(email))
    expect(page.get_by_role("heading", name="Confirm your email", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.confirm.{width}")
    _shot(page, "confirm", width)
    assert not Application.objects.exists()

    page.get_by_role("button", name="Confirm my email", exact=True).click()
    expect(page).to_have_url(re.compile(r"/community/slack/(#[\w-]*)?$"))
    expect(page.get_by_text("Status: Awaiting approval", exact=True)).to_be_visible()
    _shot(page, "slack-request", width)
    application = Application.objects.get(user__email=email)
    assert application.state == Application.State.PENDING
    assert application.work == "Not currently working"
    _email_shot(page, services.FOLLOWUP_PURPOSE, email, "email-followup-slack", width)


@pytest.mark.parametrize("width", [1440, 390])
def test_newsletter_signup_goes_through_onboarding(page: Page, live_server, width):
    email = f"dev+onboarding-news-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + "/onboarding/newsletter/")
    page.locator("#id_email").fill(email)
    consent = page.get_by_label(re.compile("Send me the weekly DataTalks.Club newsletter"))
    expect(consent).not_to_be_checked()
    page.get_by_label("Who are you?").fill("A synthetic reader")
    page.get_by_label("What do you do?").fill("Synthetic reading")
    page.get_by_label("Where do you work or study?").fill("Synthetic University")
    page.get_by_role("button", name="Subscribe", exact=True).click()
    expect(page.get_by_text("Tick the box to subscribe to the newsletter.").first).to_be_visible()
    page.get_by_label(re.compile("Send me the weekly DataTalks.Club newsletter")).check()
    assert_accessible_page(page, f"onboarding.start.newsletter.{width}")
    _shot(page, "questionnaire-newsletter", width)
    page.get_by_role("button", name="Subscribe", exact=True).click()

    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    page.goto(live_server.url + _confirm_path(email))
    page.get_by_role("button", name="Confirm my email", exact=True).click()

    expect(page.get_by_role("heading", name="Your email is confirmed", level=1)).to_be_visible()
    result = page.get_by_text(re.compile("subscribed to the DataTalks.Club newsletter"))
    expect(result).to_be_visible()
    join = page.get_by_role("link", name="Join DataTalks.Club Slack", exact=True)
    expect(join).to_have_attribute("href", "/community/slack/")
    assert_accessible_page(page, f"onboarding.done.newsletter.{width}")
    _shot(page, "result-newsletter", width)
    assert User.objects.get(email=email).newsletter_subscribed
    assert not Application.objects.exists()
    _email_shot(page, services.FOLLOWUP_PURPOSE, email, "email-followup-newsletter", width)
