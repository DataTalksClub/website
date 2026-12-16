"""Browser coverage for the community profile an applicant shares with Slack members.

What the applicant consents to show — display name, bio and the profile's own
links — is what a member reads on the shareable vouch page; the profile is
completed where every member edits it, and the vouch method's consent (and,
when the profile changed since, "Share my updated profile") publishes it
(#670). Synthetic accounts only; both themes and the reviewed widths.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.conf import settings as django_settings
from django.urls import reverse
from playwright.sync_api import Page, expect

from courses.models.learner_profile import LearnerProfile
from playwright_tests.accessibility_support import assert_accessible_page
from playwright_tests.test_slack_join_methods import (
    BIO,
    SHARE_AGAIN,
    VOUCH,
    _at,
    _error_summary,
    _fill_profile_form,
    _form_of,
    _get_vouch_link,
    _no_sideways_scroll,
    _offered_vouch_link,
    _one_more_step,
    _open,
    _press,
    _profile_form,
    _save_profile_form,
    _sign_in,
    _tick_every_box,
)
from slack_access import services
from slack_access.models import Application

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-vouch-profile"

NAME = "Synthetic Public Name"
NEW_BIO = "I now build real-time pipelines and mentor newcomers."
PROFILES = {
    "https://www.linkedin.com/in/synthetic-vouch/": "LinkedIn profile",
    "https://github.com/synthetic-vouch": "GitHub",
    "https://x.com/synthetic_vouch": "X",
    "https://synthetic.example/about": "Website",
}


def _known_applicant(name):
    """An applicant whose community profile is ready to share: name, bio, links."""
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user(
        username=name,
        email=f"{name}@example.invalid",
        first_name="Synthetic",
        last_name="Public Name",
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    LearnerProfile.objects.create(
        user=user,
        about_me=BIO,
        linkedin_url="https://www.linkedin.com/in/synthetic-vouch/",
        github_url="https://github.com/synthetic-vouch",
        x_url="https://x.com/synthetic_vouch",
        personal_website_url="https://synthetic.example/about",
    )
    return user


def _known_member(name):
    """A current Slack member with a verified address: the account a voucher signs in with."""
    from allauth.account.models import EmailAddress
    from django.contrib.auth import get_user_model

    from slack_access.models import Membership

    user = get_user_model().objects.create_user(username=name, email=f"{name}@example.invalid")
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    Membership.objects.create(user=user, slack_user_id=f"U{name[-20:].upper().replace('-', '')}")
    return user


def _shot(page: Page, state: str, width: int) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    for dark in (False, True):
        page.evaluate("dark => window.applyDarkModePreference(dark)", dark)
        expect(page.locator("body.dark-mode")).to_have_count(int(dark))
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.screenshot(
            path=str(SCREENSHOTS / f"{state}-{width}-{'dark' if dark else 'light'}.png"),
            full_page=True,
        )


def _share_link(live_server, application) -> str:
    return live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])


@pytest.mark.parametrize("width", [360, 390, 768, 1440, 1920])
def test_applicant_profile_reaches_the_member_vouch_page(page: Page, live_server, width):
    applicant = _known_applicant(f"vouch-applicant-{width}")
    member = _known_member(f"vouch-member-{width}")
    page.set_viewport_size({"width": width, "height": 800 if width == 360 else 900})

    # The applicant accepts the rules and consents on the vouch method's page.
    _sign_in(page, live_server, applicant)
    _open(page, live_server, VOUCH)
    expect(_one_more_step(page)).to_have_count(0)
    _get_vouch_link(page)
    link = _offered_vouch_link(page)
    application = Application.objects.get(user=applicant)
    assert link == _share_link(live_server, application)
    assert application.vouch_bio == BIO

    # The applicant's own view of the share link: what members will read.
    page.goto(link)
    expect(
        page.get_by_role("heading", name="Your community profile as members see it")
    ).to_be_visible()
    # The display name is drawn once here (own view), under the heading.
    expect(page.get_by_text(NAME, exact=True)).to_have_count(1)
    expect(page.get_by_text(BIO, exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="Confirm my vouch")).to_have_count(0)
    _no_sideways_scroll(page)
    _shot(page, "owner-profile", width)

    # The member reads the profile before the responsibility warning.
    _sign_in(page, live_server, member)
    page.goto(link)
    expect(page.get_by_role("heading", name=NAME)).to_be_visible()
    for line in BIO.splitlines():
        expect(page.get_by_text(line, exact=False)).to_be_visible()
    links = page.locator(".slack-vouch-links-list a")
    expect(links).to_have_count(len(PROFILES))
    for index, (url, _label) in enumerate(PROFILES.items()):
        listed = links.nth(index)
        expect(listed).to_have_attribute("href", url)
        expect(listed).to_have_attribute("rel", "noopener noreferrer nofollow")
        assert listed.bounding_box()["height"] >= 43.5
        expect(listed).to_have_text(f"{url.removeprefix('https://')} (opens in a new tab)")
        expect(listed).to_be_visible()
    warning = page.locator("#slack-responsibility-warning")
    assert links.last.bounding_box()["y"] < warning.bounding_box()["y"]
    expect(warning).to_contain_text("both accounts can be suspended")
    acknowledgement = page.get_by_label(
        "I've checked who this person is and accept responsibility for vouching for them."
    )
    expect(acknowledgement).not_to_be_checked()
    expect(page.locator("main")).not_to_contain_text(applicant.email)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_accessible_page(page, f"slack.vouch-profile.{width}")
    _shot(page, "member-profile", width)

    # Signed out, the page offers to sign in and shows none of the profile.
    _sign_in(page, live_server)
    page.goto(link)
    expect(page.get_by_role("heading", name=NAME)).to_have_count(0)
    expect(page.locator(".slack-vouch-links-list")).to_have_count(0)
    sign_in = page.locator("main").get_by_role("link", name="Sign in")
    assert sign_in.count() and urlsplit(sign_in.first.get_attribute("href")).path == (
        "/accounts/login/"
    )
    _shot(page, "signed-out-profile", width)


@pytest.mark.parametrize("width", [360, 390, 768, 1440, 1920])
def test_existing_applicant_shares_their_community_profile(page: Page, live_server, width):
    applicant = _known_member(f"existing-vouch-applicant-{width}")
    # The shared display name is the account's own name: members read it.
    applicant.first_name, applicant.last_name = "Synthetic", "Public Name"
    applicant.save(update_fields=["first_name", "last_name"])
    # The X profile is an account-settings field, not one the editor asks for.
    LearnerProfile.objects.create(user=applicant, x_url="https://x.com/synthetic_vouch")
    member = _known_member(f"existing-vouch-member-{width}")
    application = services.apply(applicant)
    link = _share_link(live_server, application)
    page.set_viewport_size({"width": width, "height": 800 if width == 360 else 900})

    # A member reaches a request whose applicant has shared nothing yet.
    _sign_in(page, live_server, member)
    page.goto(link)
    expect(
        page.get_by_text("The applicant hasn't shared a community profile yet.", exact=False)
    ).to_be_visible()
    expect(page.get_by_text(BIO.splitlines()[0], exact=False)).to_have_count(0)
    _shot(page, "member-profile-unshared", width)

    # The applicant's own view says what members see and where to complete it.
    _sign_in(page, live_server, applicant)
    page.goto(link)
    expect(
        page.get_by_role("heading", name="Your community profile as members see it")
    ).to_be_visible()
    expect(
        page.get_by_text("Members do not see your community profile yet.", exact=False)
    ).to_be_visible()
    share = page.get_by_role("link", name="Complete community profile")
    expect(share).to_be_visible()
    _shot(page, "owner-profile-unshared", width)

    # The step opens the community profile editor; saving returns to the method.
    share.click()
    page.wait_for_load_state()
    form = _profile_form(page)
    saved = _fill_profile_form(page, form)
    assert saved.get("about_me") == BIO
    _save_profile_form(page, form)
    _at(page, VOUCH)

    # The consent-only form publishes the profile as it is now.
    expect(_one_more_step(page)).to_have_count(0)
    _get_vouch_link(page)
    application.refresh_from_db()
    assert application.vouch_profile_consented_at is not None
    assert application.vouch_bio == BIO
    assert application.vouch_display_name == NAME

    # The member reads it.  The name is the heading here and nowhere else:
    # exactly one visible copy.
    _sign_in(page, live_server, member)
    page.goto(link)
    expect(page.get_by_role("heading", name=NAME)).to_be_visible()
    expect(page.get_by_text(NAME, exact=True)).to_have_count(1)
    links = page.locator(".slack-vouch-links-list a")
    expect(links).to_have_count(len(PROFILES))
    _shot(page, "member-profile-shared", width)

    if width != 1440:
        return

    # A later profile edit waits for a new confirmation: members keep reading
    # the version they were shown until the applicant shares again.
    LearnerProfile.objects.filter(user=applicant).update(about_me=NEW_BIO)
    _sign_in(page, live_server, applicant)
    page.goto(link)
    expect(
        page.get_by_text("Your community profile changed since you approved it.", exact=False)
    ).to_be_visible()
    expect(page.get_by_text(BIO, exact=False)).to_be_visible()
    expect(page.get_by_text(NEW_BIO, exact=False)).to_have_count(0)
    _shot(page, "owner-profile-stale", width)
    page.goto(live_server.url + VOUCH)
    # Sharing again is a real consent: a submit without the tick is refused in
    # place -- the consent error rides the same "Share my updated profile"
    # form, the old link and the stale warning keep their places, and nothing
    # is published.
    share_form = _form_of(page, SHARE_AGAIN)
    expect(share_form).to_be_visible()
    _press(page, share_form, SHARE_AGAIN)
    expect(_error_summary(page)).to_be_visible()
    expect(page.get_by_text("Your community profile changed", exact=False)).to_be_visible()
    assert _offered_vouch_link(page) == link
    application.refresh_from_db()
    assert application.vouch_bio == BIO
    assert application.vouch_display_name == NAME

    # The tick consents to the new version; the member reads it.
    _tick_every_box(share_form)
    _press(page, share_form, SHARE_AGAIN)
    expect(page.get_by_text("Your community profile changed", exact=False)).to_have_count(0)

    # The member now reads the version the applicant approved last.
    _sign_in(page, live_server, member)
    page.goto(link)
    expect(page.get_by_text(NEW_BIO, exact=False)).to_be_visible()
    expect(page.get_by_text(BIO, exact=False)).to_have_count(0)
    _shot(page, "member-profile-updated", width)
