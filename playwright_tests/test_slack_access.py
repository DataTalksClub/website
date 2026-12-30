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
from django.utils import timezone
from playwright.sync_api import expect

from slack_access import services
from slack_access.models import Application, Decision, Membership

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

CHOICE = "/community/slack/join"
VOUCH = "/community/slack/join/vouch"
SEND = "Send my Slack invitation"
ON_ITS_WAY = "Your Slack invitation is on its way"
SLACK_HOST = re.compile(r"^https?://([^/]+\.)?slack\.com(?:[:/]|$)")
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


def _refuse_slack(page):
    """Abort and record any request the browser makes to a Slack host.

    Nothing in this flow may leave the site for Slack; the list must stay empty.
    """

    seen = []

    def refuse(route):
        seen.append(route.request.url)
        route.abort()

    page.context.route(SLACK_HOST, refuse)
    return seen


def _status_pages():
    return {
        "vouch": VOUCH,
        "linkedin": reverse("slack-access:join-linkedin"),
        "request": reverse("slack-access:application"),
    }


def _no_sideways_scroll(page):
    return not page.evaluate(
        "document.documentElement.scrollWidth > document.documentElement.clientWidth"
    )


def _confirm(page, live_server, button):
    """Press ``button`` and return the server's own answer to that POST."""

    current_path = urlsplit(page.url).path
    request_page = reverse("slack-access:application")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and urlsplit(response.url).path == current_path
        )
    ) as answer:
        button.click()
    response = answer.value
    headers = response.all_headers()
    assert response.request.headers.get("origin") == live_server.url
    assert response.status == 302
    assert headers["location"] == request_page
    assert headers["referrer-policy"] == "same-origin"
    assert not SLACK_HOST.match(headers["location"])
    # The policy no longer lets a form on this site post on to a Slack invite host.
    form_action = next(
        part
        for part in headers["content-security-policy"].split(";")
        if part.strip().startswith("form-action")
    )
    assert "join.slack.com" not in form_action and "*.slack.com" not in form_action
    expect(page).to_have_url(live_server.url + request_page)
    assert "slack.com" not in page.content()
    return response


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_slack_forms_submit_with_browser_csrf_and_the_invite_stays_on_site(
    page, live_server, settings, width
):
    # A shared link is configured, and the browser must still never be sent to it.
    settings.SLACK_INVITE_URL = "https://join.slack.com/t/synthetic/shared_invite/test"
    slack_requests = _refuse_slack(page)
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
    screenshots = Path(".tmp/screenshots/slack-bound-invite")
    screenshots.mkdir(parents=True, exist_ok=True)
    send = page.get_by_role("button", name=SEND, exact=True)
    receipt = page.get_by_role("heading", name=ON_ITS_WAY, exact=True)
    # Every status page offers the one confirmation, addressed to the account's email.
    for name, status_path in _status_pages().items():
        page.goto(live_server.url + status_path)
        expect(page.get_by_role("heading", name="Your request is approved")).to_be_visible()
        expect(send).to_be_visible()
        expect(page.locator("main").get_by_text(applicant.email).first).to_be_visible()
        expect(manual_addition).to_have_count(0)
        assert _no_sideways_scroll(page)
        page.screenshot(path=screenshots / f"{name}-approved-{width}.png", full_page=True)

    # The emailed link: opening it shows the confirm page and records nothing.
    invite_url = EmailDelivery.objects.get(
        template_key="slack-access", recipient_user=applicant
    ).context_data["invite_url"]
    confirm_url = live_server.url + urlsplit(invite_url).path
    page.goto(confirm_url)
    expect(send).to_be_visible()
    expect(page.locator("main").get_by_text(applicant.email).first).to_be_visible()
    assert _no_sideways_scroll(page)
    page.screenshot(path=screenshots / f"confirm-{width}.png", full_page=True)
    application.refresh_from_db()
    assert application.redirect_consumed_at is None
    requests = Decision.objects.filter(application=application, action="request_invite_review")
    assert not requests.exists()

    # The real click, with the browser's own headers and CSRF token: the server
    # records the confirmation and the browser stays on the site.
    _confirm(page, live_server, send)
    expect(receipt).to_be_visible()
    expect(send).to_have_count(0)
    application.refresh_from_db()
    consumed_at = application.redirect_consumed_at
    assert consumed_at is not None
    assert application.redirect_digest
    assert requests.count() == 1

    # Confirming is not joining: the same link still answers, and writes nothing.
    page.goto(confirm_url)
    _confirm(page, live_server, send)
    expect(receipt).to_be_visible()
    application.refresh_from_db()
    assert application.redirect_consumed_at == consumed_at
    assert requests.count() == 1
    assert Decision.objects.filter(application=application, action="redeem").count() == 1

    for name, status_path in _status_pages().items():
        page.goto(live_server.url + status_path)
        expect(receipt).to_be_visible()
        expect(page.locator("main").get_by_text(applicant.email).first).to_be_visible()
        expect(send).to_have_count(0)
        expect(manual_addition).to_have_count(0)
        assert _no_sideways_scroll(page)
        page.screenshot(path=screenshots / f"{name}-on-its-way-{width}.png", full_page=True)
    assert slack_requests == []


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_an_invite_opened_before_this_flow_asks_for_the_invitation(
    page, live_server, settings, width
):
    """Legacy state: opened under the old redirect, so consumed with no request."""

    settings.SLACK_INVITE_URL = "https://join.slack.com/t/synthetic/shared_invite/test"
    slack_requests = _refuse_slack(page)
    applicant = _person(f"slack-browser-legacy-{width}")
    sponsor = _person(f"slack-browser-legacy-sponsor-{width}")
    membership = Membership.objects.create(user=sponsor, slack_user_id=f"ULEGACY{width}")
    application = services.apply(applicant, sponsor=membership)
    Application.objects.filter(pk=application.pk).update(
        state=Application.State.APPROVED,
        approved_at=timezone.now(),
        redirect_consumed_at=timezone.now(),
    )
    requests = Decision.objects.filter(application=application, action="request_invite_review")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, applicant)
    page.goto(live_server.url + reverse("slack-access:application"))
    send = page.get_by_role("button", name=SEND, exact=True)
    expect(send).to_be_visible()
    expect(page.locator('input[name="action"][value="request_invite_review"]')).to_have_count(1)
    expect(page.locator('input[name="action"][value="redeem"]')).to_have_count(0)
    expect(page.get_by_role("button", name="Request manual addition", exact=True)).to_have_count(0)
    expect(page.locator("main").get_by_text(applicant.email).first).to_be_visible()
    assert _no_sideways_scroll(page)
    screenshots = Path(".tmp/screenshots/slack-bound-invite")
    screenshots.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshots / f"legacy-opened-{width}.png", full_page=True)

    _confirm(page, live_server, send)
    expect(page.get_by_role("heading", name=ON_ITS_WAY, exact=True)).to_be_visible()
    expect(send).to_have_count(0)
    assert requests.count() == 1
    assert not Decision.objects.filter(application=application, action="redeem").exists()
    assert slack_requests == []
