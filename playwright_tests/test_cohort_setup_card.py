"""The cohort page's "Your first steps" card in a real browser (owner, 2026-12-09).

Synthetic data only: a cohort with a registration campaign, and a learner who is
enrolled, holds a confirmed registration (so the card carries the invite link)
and has one of the three steps done.  At desktop, tablet and 360px, light and
dark, the card keeps one row pattern -- the open rows' primary actions start on
one line, every row has the same block padding, the last row draws no rule --
and nothing scrolls sideways.  The open steps' drawn circle is itself the
"Mark done" control: a 44px button whose POST completes the step, while the
done row's check is not a control at all.  Screenshots go to
``.tmp/screenshots/cohort-setup`` for the design review.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page, ViewportSize, expect

from accounts.models import User
from courses.models import Cohort, CourseRegistration, Enrollment, RegistrationCampaign
from courses.services.invite_links import invite_code_for
from playwright_tests.accessibility_support import assert_accessible_page

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/cohort-setup")


def _cohort_page(*, dark: bool) -> tuple[str, User]:
    from courses.models.learner_profile import LearnerProfile

    cohort = Cohort.objects.create(slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp 2027")
    campaign = RegistrationCampaign.objects.create(
        slug="de-zoomcamp-2027", title="Data Engineering Zoomcamp", current_course=cohort
    )
    user = User.objects.create_user(
        username="learner", email="learner@example.com", password="x", first_name="Learner"
    )
    user.home_dismissals = {"getting_started_skip_slack": True}
    user.save(update_fields=["home_dismissals"])
    LearnerProfile.objects.update_or_create(user=user, defaults={"dark_mode": dark})
    CourseRegistration.objects.create(
        campaign=campaign,
        course=cohort,
        user=user,
        email=user.email,
        name="Synthetic learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        email_confirmed=True,
    )
    invite_code_for(user)
    Enrollment.objects.create(student=user, course=cohort)
    return reverse("cohort", args=[cohort.course.slug, cohort.identifier]), user


def _sign_in(page: Page, live_server, user: User) -> None:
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


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1280, "height": 900}, "desktop"),
        ({"width": 768, "height": 1024}, "tablet"),
        ({"width": 360, "height": 800}, "mobile"),
    ],
)
@pytest.mark.parametrize("dark", [False, True], ids=["light", "dark"])
def test_first_steps_card_keeps_one_row_pattern(
    page: Page, live_server, viewport: ViewportSize, suffix: str, dark: bool
) -> None:
    page.set_viewport_size(viewport)
    theme = "dark" if dark else "light"
    path, user = _cohort_page(dark=dark)
    _sign_in(page, live_server, user)
    page.goto(f"{live_server.url}{path}")

    if page.evaluate("document.body.classList.contains('dark-mode')") != dark:
        page.locator("#dark-mode-toggle").first.click()
    keep_off = page.get_by_role("button", name="Keep analytics off")
    if keep_off.count() and keep_off.first.is_visible():
        keep_off.first.click()
    page.evaluate("document.activeElement && document.activeElement.blur()")

    card = page.locator(".cohort-setup")
    card.scroll_into_view_if_needed()
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    card.screenshot(path=SCREENSHOTS / f"card-{suffix}-{theme}.png")

    expect(card.get_by_role("heading", name="Your first steps", level=2)).to_be_visible()
    expect(card.get_by_text("1 of 3 done")).to_be_visible()
    expect(card.locator("[data-setup-step]")).to_have_count(3)
    expect(card.locator("[data-setup-step] [data-invite-link]")).to_have_count(0)
    expect(card.get_by_role("textbox", name="Your invite link")).to_have_value(
        re.compile(r"\?ref=")
    )

    rows = card.locator("[data-setup-step]")
    paddings = rows.evaluate_all(
        "rows => rows.map(r => {"
        " const s = getComputedStyle(r); return s.paddingTop + ' ' + s.paddingBottom; })"
    )
    assert len(set(paddings)) == 1, f"rows pad unevenly: {paddings}"
    assert rows.last.evaluate("r => getComputedStyle(r).borderBottomStyle") == "none"

    # Every title, the invite block's too, is one size; open titles one weight.
    titles = card.locator(
        "[data-setup-step]:not(.is-done) .checklist-item-title, .invite-link-title"
    )
    styles = titles.evaluate_all(
        "els => els.map(e => getComputedStyle(e).fontSize + ' ' + getComputedStyle(e).fontWeight)"
    )
    assert len(set(styles)) == 1, f"row titles differ: {styles}"

    primaries = card.locator("[data-setup-step]:not(.is-done) .checklist-primary")
    lefts = primaries.evaluate_all(
        "els => els.map(e => Math.round(e.getBoundingClientRect().left))"
    )
    assert len(set(lefts)) == 1, f"primary actions do not line up: {lefts}"

    # The open circle is itself the "Mark done" POST control -- no separate
    # link, a full 44px target naming its step -- and the done check is the
    # plain span, not a control.
    marks = card.get_by_role("button", name=re.compile(r"^Mark done: "))
    expect(marks).to_have_count(2)
    expect(card.get_by_text("Mark done", exact=True)).to_have_count(0)
    expect(card.locator(".checklist-skip")).to_have_count(0)
    sizes = marks.evaluate_all(
        "els => els.map(b => { const r = b.getBoundingClientRect();"
        " return [Math.round(r.width), Math.round(r.height)]; })"
    )
    assert all(w >= 44 and h >= 44 for w, h in sizes), f"circle target under 44px: {sizes}"
    done_mark = card.locator("[data-setup-step].is-done .checklist-mark")
    expect(done_mark).to_have_count(1)
    assert done_mark.first.evaluate("el => el.closest('button') === null"), (
        "done check is a control"
    )

    # The circle control is reachable and ringed from the keyboard.
    card.locator(".checklist-dismiss").focus()
    page.keyboard.press("Tab")
    expect(marks.first).to_be_focused()
    ring = marks.first.evaluate(
        "el => { const s = getComputedStyle(el);"
        " return s.outlineStyle + ' ' + parseFloat(s.outlineWidth); }"
    )
    assert ring.startswith("solid") and float(ring.split()[1]) > 0, f"no focus ring: {ring}"

    # Clicking it completes the step the same POST the old link made.
    marks.first.click()
    page.wait_for_load_state("load")
    expect(card.get_by_text("2 of 3 done")).to_be_visible()
    expect(card.get_by_role("button", name=re.compile(r"^Mark done: "))).to_have_count(1)

    overflow = page.evaluate(
        "document.documentElement.scrollWidth - document.documentElement.clientWidth"
    )
    assert overflow <= 0, f"{suffix} scrolls sideways by {overflow}px"
    assert_accessible_page(page, f"cohort first steps {suffix} {theme}")
