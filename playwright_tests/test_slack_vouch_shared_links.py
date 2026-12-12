"""The links an applicant shares on their vouch page, in a real browser (intake 7e1fa8d3).

Synthetic accounts only. Captures the design evidence (phone, desktop, wide;
light and dark) under ``.tmp/screenshots/slack-vouch-links``.
"""

import re
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Locator, Page, expect

from courses.models.learner_profile import LearnerProfile
from playwright_tests.accessibility_support import assert_accessible_page
from slack_access import services
from slack_access.models import Application, Membership, SharedLink

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]
SCREENSHOTS = Path(".tmp/screenshots/slack-vouch-links")
WIDTHS = [390, 1440, 1920]
DARK_AT = {390, 1440}
LINKEDIN = "https://www.linkedin.com/in/synthetic-vouch/"
SLACK = "https://datatalks-club.slack.com/team/U0123456789"
POST_X = "https://x.com/synthetic_vouch/status/1234567890"
LONG_POST = "https://www.reddit.com/r/dataengineering/comments/abc123/" + "a-long-title-" * 14
BOX = "Show my LinkedIn profile on my vouch page"
NOTE = (
    "Add links that help a member recognize you. Members who open your vouch request can "
    "see the links you choose to share."
)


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


def _sign_in(page: Page, live_server, user) -> None:
    page.context.clear_cookies()
    if user is None:
        return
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


def _theme(page: Page, dark: bool) -> None:
    """The shell's own theme switch, defined on every page."""
    page.evaluate(f"window.applyDarkModePreference({'true' if dark else 'false'})")
    expect(page.locator("body.dark-mode")).to_have_count(1 if dark else 0)


def _no_sideways_scroll(page: Page) -> None:
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 1, overflow


def _shot(page: Page, name: str, width: int, target: Locator | None = None) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    theme = "dark" if page.locator("body.dark-mode").count() else "light"
    path = SCREENSHOTS / f"{name}-{width}-{theme}.png"
    if target is not None:
        target.scroll_into_view_if_needed()
        target.screenshot(path=str(path))
    else:
        page.screenshot(path=str(path), full_page=True)


def _in_both_themes(page: Page, width: int, name: str, target: Locator | None) -> None:
    """The evidence in light, and on a phone and a desktop in dark as well."""
    _shot(page, name, width, target)
    if width in DARK_AT:
        _theme(page, dark=True)
        _shot(page, name, width, target)
        _theme(page, dark=False)


def _links(application) -> list[tuple[str, str]]:
    return [(row.kind, row.url) for row in application.shared_links.all()]


def _open_join_form(page: Page, live_server, user, width: int) -> Locator:
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, user)
    page.goto(live_server.url + "/slack?join=1#join")
    panel = page.locator('[data-slack-join="form"]')
    expect(panel.get_by_role("heading", name="Complete your profile", level=2)).to_be_visible()
    return panel


def _open_request_fold(page: Page, live_server, application) -> Locator:
    page.goto(live_server.url + reverse("slack-access:application"))
    fold = page.locator("#vouch-links")
    expect(fold).to_be_attached()
    return fold


