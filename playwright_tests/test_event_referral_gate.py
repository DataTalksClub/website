"""A referral-gated event's Registration card in a real browser (intake 2c314a28).

Synthetic data only: a Data Engineering Zoomcamp 2027 campaign, a gated
workshop with threshold 3, and members at 0 (no course registration), 2 and 3
confirmed invites.  Each state has one primary action and passes the
accessibility gate, light and dark, at 360px and desktop widths; screenshots go
to ``.tmp/screenshots/event-referral-gate`` for the design review.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from accounts.models import User
from courses.models import Cohort, CourseRegistration, RegistrationCampaign
from courses.services.invite_links import invite_code_for
from event_registrants.models import EventOperatorConfig, RegistrationRule
from events.identity import canonical_detail_path, create_event_identity
from playwright_tests.accessibility_support import assert_accessible_page
from test_support.event_pictures import TEST_EVENT_PICTURE

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/event-referral-gate")
DESCRIPTION = (
    "Capture every change in a Postgres database and stream it with Debezium. "
    "A hands-on workshop for Data Engineering Zoomcamp learners."
)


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


def _gated_event() -> str:
    cohort = Cohort.objects.create(slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp 2027")
    campaign = RegistrationCampaign.objects.create(
        slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp", current_course=cohort
    )
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=DESCRIPTION,
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title="CDC with Postgres and Debezium",
        starts_at=timezone.now() + timedelta(days=30),
        source_repository="synthetic/event-referral-gate",
        source_revision="r1",
        source_key="cdc-workshop",
        event_type="workshop",
        status="upcoming",
        fields={"description_html": f"<p>{DESCRIPTION}</p>"},
    )
    EventOperatorConfig.objects.filter(event=event).update(
        registration_rule=RegistrationRule.COURSE_REFERRALS,
        referral_campaign=campaign,
        referral_cohort=cohort,
        referral_threshold=3,
    )
    for name, invites in (("two", 2), ("three", 3)):
        user = User.objects.create_user(
            username=name, email=f"{name}@example.com", password="x", first_name=name.title()
        )
        own = _registration(campaign, user.email, user=user)
        invite_code_for(user)
        for index in range(invites):
            _registration(campaign, f"{name}-friend{index}@example.com", referred_by=own)
    User.objects.create_user(username="zero", email="zero@example.com", password="x")
    return canonical_detail_path(event.content_id)


def _sign_in(page: Page, live_server, username: str, *, dark: bool) -> None:
    from courses.models.learner_profile import LearnerProfile

    user = User.objects.get(username=username)
    # A member's theme is their account setting, rendered server-side.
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
    page.locator("#event-register-heading").scroll_into_view_if_needed()
    page.screenshot(path=SCREENSHOTS / f"{name}.png")
    page.screenshot(path=SCREENSHOTS / f"{name}-full.png", full_page=True)


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1280, "height": 900}, "desktop"),
        ({"width": 360, "height": 800}, "mobile"),
    ],
)
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_gated_event_states_have_one_primary_action(
    page: Page, live_server, viewport: ViewportSize, suffix: str, dark: bool
) -> None:
    page.set_viewport_size(viewport)
    theme = "dark" if dark else "light"
    path = _gated_event()
    card = page.locator(".event-register")

    page.goto(f"{live_server.url}{path}")
    # The title and description stay public.
    expect(page.get_by_role("heading", name="CDC with Postgres and Debezium")).to_be_visible()
    expect(page.get_by_text("Capture every change in a Postgres database")).to_be_visible()
    expect(card.get_by_test_id("event-registration-rule")).to_contain_text("3 friends")
    expect(card.locator(".cta-primary")).to_have_count(1)
    expect(card.get_by_role("link", name="Log in to register")).to_be_visible()
    expect(card.get_by_role("button", name="Register with email")).to_have_count(0)
    _settle(page, dark, f"signed-out-{suffix}-{theme}")
    assert_accessible_page(page, f"referral gate signed out {suffix} {theme}")

    for username, primary, state in (
        ("zero", "Register for the course", "no-link"),
        ("two", "Copy link", "two-of-three"),
        ("three", "Register", "eligible"),
    ):
        page.context.clear_cookies()
        _sign_in(page, live_server, username, dark=dark)
        page.goto(f"{live_server.url}{path}")
        # One visible primary action per state; the registration modal's own
        # submit stays hidden in its closed dialog.
        expect(card.locator(".cta-primary:visible")).to_have_count(1)
        expect(card.locator(".cta-primary:visible")).to_have_text(primary)
        _settle(page, dark, f"{state}-{suffix}-{theme}")
        assert_accessible_page(page, f"referral gate {state} {suffix} {theme}")
    # No card wider than the phone: nothing scrolls sideways.
    assert page.evaluate("document.documentElement.scrollWidth") <= viewport["width"]
