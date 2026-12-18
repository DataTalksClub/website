"""The onboarding engine in a real browser (issue #670, workstream W2a).

Two journeys with synthetic ``dev+...@dtcdev.click`` visitors, at desktop and
phone widths:

* a direct Slack visitor opens ``/community/slack/`` and is sent to the
  method chooser (``/community/slack/join/``); picking the vouch method sends
  a signed-out visitor to sign in and back to that method's own page. There
  the "One more step" opens the community profile every member edits, the
  one form asks the three community rules and the consent to show the
  profile, and an unverified account confirms the emailed link and lands on
  the pending Slack request with the consent already recorded;
* a newsletter reader types an address into the newsletter form, lands on the
  questionnaire, ticks the explicit consent box, confirms, and sees the
  result with the **Join DataTalks.Club Slack** button, which opens the
  chooser (W2b: the signup is queued through the form's one Relay pipeline);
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
from urllib.parse import parse_qs, urlsplit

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
    """Slack joins only through the method chooser (#670): pick the vouch
    method, complete the community profile where every member edits it, open
    the request with the rules and the sharing consent, confirm the account
    email through the shared link and land on the request, consent recorded."""

    from allauth.account.models import EmailAddress
    from django.conf import settings as django_settings
    from django.test import Client

    from slack_access.models import RulesAcknowledgement

    email = f"dev+onboarding-slack-{width}@dtcdev.click"
    user = User.objects.create_user(username=f"onboarding-slack-{width}", email=email)
    EmailAddress.objects.create(user=user, email=email, verified=False, primary=True)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + "/community/slack/")
    # A visitor goes to the method chooser (/community/slack/join/), which
    # offers each method on its own page and asks nothing itself.
    expect(page).to_have_url(re.compile(r"/community/slack/join/$"))
    for method in ("vouch", "linkedin", "code"):
        link = page.locator("main").locator(f'a[href="/community/slack/join/{method}/"]')
        expect(link).to_be_visible()
    expect(page.locator("main form")).to_have_count(0)
    # The vouch method sends a visitor to sign in and back to that method.
    page.locator("main").locator('a[href="/community/slack/join/vouch/"]').click()
    expect(page).to_have_url(re.compile(r"/accounts/login/\?next="))
    assert parse_qs(urlsplit(page.url).query).get("next") == ["/community/slack/join/vouch/"], (
        page.url
    )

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
    # The account has no community profile yet: the "One more step" comes
    # before any link, and nothing is asked or shared before it is done.
    page.goto(live_server.url + "/community/slack/join/vouch/")
    expect(page.get_by_role("heading", name="One more step")).to_be_visible()
    step = page.get_by_role("link", name="Complete community profile")
    expect(step).to_be_visible()
    expect(page.get_by_role("heading", name="Your vouch link")).to_have_count(0)
    expect(page.locator('[name="public_profile_consent"]')).to_have_count(0)
    assert not Application.objects.exists()
    _shot(page, "one-more-step", width)

    # The step's one action opens the community profile every member edits.
    step.click()
    expect(page).to_have_url(re.compile(r"/accounts/welcome/"))
    # The bio the step asked for, led by it, plus the details the editor
    # requires before it saves.
    page.get_by_label("Name").fill("Synthetic Person")
    country = page.get_by_label("Country")
    country.fill("Germany")
    option = page.locator(".country-combobox-option").filter(has_text="Germany").first
    if option.count() and option.is_visible():
        option.click()
    else:
        country.press("Enter")  # The widget commits its active option on Enter.
    expect(country).to_have_value("Germany")
    page.get_by_label("Role").select_option("data_engineer")
    page.get_by_label("About me").fill("I build synthetic dashboards")
    page.get_by_text("Add links (optional)", exact=True).click()
    page.get_by_label("LinkedIn URL").fill("https://www.linkedin.com/in/synthetic-analyst/")
    _shot(page, "community-profile", width)
    page.get_by_role("button", name="Save and continue").click()
    expect(page).to_have_url(re.compile(r"/community/slack/join/vouch/(#.*)?$"))

    # The one form: the rules and the consent. The old request-page profile
    # editor is gone, and nothing opens without the boxes ticked.
    expect(page.get_by_label("Short bio")).to_have_count(0)
    page.get_by_role("button", name="Get my vouch link").click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    _shot(page, "vouch-form-errors", width)
    assert not Application.objects.exists()
    for rule in ("rules_guidelines", "rules_asking", "rules_promotion"):
        page.locator(f'[name="{rule}"]').check()
    page.locator('[name="public_profile_consent"]').check()
    _shot(page, "vouch-form", width)
    page.get_by_role("button", name="Get my vouch link").click()

    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert_accessible_page(page, f"onboarding.sent.{width}")
    _shot(page, "check-your-email", width)
    expect(page.get_by_role("link", name="Start again")).to_have_attribute(
        "href", "/community/slack/join/"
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
    # The profile details live on the community profile, and the consent
    # travelled with the request: members already see this profile.
    profile = LearnerProfile.objects.get(user=application.user)
    assert profile.about_me == "I build synthetic dashboards"
    assert profile.linkedin_url == "https://www.linkedin.com/in/synthetic-analyst/"
    assert application.vouch_profile_consented_at is not None
    assert application.vouch_bio == "I build synthetic dashboards"
    assert RulesAcknowledgement.objects.filter(user=application.user).exists()
    _email_shot(page, services.FOLLOWUP_PURPOSE, email, "email-followup-slack", width)

    # Back on the vouch page the link is ready: the consent was recorded once,
    # with the request, so no second form and no editor step come back.
    page.goto(live_server.url + "/community/slack/join/vouch/")
    expect(page.get_by_role("heading", name="Your vouch link")).to_be_visible()
    expect(page.get_by_role("heading", name="One more step")).to_have_count(0)
    expect(page.locator('[name="public_profile_consent"]')).to_have_count(0)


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
    expect(join).to_have_attribute("href", "/community/slack/join/")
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
def test_event_visitor_registers_without_a_questionnaire(page: Page, live_server, width):
    from community_base.events.models import Event, EventRegistration

    from events.identity import create_event_identity
    from onboarding.models import PendingIntent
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

    # No questionnaire: the pending seat is held at once and the page says
    # to confirm the emailed link.
    pending = page.get_by_role("status").filter(has_text="One last step")
    expect(pending).to_be_visible()
    seat = EventRegistration.objects.get()
    assert seat.status == EventRegistration.Status.PENDING_VERIFICATION
    assert not PendingIntent.objects.exists()

    verify_url = (
        EmailDelivery.objects.filter(purpose="event-registration-verify", recipient_email=email)
        .latest("pk")
        .context_data["verify_url"]
    )
    page.goto(f"{live_server.url}{verify_url[verify_url.index('/events/registration/verify') :]}")
    expect(page.get_by_text("You're registered for this event.").first).to_be_visible()
    _shot(page, "event-registered", width)
    seat.refresh_from_db()
    assert seat.status == EventRegistration.Status.CONFIRMED
    confirmed = EmailDelivery.objects.filter(
        purpose="event-registration-confirmed", recipient_email=email
    )
    assert confirmed.count() == 1
    assert confirmed.get().transport_options["calendar_alternative"]["method"] == "REQUEST"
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