@pytest.mark.parametrize("width", WIDTHS)
def test_an_applicant_shares_links_and_a_member_sees_them(page: Page, live_server, width):
    user = _person(
        f"vouch-links-{width}",
        about_me="I build synthetic pipelines",
        linkedin_url=LINKEDIN,
        x_url="https://x.com/synthetic_kept",
    )
    member = _person(f"vouch-member-{width}")
    Membership.objects.create(user=member, slack_user_id=f"UVL{width:04d}")

    # The join form asks under its disclosure; the profile's LinkedIn is an unticked offer.
    panel = _open_join_form(page, live_server, user, width)
    section = panel.locator(".slack-vouch-links")
    section.scroll_into_view_if_needed()
    expect(section.get_by_role("heading", name="Help members recognize you")).to_be_visible()
    expect(section.get_by_text(NOTE)).to_be_visible()
    box = section.get_by_label(BOX)
    expect(box).not_to_be_checked()
    expect(section.get_by_text("www.linkedin.com/in/synthetic-vouch/")).to_be_visible()
    expect(section.locator("details")).not_to_have_attribute("open", "")
    # The profile's own links are still asked, ahead of the section.
    expect(panel.get_by_label("X profile URL")).to_have_value("https://x.com/synthetic_kept")
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.vouch-links.join.{width}")
    _in_both_themes(page, width, "join-form-section", section)

    section.get_by_label("Slack profile URL (optional)", exact=True).fill(SLACK)
    section.get_by_label("Public post URL (optional)", exact=True).fill(POST_X)
    box.check()
    panel.get_by_role("button", name="Request access", exact=True).click()
    expect(page).to_have_url(re.compile(r"/community/slack/(#join)?$"))
    application = Application.objects.get(user=user)
    assert _links(application) == [
        ("linkedin", LINKEDIN),
        ("slack", SLACK),
        ("post", POST_X),
    ]
    assert LearnerProfile.objects.get(user=user).linkedin_url == LINKEDIN

    # The request keeps its vouch link; the fold under it holds what was chosen.
    fold = _open_request_fold(page, live_server, application)
    expect(fold.locator("#vouch-links-title")).to_contain_text("(3)")
    expect(fold).not_to_have_attribute("open", "")
    _no_sideways_scroll(page)
    _in_both_themes(page, width, "request-fold-closed", fold)
    fold.locator("summary").first.click()
    expect(fold.get_by_label(BOX)).to_be_checked()
    expect(fold.get_by_label("Slack profile URL (optional)", exact=True)).to_have_value(SLACK)
    expect(fold.get_by_label("Public post URL (optional)", exact=True)).to_have_value(POST_X)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.vouch-links.fold.{width}")
    _in_both_themes(page, width, "request-fold-open", fold)

    # The applicant's own vouch page shows what members get, and no vouch form.
    vouch = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])
    page.goto(vouch)
    expect(page.get_by_role("heading", name="Links members see on your vouch page")).to_be_visible()
    expect(page.get_by_role("link", name="Change them on your request page")).to_be_visible()
    expect(page.locator(".row-list a")).to_have_count(3)
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.vouch-links.own.{width}")
    _in_both_themes(page, width, "vouch-own", page.locator("main"))

    # A verified member reads the list before the decision.
    _sign_in(page, live_server, member)
    page.goto(vouch)
    expect(page.get_by_role("heading", name="Links the applicant shared")).to_be_visible()
    expect(
        page.get_by_text("A Slack profile may require access to that workspace.")
    ).to_be_visible()
    listing = page.locator(".row-list")
    expect(listing.locator("a")).to_have_count(3)
    expect(listing.locator("a").nth(0)).to_have_attribute("href", LINKEDIN)
    expect(listing.locator("a").nth(0)).to_have_attribute("target", "_blank")
    expect(listing.locator("a").nth(0)).to_have_attribute("rel", "noopener noreferrer nofollow")
    expect(listing.locator(".mono-label")).to_have_text(
        ["LinkedIn profile", "Slack profile", "Post on X"]
    )
    expect(page.get_by_role("button", name="Confirm my vouch")).to_be_visible()
    _no_sideways_scroll(page)
    assert_accessible_page(page, f"slack.vouch-links.member.{width}")
    _in_both_themes(page, width, "vouch-member", page.locator("main"))

    # Signed out, the page has no list and signs back in to the same address.
    _sign_in(page, live_server, None)
    page.goto(vouch)
    expect(
        page.get_by_text("Sign in with your verified Slack member account to vouch.")
    ).to_be_visible()
    expect(page.locator(".row-list")).to_have_count(0)
    expect(page.get_by_text("www.linkedin.com/in/synthetic-vouch/")).to_have_count(0)
    expect(page.locator("main").get_by_role("link", name="Sign in", exact=True)).to_have_attribute(
        "href", re.compile(r"^/accounts/login/\?next=")
    )

    # Back as the applicant: an empty save is the opt-out.
    _sign_in(page, live_server, user)
    fold = _open_request_fold(page, live_server, application)
    fold.locator("summary").first.click()
    fold.get_by_label(BOX).uncheck()
    fold.get_by_label("Slack profile URL (optional)", exact=True).fill("")
    fold.get_by_label("Public post URL (optional)", exact=True).fill("")
    fold.get_by_role("button", name="Save links", exact=True).click()
    expect(page).to_have_url(f"{live_server.url}/community/slack/?links=saved#vouch-links")
    expect(page.locator("#vouch-links")).to_have_attribute("open", "")
    expect(page.get_by_role("status").filter(has_text="Saved.")).to_have_text(
        "Saved. Members who open your vouch link see no links."
    )
    expect(page.locator("#vouch-links-title")).to_contain_text("(none yet)")
    expect(page.locator("#vouch-links").get_by_label(BOX)).not_to_be_checked()
    assert SharedLink.objects.filter(application=application).count() == 0
    _in_both_themes(page, width, "request-fold-opted-out", page.locator("#vouch-links"))

    # The member's page says so in one line; the vouch itself is as it was.
    _sign_in(page, live_server, member)
    page.goto(vouch)
    expect(page.get_by_text("The applicant shared no links.")).to_be_visible()
    expect(page.locator(".row-list")).to_have_count(0)
    page.get_by_label(re.compile("accept responsibility for vouching")).check()
    page.get_by_role("button", name="Confirm my vouch", exact=True).click()
    expect(page.get_by_text("Your vouch is recorded.")).to_be_visible()
    expect(page.get_by_text("The applicant shared no links.")).to_have_count(0)
    application.refresh_from_db()
    assert application.state == Application.State.APPROVED


