"""Slack profile-completion step and existing-member access in a real browser (intake 2955fb98).

Synthetic accounts only. Captures the design evidence (phone, desktop, wide)
under ``.tmp/screenshots/slack-profile-step``.
"""

from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models.learner_profile import LearnerProfile
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access.existing_member import WORKSPACE_URL
from slack_access.models import Application, Membership, RosterMember

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
SCREENSHOTS = Path(".tmp/screenshots/slack-profile-step")
SCREENSHOTS.mkdir(parents=True, exist_ok=True)
WORKSPACE = "TSYNTHPW01"
WIDTHS = [390, 1440, 1920]


def _person(name, **profile):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", first_name="Synthetic", last_name="Person"
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if profile:
        LearnerProfile.objects.update_or_create(user=user, defaults=profile)
    return user


def _sign_in(page: Page, live_server, user) -> None:
    page.context.clear_cookies()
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


def _shot(page: Page, name: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{width}.png"), full_page=True)


def _no_sideways_scroll(page: Page) -> None:
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, overflow


@pytest.mark.parametrize("width", WIDTHS)
def test_signed_out_landing_offers_sign_in_and_account_creation(page: Page, live_server, width):
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(live_server.url + "/slack")
    hero = page.locator(".slack-hero-actions")
    expect(hero.get_by_role("link", name="Create a free account", exact=True)).to_be_visible()
    expect(hero.get_by_role("link", name="Sign in", exact=True)).to_be_visible()
    expect(page.locator("form[data-onboarding-form]")).to_have_count(0)
    _no_sideways_scroll(page)
    _shot(page, "landing-signed-out", width)
    page.goto(live_server.url + "/slack?join=1#join")
    panel = page.locator('[data-slack-join="signin"]')
    expect(panel).to_be_visible()
    expect(panel.get_by_role("link", name="Sign in", exact=True)).to_have_attribute(
        "href", "/accounts/login/?next=%2Fslack%3Fjoin%3D1%23join"
    )
    expect(page.get_by_label("Short bio")).to_have_count(0)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.join.signin.{width}")
    panel.scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"join-signed-out-{width}.png"))


@pytest.mark.parametrize("width", WIDTHS)
def test_profile_step_prefills_saves_and_reads_back(page: Page, live_server, width):
    user = _person(
        f"slack-profile-{width}",
        about_me="I build synthetic pipelines",
        linkedin_url="https://www.linkedin.com/in/synthetic-person/",
        company_name="Synthetic Corp",
    )
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, user)
    page.goto(live_server.url + "/slack")
    page.locator(".slack-hero-actions").get_by_role("link", name="Join Slack", exact=True).click()
    expect(page).to_have_url(f"{live_server.url}/slack?join=1#join")
    panel = page.locator('[data-slack-join="form"]')
    expect(panel.get_by_role("heading", name="Complete your profile", level=2)).to_be_visible()
    expect(page.get_by_label("Short bio")).to_have_value("I build synthetic pipelines")
    expect(page.get_by_label("LinkedIn profile URL")).to_have_value(
        "https://www.linkedin.com/in/synthetic-person/"
    )
    for absent in ("Who are you?", "Where do you work or study?", "Email"):
        expect(page.get_by_label(absent, exact=True)).to_have_count(0)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.profile-step.{width}")
    panel.scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"join-form-prefilled-{width}.png"))
    _shot(page, "join-form-prefilled-full", width)

    # A failed submit stays on /slack with the errors and the typed values.
    page.get_by_label("X profile URL").fill("https://example.com/not-x")
    panel.get_by_role("button", name="Request access", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    expect(page.get_by_label("X profile URL")).to_have_value("https://example.com/not-x")
    assert "/slack?join=1" in page.url
    _no_sideways_scroll(page)
    page.locator('[data-slack-join="form"]').scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"join-form-error-{width}.png"))

    page.get_by_label("X profile URL").fill("https://x.com/synth_person")
    page.get_by_label("Personal website").fill("https://synthetic.example/")
    page.locator('[data-slack-join="form"]').get_by_role(
        "button", name="Request access", exact=True
    ).click()
    expect(page.get_by_text("Status: Awaiting approval", exact=True)).to_be_visible()
    _shot(page, "request-pending", width)
    application = Application.objects.get(user=user)
    assert application.state == Application.State.PENDING
    profile = LearnerProfile.objects.get(user=user)
    assert profile.about_me == "I build synthetic pipelines"

    page.goto(live_server.url + "/slack?join=1#join")
    expect(page.locator('[data-slack-join="application"]')).to_be_visible()
    _no_sideways_scroll(page)
    page.locator('[data-slack-join="application"]').scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"join-has-request-{width}.png"))

    page.goto(live_server.url + "/accounts/settings/")
    expect(page.get_by_label("X profile URL")).to_have_value("https://x.com/synth_person")
    expect(page.locator("#id_personal_website_url")).to_have_value("https://synthetic.example/")
    _no_sideways_scroll(page)
    page.get_by_label("X profile URL").scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"settings-x-field-{width}.png"))


@pytest.mark.parametrize("width", WIDTHS)
def test_existing_member_sees_workspace_access(page: Page, live_server, settings, width):
    settings.SLACK_WORKSPACE_ID = WORKSPACE
    user = _person(f"slack-member-{width}")
    membership = Membership.objects.create(user=user, slack_user_id=f"UPW{width}")
    RosterMember.objects.create(
        workspace_id=WORKSPACE,
        slack_user_id=membership.slack_user_id,
        membership=membership,
        slack_state="active",
        baseline_validated=True,
        state_source="roster",
        state_recorded_at=timezone.now(),
    )
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, user)
    page.goto(live_server.url + "/slack?join=1#join")
    expect(
        page.get_by_role("heading", name="You're already in DataTalks.Club Slack", level=2)
    ).to_be_visible()
    expect(page.get_by_role("link", name="Open Slack", exact=True)).to_have_attribute(
        "href", WORKSPACE_URL
    )
    expect(page.get_by_label("Short bio")).to_have_count(0)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.already-member.{width}")
    page.locator('[data-slack-join="member"]').scroll_into_view_if_needed()
    page.screenshot(path=str(SCREENSHOTS / f"join-already-member-{width}.png"))
    assert not Application.objects.filter(user=user).exists()
