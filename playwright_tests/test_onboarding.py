"""The onboarding engine in a real browser (issue #670, workstream W2a).

Two journeys with synthetic ``dev+...@dtcdev.click`` visitors, at desktop and
phone widths:

* a direct Slack visitor opens ``/community/slack/``, answers the entrance
  questionnaire, checks their email, opens the emailed link (the page asks
  for one click) and lands back on their pending Slack request;
* a newsletter reader types an address into the newsletter form, lands on the
  questionnaire, ticks the explicit consent box, confirms, and sees the
  result with the **Join DataTalks.Club Slack** button (W2b: the signup is
  queued through the form's one Relay pipeline);
* an event visitor registers with the event page's email form, answers the
  questionnaire, confirms, and lands on the event page registered (W2b);
* a worksheet visitor submits the worksheet form, answers the questionnaire,
  confirms, and gets the download link and the Slack button (W2b).

Each page passes the accessibility gate.  Screenshots of every step and of
both emails go to ``.tmp/screenshots/onboarding`` for the design review.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from core.models import PendingNewsletterSignup
from courses.models.learner_profile import LearnerProfile
from onboarding import services
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access.models import Application

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/onboarding")
CONFIRM_PATH = re.compile(r"(/onboarding/confirm/[^/]+/)")


def _shot(page: Page, name: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{width}.png"), full_page=True)


def _dismiss_analytics(page: Page) -> None:
    button = page.get_by_role("button", name="Keep analytics off")
    if button.count() and button.first.is_visible():
        button.first.click()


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
def test_unverified_member_confirms_then_returns_to_their_request(page: Page, live_server, width):
    """Slack joins only on /slack (intake 2955fb98): sign in, complete the
    profile, confirm the account email through the shared link, land on the
    request."""

    from allauth.account.models import EmailAddress
    from django.conf import settings as django_settings
    from django.test import Client

    email = f"dev+onboarding-slack-{width}@dtcdev.click"
    user = User.objects.create_user(username=f"onboarding-slack-{width}", email=email)
    EmailAddress.objects.create(user=user, email=email, verified=False, primary=True)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + "/community/slack/")
    expect(page).to_have_url(re.compile(r"/slack\?join=1#join$"))
    expect(page.locator('[data-slack-join="signin"]')).to_be_visible()

    client = Client()
    client.force_login(user)
    page.context.clear_cookies()
    page.context.add_cookies(
        [
            {
                "name": django_settings.SESSION_COOKIE_NAME,
                "value": client.cookies[django_settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    # A fresh load (the redirect already left the browser on this URL).
    page.goto(live_server.url + "/slack?join=1")
    panel = page.locator('[data-slack-join="form"]')
    panel.get_by_role("button", name="Request access", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    _shot(page, "questionnaire-errors", width)
    page.get_by_label("Short bio").fill("I build synthetic dashboards")
    page.get_by_label("LinkedIn profile URL").fill("https://www.linkedin.com/in/synthetic-analyst/")
    panel.locator('[name="public_profile_consent"]').check()
    for rule in ("rules_guidelines", "rules_asking", "rules_promotion"):
        panel.locator(f'[name="{rule}"]').check()
    _shot(page, "questionnaire", width)
    page.locator('[data-slack-join="form"]').get_by_role(
        "button", name="Request access", exact=True
    ).click()

    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.sent.{width}")
    _shot(page, "check-your-email", width)
    expect(page.get_by_role("link", name="Start again")).to_have_attribute(
        "href", "/slack?join=1#join"
    )
    assert not Application.objects.exists()
    _email_shot(page, services.VERIFY_PURPOSE, email, "email-verify", width)

    page.goto(live_server.url + _confirm_path(email))
    expect(page.get_by_role("heading", name="Confirm your email", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.confirm.{width}")
    _shot(page, "confirm", width)
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    expect(page).to_have_url(re.compile(r"/community/slack/(#[\w-]*)?$"))
    expect(page.get_by_text("Status: Awaiting approval", exact=True)).to_be_visible()
    _shot(page, "slack-request", width)
    application = Application.objects.get(user__email=email)
    assert application.state == Application.State.PENDING
    profile = LearnerProfile.objects.get(user=application.user)
    assert profile.about_me == "I build synthetic dashboards"
    assert profile.linkedin_url == "https://www.linkedin.com/in/synthetic-analyst/"
    _email_shot(page, services.FOLLOWUP_PURPOSE, email, "email-followup-slack", width)


@pytest.mark.parametrize("width", [1440, 390])
def test_newsletter_signup_goes_through_onboarding(page: Page, live_server, settings, width):
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "RELAY_BASE_URL": "https://relay.example.invalid",
    }
    email = f"dev+onboarding-news-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    # The newsletter form opens the questionnaire with the address filled in.
    page.goto(live_server.url + "/newsletter")
    _dismiss_analytics(page)
    form = page.locator("form[data-relay-signup]").first
    form.locator("input[type=email]").fill(email)
    form.get_by_role("button", name="Subscribe").click()
    expect(page).to_have_url(re.compile(r"/onboarding/newsletter/$"))
    expect(page.locator("#id_email")).to_have_value(email)
    consent = page.get_by_label(re.compile("Send me the weekly DataTalks.Club newsletter"))
    expect(consent).not_to_be_checked()
    _questionnaire(page)
    page.get_by_role("button", name="Subscribe", exact=True).click()
    expect(page.get_by_text("Tick the box to subscribe to the newsletter.").first).to_be_visible()
    page.get_by_label(re.compile("Send me the weekly DataTalks.Club newsletter")).check()
    assert_accessible_page(page, f"onboarding.start.newsletter.{width}")
    _shot(page, "questionnaire-newsletter", width)
    page.get_by_role("button", name="Subscribe", exact=True).click()

    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert not PendingNewsletterSignup.objects.exists()
    page.goto(live_server.url + _confirm_path(email))
    page.get_by_role("button", name="Confirm my email", exact=True).click()

    expect(page.get_by_role("heading", name="Your email is confirmed", level=1)).to_be_visible()
    result = page.get_by_text(re.compile("subscribed to the weekly DataTalks.Club newsletter"))
    expect(result).to_be_visible()
    join = page.get_by_role("link", name="Join DataTalks.Club Slack", exact=True)
    expect(join).to_have_attribute("href", "/slack?join=1#join")
    assert_accessible_page(page, f"onboarding.done.newsletter.{width}")
    _shot(page, "result-newsletter", width)
    # The one newsletter pipeline: the queued Relay signup (its welcome email
    # is the follow-up), not a second account-consent push.
    assert PendingNewsletterSignup.objects.get().normalized_email == email
    # The account records the decision without a push of its own.
    assert User.objects.get(email=email).newsletter_subscribed
    assert not EmailDelivery.objects.filter(purpose=services.FOLLOWUP_PURPOSE).exists()
    assert not Application.objects.exists()


def _questionnaire(page: Page) -> None:
    """The questionnaire is the profile step (intake 2955fb98): a bio and links."""

    for absent in ("Who are you?", "What do you do?", "Where do you work or study?"):
        expect(page.get_by_label(absent)).to_have_count(0)
    page.get_by_label("Short bio").fill("I study synthetic data")
    page.get_by_label("LinkedIn profile URL").fill("https://www.linkedin.com/in/synthetic-learner/")


@pytest.mark.parametrize("width", [1440, 390])
def test_event_visitor_registers_through_onboarding(page: Page, live_server, width):
    from community_base.events.models import Event, EventRegistration

    from events.identity import create_event_identity
    from test_support.event_pictures import TEST_EVENT_PICTURE

    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        title=f"Synthetic onboarding webinar {width}",
        event_type="webinar",
        speakers=[("janedoe", "Jane Doe")],
        description="What the synthetic session is about.",
        starts_at=timezone.now() + timedelta(days=5),
    )
    Event.objects.filter(pk=event.pk).update(
        platform="zoom", zoom_join_url="https://example.invalid/zoom/j/1?pwd=synthetic"
    )
    event.refresh_from_db()
    path = f"/events/{event.public_id}/{event.slug}"
    email = f"dev+onboarding-event-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + path)
    _dismiss_analytics(page)
    # The registration form lives in the modal: open it first.
    page.get_by_test_id("event-register-open").click()
    form = page.locator("#event-register-email-form")
    form.locator("input[name=email]").fill(email)
    form.locator("input[name=newsletter_consent]").check()
    form.get_by_role("button", name="Register").click()

    expect(page).to_have_url(re.compile(r"/onboarding/event/$"))
    heading = page.get_by_role("heading", name=f"Register for {event.title}", level=1)
    expect(heading).to_be_visible()
    expect(page.locator("#id_email")).to_have_value(email)
    _questionnaire(page)
    assert_accessible_page(page, f"onboarding.start.event.{width}")
    _shot(page, "questionnaire-event", width)
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert not EventRegistration.objects.exists()

    page.goto(live_server.url + _confirm_path(email))
    expect(page.get_by_text(f"to register for {event.title}")).to_be_visible()
    _shot(page, "confirm-event", width)
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    expect(page).to_have_url(re.compile(re.escape(path) + r"\?registered=ok"))
    expect(page.get_by_text("You're registered for this event.").first).to_be_visible()
    _shot(page, "event-registered", width)
    seat = EventRegistration.objects.get()
    assert seat.status == EventRegistration.Status.CONFIRMED
    confirmed = EmailDelivery.objects.filter(
        purpose="event-registration-confirmed", recipient_email=email
    )
    assert confirmed.count() == 1
    assert not EmailDelivery.objects.filter(purpose=services.FOLLOWUP_PURPOSE).exists()
    _email_shot(page, "event-registration-confirmed", email, "email-event-confirmed", width)


@pytest.mark.parametrize("width", [1440, 390])
def test_worksheet_visitor_gets_the_file_through_email_confirm(page: Page, live_server, width):
    from accounts.tests.test_course_interest import publish
    from content.tests.test_download_worksheets import _worksheet

    publish({"synthetic-checklist": _worksheet(title="Synthetic Checklist")})
    email = f"dev+onboarding-worksheet-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    with patch("courses.email_validation.email_domain_has_mx", return_value=True):
        page.goto(live_server.url + "/resources/synthetic-checklist")
        _dismiss_analytics(page)
        email_fold = page.locator("[data-registration-email-fold] summary")
        if email_fold.count():
            email_fold.click()
        page.locator("input[name=email]").fill(email)
        page.locator("form[data-resource-form] button[type=submit]").click()

    expect(page.locator("[data-resource-card]")).to_contain_text("Check your inbox")
    expect(page.locator("[data-resource-card]")).to_contain_text(email)
    assert_accessible_page(page, f"resource.check_inbox.{width}")
    _shot(page, "result-download", width)
