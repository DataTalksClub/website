"""Real form submissions preserve CSRF without disclosing private links externally."""

import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from slack_access.models import Application, Membership
from slack_access.tests.test_invite_redirect_csp import form_action_allows

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

CHOICE = "/community/slack/join"
VOUCH = "/community/slack/join/vouch"
NAME = "Synthetic Person"
BIO = "I study data pipelines and want to learn with the community."


def _person(name):
    user = get_user_model().objects.create_user(username=name, email=f"dev+{name}@dtcdev.click")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def _sign_in(page, live_server, user=None):
    """A fresh browser: analytics stay off, so the consent banner never covers a page."""
    page.context.clear_cookies()
    cookies = [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    if user is not None:
        client = Client()
        client.force_login(user)
        session = django_settings.SESSION_COOKIE_NAME
        cookies.append(
            {"name": session, "value": client.cookies[session].value, "url": live_server.url}
        )
    page.context.add_cookies(cookies)


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_slack_forms_submit_with_browser_csrf_and_private_redirect(
    page, live_server, settings, width
):
    settings.SLACK_INVITE_URL = "https://join.slack.com/t/synthetic/shared_invite/test"
    applicant = _person(f"slack-browser-applicant-{width}")
    sponsor = _person(f"slack-browser-sponsor-{width}")
    membership = Membership.objects.create(user=sponsor, slack_user_id=f"USYNTH{width}")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, applicant)
    # Without a request the private request page sends the person to the method
    # chooser, and the private pages still withhold themselves from referrers.
    response = page.goto(live_server.url + reverse("slack-access:application"))
    assert response.headers["referrer-policy"] == "same-origin"
    expect(page).to_have_url(live_server.url + CHOICE)
    assert not Application.objects.filter(user=applicant).exists()

    # The vouch method's page: the community profile is the one profile, so an
    # account without a bio first goes to the editor every member uses.
    response = page.goto(live_server.url + VOUCH)
    assert response.headers["referrer-policy"] == "same-origin"
    expect(page.get_by_role("heading", name="One more step")).to_be_visible()
    page.get_by_role("link", name="Complete community profile").click()
    expect(page).to_have_url(
        re.compile(re.escape(live_server.url) + r"/accounts/welcome/\?next=.*$")
    )
    # The community profile form the step opens: the registration fields it
    # always asks, and the bio that makes the profile shareable.
    page.get_by_label("Name", exact=True).fill(NAME)
    country = page.get_by_label("Country")
    country.fill("Germany")
    option = page.locator(".country-combobox-option").filter(has_text="Germany").first
    if option.count() and option.is_visible():
        option.click()
    page.get_by_label("Role").select_option("data_engineer")
    page.get_by_label("About me").fill(BIO)
    page.get_by_role("button", name="Save and continue").click()
    expect(page).to_have_url(re.compile(re.escape(live_server.url + VOUCH) + r"#vouch-link$"))
    expect(page.get_by_role("heading", name="One more step")).to_have_count(0)

    # Invalid and valid HTML POSTs both go through the browser and Django CSRF.
    vouch_form = (
        page.locator("form").filter(has=page.get_by_role("button", name="Get my vouch link")).first
    )
    vouch_form.get_by_role("button", name="Get my vouch link").click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    assert not Application.objects.filter(user=applicant).exists()
    for box in vouch_form.get_by_role("checkbox").all():
        box.check()
    vouch_form.get_by_role("button", name="Get my vouch link").click()
    expect(page).to_have_url(re.compile(re.escape(live_server.url + VOUCH) + r"(?:#vouch-link)?$"))
    expect(page.get_by_role("heading", name="Your vouch link")).to_be_visible()
    application = Application.objects.get(user=applicant)
    # The consent the form recorded is what members read behind the link.
    assert application.vouch_profile_consented_at is not None
    assert application.vouch_bio == BIO

    page.goto(live_server.url + reverse("slack-access:application"))
    expect(page.get_by_text("Status: Awaiting approval", exact=True)).to_be_visible()
    manual_addition = page.get_by_role("button", name="Request manual addition", exact=True)
    expect(manual_addition).to_have_count(0)

    _sign_in(page, live_server, sponsor)
    page.goto(live_server.url + reverse("slack-access:vouch", args=[application.vouch_key]))
    expect(page.locator("main").get_by_text(BIO)).to_be_visible()
    page.get_by_label(
        "I've checked who this person is and accept responsibility for vouching for them."
    ).check()
    page.get_by_role("button", name="Confirm my vouch", exact=True).click()
    expect(page.get_by_text("Your vouch is recorded.", exact=False)).to_be_visible()
    application.refresh_from_db()
    assert application.sponsor_id == membership.pk

    assert application.state == Application.State.APPROVED
    _sign_in(page, live_server, applicant)
    page.goto(live_server.url + reverse("slack-access:application"))
    # The request page offers the same invite the approval email carries.
    expect(page.get_by_role("button", name="Join DataTalks.Club Slack", exact=True)).to_be_visible()
    invite_url = EmailDelivery.objects.get(
        template_key="slack-access", recipient_user=applicant
    ).context_data["invite_url"]
    page.goto(live_server.url + urlsplit(invite_url).path)
    application.refresh_from_db()
    assert application.redirect_consumed_at is None

    observed = []

    def redeem_without_provider_request(route):
        if route.request.method != "POST":
            route.continue_()
            return
        # Exercise the actual browser headers and server mutation, then intercept
        # the redirect response so no provider request or invitation is sent.
        assert route.request.headers.get("origin") == live_server.url
        result = route.fetch(max_redirects=0)
        assert result.status == 302
        assert result.headers["location"] == settings.SLACK_INVITE_URL
        assert result.headers["referrer-policy"] == "same-origin"
        # Chromium and WebKit apply ``form-action`` to the redirect of a form
        # POST. Playwright cannot route a redirect hop, so the policy on this
        # very response is checked instead: it must let the browser go on to
        # Slack, or the click does nothing after the server recorded it.
        assert form_action_allows(
            result.headers["content-security-policy"], settings.SLACK_INVITE_URL
        )
        observed.append(result.status)
        route.fulfill(status=200, content_type="text/plain", body="Controlled redirect intercepted")

    path = urlsplit(page.url).path
    page.route(live_server.url + path, redeem_without_provider_request)
    confirm_url = page.url
    for _ in range(2):
        # Opening is not joining: the same link works again until the join.
        page.goto(confirm_url)
        page.get_by_role("button", name="Continue to Slack", exact=True).click()
        expect(page.get_by_text("Controlled redirect intercepted", exact=True)).to_be_visible()
    application.refresh_from_db()
    assert observed == [302, 302]
    assert application.redirect_consumed_at is not None
    assert application.redirect_digest

    consumed_at = application.redirect_consumed_at
    screenshots = Path(".tmp/screenshots/slack-manual-addition")
    screenshots.mkdir(parents=True, exist_ok=True)
    status_pages = {
        "vouch": VOUCH,
        "linkedin": reverse("slack-access:join-linkedin"),
        "request": reverse("slack-access:application"),
    }
    for name, status_path in status_pages.items():
        page.goto(live_server.url + status_path)
        expect(manual_addition).to_be_visible()
        page.screenshot(path=screenshots / f"{name}-used-{width}.png", full_page=True)

    manual_addition.click()
    expect(page).to_have_url(live_server.url + status_pages["request"])
    receipt = page.get_by_role("heading", name="Manual addition requested", exact=True)
    for name, status_path in status_pages.items():
        page.goto(live_server.url + status_path)
        expect(receipt).to_be_visible()
        expect(manual_addition).to_have_count(0)
        overflow = page.evaluate(
            "document.documentElement.scrollWidth > document.documentElement.clientWidth"
        )
        assert not overflow
        page.screenshot(path=screenshots / f"{name}-received-{width}.png", full_page=True)
    application.refresh_from_db()
    assert application.redirect_consumed_at == consumed_at
