"""Partner codes: Studio create/disable through the browser, and the public link.

The public link lands on the Slack join method chooser
(``/community/slack/join/``, #670) with the code as ``?partner=``, signed out
and signed in alike; the chooser offers each method on its own page and the
method pages carry the code through sign-in into the request.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from courses.models.learner_profile import LearnerProfile
from partners.models import PartnerCode

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/partner-codes")


def _operator(name):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", is_staff=True
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label="core", codename="access_studio"),
        Permission.objects.get(content_type__app_label="partners", codename="manage_partner_codes"),
    )
    return user


def _member(name):
    user = get_user_model().objects.create_user(username=name, email=f"dev+{name}@dtcdev.click")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def _sign_in(page, live_server, user):
    client = Client()
    client.force_login(user)
    page.context.add_cookies(
        [
            {
                "name": django_settings.SESSION_COOKIE_NAME,
                "value": client.cookies[django_settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )


def _shot(page, name, width):
    keep_off = page.get_by_role("button", name="Keep analytics off")
    if keep_off.count() and keep_off.first.is_visible():
        keep_off.first.click()
    page.evaluate("document.activeElement && document.activeElement.blur()")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"{name}-{width}.png", full_page=True)


@pytest.mark.parametrize("width", [1440, 390])
def test_operator_creates_and_disables_a_code_and_the_link_routes(page, live_server, width):
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, _operator(f"partner-operator-{width}"))

    page.goto(live_server.url + reverse("studio:partner-code-list"))
    expect(page.get_by_role("heading", name="Partner codes", level=1)).to_be_visible()
    _shot(page, "studio-list-empty", width)

    # An invalid destination is refused with a field-linked error summary.
    page.get_by_label("Partner or company").fill("Acme Corp")
    page.get_by_label("Campaign destination").fill("https://elsewhere.example/")
    page.get_by_role("button", name="Create code", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    _shot(page, "studio-form-error", width)

    page.get_by_label("Campaign destination").fill("/community/slack/")
    page.get_by_label("Redemption limit").fill("25")
    page.get_by_label("Company email domain").fill("example.com")
    page.get_by_role("button", name="Create code", exact=True).click()
    expect(page.get_by_text("Partner code created.", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="ACME-CORP", level=1)).to_be_visible()
    _shot(page, "studio-detail", width)

    page.goto(live_server.url + reverse("studio:partner-code-list"))
    expect(page.get_by_role("cell", name="0 / 25")).to_be_visible()
    # Nothing is clipped: on a phone each code stacks with its column labels.
    frame = page.locator(".admin-scroll").first
    assert frame.evaluate("el => el.scrollWidth <= el.clientWidth"), "the code list overflows"
    if width < 576:
        redemptions = page.locator('td[data-label="Redemptions"]')
        label = redemptions.evaluate("el => getComputedStyle(el, '::before').content")
        assert label == '"Redemptions"', label
    _shot(page, "studio-list", width)

    # The public link remembers the code and opens the method chooser with it
    # (#670). Signed out the chooser is a choice, not a form: every method's
    # own link carries the code, and picking one asks sign-in to come back to
    # that method. Signed in, the member's method page shows the code and
    # carries it into the request's own form.
    visitor = page.context.browser.new_context(viewport={"width": width, "height": 900})
    try:
        public = visitor.new_page()
        public.goto(live_server.url + "/p/acme-corp/")
        landed = urlsplit(public.url)
        assert landed.path == "/community/slack/join/", public.url
        assert parse_qs(landed.query) == {"partner": ["ACME-CORP"]}, public.url
        expect(public.locator("main form")).to_have_count(0)
        for method in ("vouch", "linkedin", "code"):
            link = public.locator("main").locator(
                f'a[href="/community/slack/join/{method}/?partner=ACME-CORP"]'
            )
            expect(link).to_be_visible()
        SCREENSHOTS.mkdir(parents=True, exist_ok=True)
        public.screenshot(path=SCREENSHOTS / f"public-join-signed-out-{width}.png")

        # The vouch method sends the visitor to sign in and back to that
        # method, code included.
        public.locator("main").locator(
            'a[href="/community/slack/join/vouch/?partner=ACME-CORP"]'
        ).click()
        expect(public).to_have_url(re.compile(r"/accounts/login/\?next="))
        assert parse_qs(urlsplit(public.url).query).get("next") == [
            "/community/slack/join/vouch/?partner=ACME-CORP"
        ], public.url

        visitor_member = _member(f"partner-visitor-{width}")
        LearnerProfile.objects.create(
            user=visitor_member, about_me="I build synthetic dashboards at Acme Corp."
        )
        _sign_in(public, live_server, visitor_member)
        public.goto(live_server.url + "/community/slack/join/vouch/?partner=ACME-CORP")
        expect(public.locator("main")).to_contain_text("Partner code: ACME-CORP")
        expect(public.locator('form input[name="partner"]')).to_have_value("ACME-CORP")

        code = PartnerCode.objects.get(code="ACME-CORP")
        page.goto(live_server.url + reverse("studio:partner-code-detail", args=[code.public_id]))
        page.get_by_role("button", name="Disable code", exact=True).click()
        expect(page.get_by_text("Partner code disabled.", exact=False)).to_be_visible()

        public.goto(live_server.url + "/p/ACME-CORP/")
        expect(
            public.get_by_role("heading", name="This partner link is not available")
        ).to_be_visible()
        _shot(public, "public-unavailable", width)
    finally:
        visitor.close()
