"""The community profile step and existing-member access in a real browser.

The profile is completed where every member edits it: the vouch method's "One
more step" opens the About-you editor, prefilled from the account's profile,
and saving returns to the vouch link; the rules and the sharing consent are
the vouch page's one form; a current member sees workspace access instead of
any of it (intake 2955fb98, #670). Synthetic accounts only; design evidence
(phone, desktop, wide, both themes) under ``.tmp/screenshots/slack-profile-step``.
"""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest
from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from community_base.mail.models import EmailDelivery
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models.learner_profile import LearnerProfile
from onboarding import services
from playwright_tests.accessibility_support import assert_accessible_page
from playwright_tests.test_slack_join_methods import (
    BIO,
    CHOICE,
    GET_VOUCH_LINK,
    LINKEDIN,
    VOUCH,
    _at,
    _choose,
    _complete_profile_control,
    _error_summary,
    _expect_chooser,
    _fill_profile_form,
    _form_of,
    _get_vouch_link,
    _no_sideways_scroll,
    _one_more_step,
    _open,
    _press,
    _profile_form,
    _save_profile_form,
    _sign_in,
)
from slack_access.existing_member import WORKSPACE_URL
from slack_access.models import Application, Membership, RosterMember

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-profile-step"
WORKSPACE = "TSYNTHPW01"
WIDTHS = [360, 390, 1440, 1920]