def test_an_invalid_link_keeps_the_form_and_what_was_typed(page: Page, live_server):
    width = 390
    user = _person(
        "vouch-links-retry", about_me="I build synthetic pipelines", linkedin_url=LINKEDIN
    )
    panel = _open_join_form(page, live_server, user, width)
    section = panel.locator(".slack-vouch-links")
    section.get_by_label("Slack profile URL (optional)", exact=True).fill(SLACK)
    section.get_by_label(BOX).check()
    section.locator("summary").first.click()
    section.get_by_label("Public post URL 2 (optional)", exact=True).fill(
        "https://example.invalid/x"
    )
    panel.get_by_role("button", name="Request access", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    section = page.locator('[data-slack-join="form"] .slack-vouch-links')
    expect(section.get_by_label(BOX)).to_be_checked()
    expect(section.get_by_label("Slack profile URL (optional)", exact=True)).to_have_value(SLACK)
    expect(section.get_by_label("Public post URL 2 (optional)", exact=True)).to_have_value(
        "https://example.invalid/x"
    )
    # The fold that holds the error is open.
    expect(section.locator("details")).to_have_attribute("open", "")
    expect(section.get_by_text("Enter a valid link to a public post")).to_be_visible()
    assert not Application.objects.filter(user=user).exists()
    _no_sideways_scroll(page)
    assert_accessible_page(page, "slack.vouch-links.join-error")
    _shot(page, "join-form-error", width, section)
    # Fixing the one field sends the request with everything that was kept.
    section.get_by_label("Public post URL 2 (optional)", exact=True).fill(POST_X)
    page.locator('[data-slack-join="form"]').get_by_role("button", name="Request access").click()
    expect(page).to_have_url(re.compile(r"/community/slack/(#join)?$"))
    application = Application.objects.get(user=user)
    assert _links(application) == [("linkedin", LINKEDIN), ("slack", SLACK), ("post", POST_X)]


@pytest.mark.parametrize("width", [360, 390])
def test_long_links_wrap_on_a_small_phone(page: Page, live_server, width):
    user = _person(f"vouch-links-long-{width}", about_me="I build synthetic pipelines")
    application = services.apply(user, sponsor=None)
    member = _person(f"vouch-links-long-member-{width}")
    Membership.objects.create(user=member, slack_user_id=f"UVLLONG{width}")
    page.set_viewport_size({"width": width, "height": 800})
    _sign_in(page, live_server, user)
    fold = _open_request_fold(page, live_server, application)
    fold.locator("summary").first.click()
    fold.get_by_label("LinkedIn profile URL (optional)", exact=True).fill(LINKEDIN)
    fold.get_by_label("Public post URL (optional)", exact=True).fill(LONG_POST)
    fold.get_by_role("button", name="Save links", exact=True).click()
    expect(page.locator("#vouch-links")).to_have_attribute("open", "")
    _no_sideways_scroll(page)
    _in_both_themes(page, width, "request-fold-long-link", page.locator("#vouch-links"))
    _sign_in(page, live_server, member)
    page.goto(live_server.url + reverse("slack-access:vouch", args=[application.vouch_key]))
    expect(page.locator(".row-list a")).to_have_count(2)
    _no_sideways_scroll(page)
    assert_accessible_page(page, "slack.vouch-links.long")
    _shot(page, "vouch-member-long-link", width, page.locator("main"))


@pytest.mark.parametrize("width", [390, 768, 820])
def test_touch_targets_and_each_fold_marker_follow_their_own_state(page: Page, live_server, width):
    user = _person(f"vouch-links-touch-{width}", about_me="I build synthetic pipelines")
    application = services.apply(user, sponsor=None)
    SharedLink.objects.bulk_create(
        [
            SharedLink(application=application, kind="linkedin", url=LINKEDIN),
            SharedLink(application=application, kind="slack", url=SLACK),
            SharedLink(application=application, kind="post", url=POST_X),
        ]
    )
    Application.objects.filter(pk=application.pk).update(
        shared_links_saved_at=application.created_at
    )
    page.set_viewport_size({"width": width, "height": 900})
    # No chevron transition to catch half-way (design-system.css drops it here).
    page.emulate_media(reduced_motion="reduce")
    _sign_in(page, live_server, user)

    # The owner's preview: complete copy first, the edit link after the list,
    # and every link a touch target of at least 44px.
    page.goto(live_server.url + reverse("slack-access:vouch", args=[application.vouch_key]))
    links = page.locator(".slack-vouch-links-list a, .slack-vouch-links-edit")
    expect(links).to_have_count(4)
    for index in range(4):
        assert links.nth(index).bounding_box()["height"] >= 43.5, (width, index)
    listing = page.locator(".slack-vouch-links-list").bounding_box()
    edit = page.locator(".slack-vouch-links-edit").bounding_box()
    assert edit["y"] > listing["y"] + listing["height"] - 1
    _no_sideways_scroll(page)

    # An open outer fold does not turn the closed inner one: each marker is its own.
    fold = _open_request_fold(page, live_server, application)
    fold.locator("summary").first.click()
    outer = fold.locator("summary").first.locator(".faq-fold-marker")
    inner = fold.locator(".slack-vouch-links-more > summary .faq-fold-marker")
    transform = "e => getComputedStyle(e).transform"
    open_outer = outer.evaluate(transform)
    assert inner.evaluate(transform) != open_outer
    fold.locator(".slack-vouch-links-more > summary").click()
    expect(fold.locator(".slack-vouch-links-more")).to_have_attribute("open", "")
    assert inner.evaluate(transform) == outer.evaluate(transform)
