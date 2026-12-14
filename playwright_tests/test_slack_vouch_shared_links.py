"""Browser coverage for the public profile an applicant shares with Slack members."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page, expect

from courses.models.learner_profile import LearnerProfile
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access import services
from slack_access.models import Application, Membership

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
SCREENSHOTS = Path(".tmp/screenshots/slack-vouch-profile")
NAME = "Synthetic Public Name"
BIO = "I build data pipelines.\nI help other learners debug their projects."
PROFILES = {
    "LinkedIn profile URL": "https://www.linkedin.com/in/synthetic-vouch/",
    "GitHub profile URL": "https://github.com/synthetic-vouch",
    "X profile": "https://x.com/synthetic_vouch",
    "Personal website": "https://synthetic.example/" + "long-page-slug-" * 8 + "about",
}


def _person(name, **profile):
    user = get_user_model().objects.create_user(
        username=name, email=f"{name}@example.invalid", first_name="Synthetic", last_name="Person"
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if profile:
        LearnerProfile.objects.update_or_create(user=user, defaults=profile)
    return user


def _sign_in(page: Page, live_server, user=None) -> None:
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


def _shot(page: Page, state: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    for dark in (False, True):
        theme = "dark" if dark else "light"
        page.evaluate("dark => window.applyDarkModePreference(dark)", dark)
        expect(page.locator("body.dark-mode")).to_have_count(int(dark))
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.screenshot(path=str(SCREENSHOTS / f"{state}-{width}-{theme}.png"), full_page=True)


@pytest.mark.parametrize("width", [360, 390, 768, 1440, 1920])
def test_applicant_profile_reaches_the_member_vouch_page(page, live_server, width):
    applicant = _person(f"vouch-applicant-{width}")
    member = _person(f"vouch-member-{width}")
    Membership.objects.create(user=member, slack_user_id=f"UWHO{width:04d}")
    page.set_viewport_size({"width": width, "height": 800 if width == 360 else 900})

    _sign_in(page, live_server, applicant)
    page.goto(f"{live_server.url}/slack?join=1#join")
    panel = page.locator('[data-slack-join="form"]')
    name = panel.get_by_label("Display name", exact=True)
    expect(name).to_have_value("Synthetic Person")
    name.fill(NAME)
    panel.get_by_label("Short bio").fill(BIO)
    for field, url in PROFILES.items():
        panel.get_by_label(field, exact=False).fill(url)
    consent = panel.locator('[name="public_profile_consent"]')
    expect(consent).not_to_be_checked()
    consent.check()
    for rule in ("rules_guidelines", "rules_asking", "rules_promotion"):
        panel.locator(f'[name="{rule}"]').check()
    panel.get_by_role("button", name="Request access", exact=True).click()
    expect(page.get_by_role("button", name="Copy vouch link")).to_be_visible()
    application = Application.objects.get(user=applicant)
    vouch_url = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])

    page.goto(vouch_url)
    expect(page.get_by_role("heading", name="Your vouch profile")).to_be_visible()
    expect(page.get_by_text(NAME, exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Confirm my vouch")).to_have_count(0)
    _shot(page, "owner-profile", width)
    page.get_by_role("link", name="Edit your vouch profile").click()
    editor = page.locator("#vouch-links")
    expect(editor.get_by_label("Display name", exact=True)).to_have_value(NAME)
    expect(editor.get_by_label("Short bio")).to_have_value(BIO)
    _shot(page, "edit-profile", width)

    _sign_in(page, live_server, member)
    page.goto(vouch_url)
    expect(page.get_by_role("heading", name=NAME)).to_be_visible()
    for line in BIO.splitlines():
        expect(page.get_by_text(line, exact=False)).to_be_visible()
    links = page.locator(".slack-vouch-links-list a")
    expect(links).to_have_count(len(PROFILES))
    for index, url in enumerate(PROFILES.values()):
        link = links.nth(index)
        expect(link).to_have_attribute("href", url)
        expect(link).to_have_attribute("rel", "noopener noreferrer nofollow")
        assert link.bounding_box()["height"] >= 43.5
    warning = page.locator("#slack-responsibility-warning")
    assert links.last.bounding_box()["y"] < warning.bounding_box()["y"]
    expect(page.get_by_role("button", name="Confirm my vouch")).to_be_visible()
    expect(page.locator("main")).not_to_contain_text(applicant.email)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_accessible_page(page, f"slack.vouch-profile.{width}")
    _shot(page, "member-profile", width)

    _sign_in(page, live_server)
    page.goto(vouch_url)
    expect(page.get_by_role("heading", name=NAME)).to_have_count(0)
    expect(page.locator(".slack-vouch-links-list")).to_have_count(0)
    sign_in = page.locator("main").get_by_role("link", name="Sign in")
    assert urlsplit(sign_in.get_attribute("href")).path == "/accounts/login/"


@pytest.mark.parametrize("width", [360, 390, 768, 1440, 1920])
def test_existing_applicant_can_complete_their_vouch_profile(page, live_server, width):
    applicant = _person("existing-vouch-applicant", about_me=BIO)
    member = _person("existing-vouch-member")
    Membership.objects.create(user=member, slack_user_id="UWHOEXISTING")
    application = services.apply(applicant)
    vouch_url = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])

    page.set_viewport_size({"width": width, "height": 800 if width == 360 else 900})
    _sign_in(page, live_server, member)
    page.goto(vouch_url)
    expect(
        page.get_by_text("The applicant hasn’t shared a vouch profile yet.", exact=False)
    ).to_be_visible()
    expect(page.get_by_text(BIO.splitlines()[0], exact=False)).to_have_count(0)
    _shot(page, "member-profile-unshared", width)

    _sign_in(page, live_server, applicant)
    page.goto(vouch_url)
    expect(page.get_by_role("button", name="Confirm my vouch")).to_have_count(0)
    _shot(page, "owner-profile-unshared", width)
    page.get_by_role("link", name="Complete your vouch profile").click()
    editor = page.locator("#vouch-links")
    expect(editor.get_by_label("Display name", exact=True)).to_have_value("Synthetic Person")
    expect(editor.get_by_label("Short bio")).to_have_value(BIO)
    editor.locator('[name="public_profile_consent"]').check()
    editor.get_by_role("button", name="Save vouch profile").click()
    expect(page.get_by_role("status").filter(has_text="Vouch profile saved.")).to_be_visible()

    _sign_in(page, live_server, member)
    page.goto(vouch_url)
    expect(page.get_by_role("heading", name="Synthetic Person")).to_be_visible()
    expect(page.get_by_text(BIO.splitlines()[-1], exact=False)).to_be_visible()
    expect(page.locator(".slack-vouch-links-list")).to_have_count(0)
    _shot(page, "member-profile-bio-only", width)