def _person(name, **profile):
    user = get_user_model().objects.create_user(
        username=name,
        email=f"dev+{name}@dtcdev.click",
        first_name="Synthetic",
        last_name="Person",
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if profile:
        LearnerProfile.objects.update_or_create(user=user, defaults=profile)
    return user


def _shot(page: Page, name: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{width}.png"), full_page=True)


def _theme(page: Page, dark: bool) -> None:
    page.evaluate("dark => window.applyDarkModePreference(dark)", dark)
    expect(page.locator("body.dark-mode")).to_have_count(int(dark))


@pytest.mark.parametrize("width", [1440, 390])
@pytest.mark.parametrize("open_in_new_browser", [False, True], ids=["same-browser", "new-browser"])
def test_email_signup_returns_to_the_vouch_method(
    page: Page, live_server, width: int, open_in_new_browser: bool
):
    """A fresh signup is asked to confirm its address ("One last step"), and
    confirming returns to the method it picked; with the profile shared, the
    rules-and-consent submit opens the request at once."""
    email = f"slack-signup-{int(open_in_new_browser)}-{width}@example.invalid"
    password = "a-sufficiently-long-password-1"
    page.set_viewport_size({"width": width, "height": 900})

    # The chooser is public; the vouch method is where a visitor gets an account.
    _sign_in(page, live_server)
    _open(page, live_server, CHOICE)
    _choose(page, "vouch")
    _at(page, "/accounts/login/")
    page.goto(live_server.url + f"/accounts/signup/?next={quote(VOUCH)}")
    signup = page.locator("form.entrance-form")
    signup.locator('[name="email"]').fill(email)
    signup.locator('[name="password1"]').fill(password)
    signup.locator('[name="password2"]').fill(password)
    signup.get_by_role("button", name="Create account", exact=True).click()
    expect(page.get_by_role("heading", name="One last step")).to_be_visible()
    assert not Application.objects.exists()
    _shot(page, "one-last-step", width)
    user = get_user_model().objects.get(email=email)

    # Confirming the account email proves the address and signs the visitor in,
    # back on the method they picked. The site confirms addresses with allauth's
    # HMAC keys: there is no EmailConfirmation row to read, so the test derives
    # the signed key from the address and opens it with the ``next`` the emailed
    # link carries (``AccountAdapter.get_email_confirmation_url``).
    address = EmailAddress.objects.get(email=email)
    assert not address.verified
    key = EmailConfirmationHMAC(address).key
    if open_in_new_browser:
        # The emailed link is opened in a browser of its own.
        page.context.clear_cookies()
    page.goto(live_server.url + f"/accounts/confirm-email/{key}/?next={quote(VOUCH)}")
    page.get_by_role("button", name="Confirm my email", exact=True).click()

    if not open_in_new_browser:
        # The same browser finishes the signup's staged sign-in on the method.
        _at(page, VOUCH)
    else:
        # A confirmed address does not carry a session into a fresh browser:
        # the method asks for the account first, and comes back after sign-in.
        _at(page, "/accounts/login/")
        login = page.locator("form.auth-form")
        login.locator('[name="login"]').fill(email)
        login.locator('[name="password"]').fill(password)
        login.get_by_role("button", name="Sign in", exact=True).click()
        _at(page, VOUCH)

    # No community profile yet: the method's one step opens the editor.
    expect(_one_more_step(page)).to_be_visible()
    _complete_profile_control(page).click()
    page.wait_for_load_state()
    _at(page, "/accounts/welcome/")
    form = _profile_form(page)
    saved = _fill_profile_form(page, form)
    _save_profile_form(page, form)
    _at(page, VOUCH)
    profile = LearnerProfile.objects.get(user=user)
    assert profile.about_me == saved["about_me"]

    # With the address proven and the profile shared, the request opens at once.
    _get_vouch_link(page)
    application = Application.objects.get(user=user)
    assert application.state == Application.State.PENDING
    assert application.vouch_profile_consented_at is not None, (
        "the consent accepted with the rules travels with the request"
    )
    assert not EmailDelivery.objects.filter(purpose=services.VERIFY_PURPOSE).exists(), (
        "the proven account address spares the request its own verification round"
    )
    _shot(page, "slack-request-link-ready", width)


@pytest.mark.parametrize("width", WIDTHS)
def test_signed_out_landing_and_chooser_offer_account_creation(page: Page, live_server, width):
    """The shared landing carries one fixed Join Slack link to the chooser; the
    chooser lists the methods and the methods ask for an account first."""
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server)
    page.goto(live_server.url + "/slack")
    hero = page.locator(".slack-hero-actions")
    expect(hero.get_by_role("link", name="Join Slack", exact=True)).to_have_attribute(
        "href", "/community/slack/join/"
    )
    expect(page.locator("form[data-onboarding-form]")).to_have_count(0)
    _no_sideways_scroll(page)
    for dark in (False, True):
        _theme(page, dark)
        _shot(page, f"landing-signed-out-{'dark' if dark else 'light'}", width)

    _open(page, live_server, CHOICE)
    _expect_chooser(page)
    expect(page.locator("main form")).to_have_count(0)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.join.signin.{width}")
    for dark in (False, True):
        _theme(page, dark)
        _shot(page, f"chooser-signed-out-{'dark' if dark else 'light'}", width)

    # Each method asks for an account before anything else, and comes back.
    for path in (VOUCH, LINKEDIN):
        _open(page, live_server, path)
        _at(page, "/accounts/login/")
        assert parse_qs(urlsplit(page.url).query).get("next") == [path], page.url


@pytest.mark.parametrize("width", WIDTHS)
def test_profile_step_prefills_saves_and_reads_back(page: Page, live_server, width):
    """The editor is prefilled from the profile, a refused save keeps what was
    typed, saving returns to the vouch link, and Account settings reads it all
    back (the old join form's contract, one source of truth)."""
    user = _person(
        f"slack-profile-{width}",
        linkedin_url="https://www.linkedin.com/in/synthetic-person/",
        company_name="Synthetic Corp",
    )
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, user)
    _open(page, live_server, VOUCH)
    # A profile without a bio is what the step is for.
    expect(_one_more_step(page)).to_be_visible()
    _complete_profile_control(page).click()
    page.wait_for_load_state()
    _at(page, "/accounts/welcome/")

    form = _profile_form(page)
    # The editor is prefilled from the profile; the bio is the one gap, and it
    # is the point of the return (first on the page, focused).
    expect(form.locator('[name="linkedin_url"]')).to_have_value(
        "https://www.linkedin.com/in/synthetic-person/"
    )
    expect(form.locator('[name="company_name"]')).to_have_value("Synthetic Corp")
    expect(form.locator('[name="about_me"]')).to_have_value("")
    expect(page.locator("main").get_by_text("Add links (optional)", exact=True)).to_be_visible()
    assert_accessible_page(page, f"slack.profile-step.{width}")
    _shot(page, "editor-prefilled", width)

    # A refused save keeps what was typed: the bio is required on this return
    # (it is what members read behind the link), the links are optional and
    # stay folded until asked for. The form carries ``novalidate`` from the
    # server on this return, so a real Save click reaches the server, and the
    # refused save answers with the page's own error summary -- the site's one
    # error presentation -- focused.
    name = form.locator('[name="certificate_name"]')
    name.fill("Synthetic Public Name")
    form.get_by_role("button", name=re.compile("save", re.I)).click()
    page.wait_for_load_state()
    expect(_error_summary(page)).to_be_visible()
    expect(_error_summary(page)).to_be_focused()
    expect(name).to_have_value("Synthetic Public Name")
    # The refused save's page is member-facing: Django ``{# #}`` comments are
    # single-line syntax, and a multiline one once rendered verbatim above the
    # error summary here (regression: ``editor-error-390``). The save is a real
    # click that reaches the server, and the error render must answer it with
    # the same editor DOM -- no leaked developer comment anywhere on the page.
    editor_text = page.locator("body").inner_text()
    assert "{#" not in editor_text
    assert "On the Slack vouch return" not in editor_text
    _shot(page, "editor-error", width)

    # The name identifies the person to members and the bio is what they read;
    # both are required, and a bare domain gets its scheme on save.
    saved = _fill_profile_form(page, form)
    assert saved.get("about_me") == BIO
    _save_profile_form(page, form)
    _at(page, VOUCH)

    # Read back from the profile, then from Account settings.
    profile = LearnerProfile.objects.get(user=user)
    assert profile.about_me == BIO
    assert profile.personal_website_url == "https://synthetic.example/"
    page.goto(live_server.url + "/accounts/settings/")
    expect(page.locator("#id_about_me")).to_have_value(BIO)
    expect(page.locator("#id_personal_website_url")).to_have_value("https://synthetic.example/")
    _no_sideways_scroll(page)
    _shot(page, "settings-reads-back", width)

    # The step is gone; the one form remains, and consent is not optional.
    page.goto(live_server.url + VOUCH)
    expect(_one_more_step(page)).to_have_count(0)
    _press(page, _form_of(page, GET_VOUCH_LINK), GET_VOUCH_LINK)
    expect(_error_summary(page)).to_be_visible()
    assert not Application.objects.filter(user=user).exists()
    _shot(page, "consent-error", width)
    _get_vouch_link(page)

    application = Application.objects.get(user=user)
    assert application.state == Application.State.PENDING
    assert application.vouch_profile_consented_at is not None
    assert profile.about_me == BIO
    _shot(page, "request-pending", width)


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
    # The chooser hands a current member to the request page, which is the
    # workspace-access page: no questionnaire, nothing written or sent.
    _open(page, live_server, CHOICE)
    _at(page, "/community/slack/")
    expect(page.get_by_role("heading", name="You're already in Slack")).to_be_visible()
    expect(page.get_by_role("link", name="Open Slack", exact=True)).to_have_attribute(
        "href", WORKSPACE_URL
    )
    expect(page.get_by_label("Short bio")).to_have_count(0)
    expect(page.get_by_role("link", name="Invite someone you know")).to_be_visible()
    assert not Application.objects.filter(user=user).exists()
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.already-member.{width}")
    for dark in (False, True):
        _theme(page, dark)
        _shot(page, f"already-member-{'dark' if dark else 'light'}", width)
