"""The cohort "Invite friends" page in a real browser (intake 8c371ed0).

Synthetic data only: a DE-2027-shaped cohort whose reward set holds a
3-invite event reward (released, linked to a referral-gated workshop), a
10-invite download and a 10-invite event that are still being prepared.
Members at 3 and 10 verified invites plus a signed-out visitor.  Each state
has one primary action, passes the accessibility gate and does not scroll
sideways, in light and dark, at 360px and desktop widths.  Screenshots go to
``.tmp/screenshots/course-referrals`` for the design review.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from accounts.models import User
from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.models.referral_rewards import ReferralReward, ReferralRewardSet
from event_registrants.models import EventOperatorConfig, RegistrationRule
from events.identity import create_event_identity
from playwright_tests.accessibility_support import assert_accessible_page
from test_support.event_pictures import TEST_EVENT_PICTURE

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/course-referrals")


def _registration(campaign, email, *, user=None, referred_by=None) -> CourseRegistration:
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=campaign.current_course,
        user=user,
        email=email,
        name="Synthetic learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        email_confirmed=True,
        referred_by=referred_by,
    )


def _program() -> str:
    cohort = Cohort.objects.create(slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp 2027")
    campaign = RegistrationCampaign.objects.create(
        slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp", current_course=cohort
    )
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description="Synthetic CDC workshop.",
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title="Synthetic CDC workshop",
        starts_at=timezone.now() + timedelta(days=30),
        source_repository="synthetic/course-referrals",
        source_revision="r1",
        source_key="cdc-workshop",
        event_type="workshop",
        status="upcoming",
        fields={"description_html": "<p>Synthetic CDC workshop.</p>"},
    )
    EventOperatorConfig.objects.filter(event=event).update(
        registration_rule=RegistrationRule.COURSE_REFERRALS,
        referral_campaign=campaign,
        referral_cohort=cohort,
        referral_threshold=3,
    )
    reward_set = ReferralRewardSet.objects.create(cohort=cohort, campaign=campaign, published=True)
    ReferralReward.objects.create(
        reward_set=reward_set,
        threshold=3,
        kind=ReferralReward.Kind.EVENT,
        title="Build a Live Analytics Pipeline from Postgres (CDC with Debezium)",
        description="A live hands-on workshop.",
        event=event,
        released=True,
    )
    ReferralReward.objects.create(
        reward_set=reward_set,
        threshold=10,
        kind=ReferralReward.Kind.DOWNLOAD,
        title="The Data Engineering Interview Workbook",
        description="A digital workbook to prepare for data engineering interviews.",
    )
    ReferralReward.objects.create(
        reward_set=reward_set,
        threshold=10,
        position=1,
        kind=ReferralReward.Kind.EVENT,
        title="Live mock interview",
        description="Watch a data engineering interview, live.",
    )
    for name, invites in (("three", 3), ("ten", 10), ("five", 5), ("one", 1)):
        user = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="x", first_name=name.title()
        )
        own = _registration(campaign, user.email, user=user)
        for index in range(invites):
            _registration(campaign, f"{name}-friend{index}@example.com", referred_by=own)
        if name == "five":
            Enrollment.objects.create(student=user, course=cohort, display_name="Curious Hopper")
    return reverse("cohort_referrals", args=[cohort.course.slug, cohort.identifier])


def _sign_in(page: Page, live_server, username: str, *, dark: bool) -> None:
    from courses.models.learner_profile import LearnerProfile

    user = User.objects.get(username=username)
    LearnerProfile.objects.update_or_create(user=user, defaults={"dark_mode": dark})
    client = Client()
    client.force_login(user)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )


def _settle(page: Page, dark: bool, name: str) -> None:
    if page.evaluate("document.body.classList.contains('dark')") != dark:
        page.locator("#dark-mode-toggle").first.click()
    keep_off = page.get_by_role("button", name="Keep analytics off")
    if keep_off.count() and keep_off.first.is_visible():
        keep_off.first.click()
    page.evaluate("document.activeElement && document.activeElement.blur()")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"{name}-full.png", full_page=True)


def _no_sideways_scroll(page: Page, label: str) -> None:
    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0, f"{label} scrolls sideways by {overflow}px"


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1280, "height": 900}, "desktop"),
        ({"width": 360, "height": 800}, "mobile"),
    ],
)
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_invite_page_states(
    page: Page, live_server, viewport: ViewportSize, suffix: str, dark: bool
) -> None:
    page.set_viewport_size(viewport)
    theme = "dark" if dark else "light"
    path = _program()
    board = f"{path}/leaderboard"

    page.goto(f"{live_server.url}{path}")
    expect(page.get_by_role("heading", name="Invite friends", level=1)).to_be_visible()
    expect(page.locator(".cta-primary")).to_have_count(1)
    expect(page.locator(".cta-primary")).to_have_text("Sign in")
    expect(page.locator("[data-referral-row]")).to_have_count(0)
    expect(page.locator("[data-referral-track]")).to_have_count(0)
    expect(page.get_by_text("Staff:")).to_have_count(0)
    expect(page.get_by_role("link", name="View invite leaderboard →")).to_be_visible()
    _settle(page, dark, f"signed-out-{suffix}-{theme}")
    assert_accessible_page(page, f"invite page signed out {suffix} {theme}")
    _no_sideways_scroll(page, f"signed out {suffix}")

    page.goto(f"{live_server.url}{board}")
    expect(page.get_by_role("heading", name="Invite leaderboard", level=1)).to_be_visible()
    expect(page.locator("[data-referral-row]")).to_have_count(4)
    expect(page.get_by_text("Curious Hopper")).to_be_visible()
    _settle(page, dark, f"board-signed-out-{suffix}-{theme}")
    assert_accessible_page(page, f"invite leaderboard {suffix} {theme}")
    _no_sideways_scroll(page, f"leaderboard {suffix}")

    for username, verified in (("three", "3"), ("ten", "10")):
        page.context.clear_cookies()
        _sign_in(page, live_server, username, dark=dark)
        page.goto(f"{live_server.url}{path}")
        expect(page.locator(".cta-primary")).to_have_count(1)
        expect(page.locator(".cta-primary")).to_have_text("Copy link")
        expect(page.locator(f'[data-referral-verified="{verified}"]')).to_be_visible()
        expect(page.locator("[data-referral-track]")).to_be_visible()
        expect(page.locator("[data-milestone]")).to_have_count(2)
        expect(page.get_by_role("link", name="Register for the workshop")).to_be_visible()
        expect(page.get_by_text("You are #")).to_be_visible()
        _settle(page, dark, f"{username}-{suffix}-{theme}")
        assert_accessible_page(page, f"invite page {username} {suffix} {theme}")
        _no_sideways_scroll(page, f"{username} {suffix}")

        page.goto(f"{live_server.url}{board}")
        expect(page.locator("[data-referral-you]")).to_have_count(1)
        _settle(page, dark, f"board-{username}-{suffix}-{theme}")
        _no_sideways_scroll(page, f"board {username} {suffix}")


def test_copy_link_copies_and_says_copied(page: Page, live_server, context) -> None:
    path = _program()
    context.grant_permissions(["clipboard-read", "clipboard-write"], origin=live_server.url)
    _sign_in(page, live_server, "three", dark=False)
    page.set_viewport_size({"width": 360, "height": 800})
    page.goto(f"{live_server.url}{path}")
    field = page.locator("[data-invite-url]")
    url = field.input_value()
    assert "?ref=" in url
    button = page.get_by_role("button", name="Copy link")
    button.click()
    expect(page.locator("[data-invite-copy]")).to_have_text("Copied")
    assert page.evaluate("navigator.clipboard.readText()") == url
    expect(page.locator("[data-invite-copy]")).to_have_text("Copy link", timeout=4000)
