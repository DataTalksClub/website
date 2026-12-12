"""The "How the course works" cards: two boxes in a row, one height.

Owner feedback 2026-12-11 ("please make the boxes unified", with a
screenshot of the Self-paced card ending a line above the Live cohort card).
The two ways to take a course (``courses/_family_join_cards.html``) are
equal-height cards, each with its action at the card foot.  Only a browser
can answer that: a card is its content height unless the row stretches it,
whatever a comment says.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from courses.models import Course, RegistrationCampaign
from test_support.course_catalog import make_cohort

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/course-family-join-cards")

#: 18 Jan to 12 Apr, the span of DE Zoomcamp 2027, and its registrations on
#: 2026-12-11: the live-cohort card's fact line as the screenshot has it.
SPAN_DAYS = 84
REGISTERED = 20_213

#: Each card's place in the row, in lines of its fact text and in room under
#: its action row (the card's own padding when the action sits at the foot).
GEOMETRY = """
(cards) => cards.map((card) => {
  const fact = card.querySelector(".family-way-facts");
  const factLines = fact.getBoundingClientRect().height
    / parseFloat(getComputedStyle(fact).lineHeight);
  return {
    top: card.getBoundingClientRect().top,
    bottom: card.getBoundingClientRect().bottom,
    height: card.getBoundingClientRect().height,
    factLines,
    underAction: card.getBoundingClientRect().bottom
      - card.querySelector(".family-card-actions").getBoundingClientRect().bottom,
  };
})
"""


@pytest.fixture
def family_path() -> str:
    """A family like DE Zoomcamp on the day of the owner's screenshot: an
    announced 12-week cohort that starts in six weeks, 20,213 registered.

    A fixture, not a helper called from the test body: the ``page`` fixture
    runs the test in an async context where the ORM refuses to run, so the
    rows must exist before the browser navigates.
    """
    family = Course.objects.create(
        slug="join-cards-zoomcamp",
        title="Join Cards Zoomcamp",
        description="A free course.",
        github_repo_url="https://github.com/example/join-cards-zoomcamp",
        catalog_duration_from_cohort_dates=True,
    )
    start = timezone.localdate() + timedelta(days=40)
    cohort = make_cohort(family, start.year + 1, start_date=start)
    cohort.end_date = start + timedelta(days=SPAN_DAYS)
    cohort.save(update_fields=["end_date"])
    RegistrationCampaign.objects.create(
        slug=family.slug,
        title=family.title,
        current_course=cohort,
        registration_baseline_cohort=cohort,
        registration_baseline_count=REGISTERED,
    )
    return f"/courses/{family.slug}"


@pytest.mark.parametrize(
    ("viewport", "suffix", "side_by_side"),
    [
        ({"width": 1920, "height": 1080}, "wide", True),
        ({"width": 1440, "height": 900}, "desktop", True),
        ({"width": 390, "height": 844}, "phone", False),
        ({"width": 360, "height": 800}, "phone-360", False),
    ],
)
def test_the_two_ways_to_take_it_are_boxes_of_one_height(
    page: Page,
    live_server,
    family_path: str,
    viewport: ViewportSize,
    suffix: str,
    side_by_side: bool,
) -> None:
    page.set_viewport_size(viewport)
    # The consent banner would cover the foot of the phone capture.
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    )
    response = page.goto(f"{live_server.url}{family_path}")
    assert response is not None and response.status == 200
    page.evaluate("document.fonts.ready")

    section = page.locator('section[aria-labelledby="register-heading"]')
    section.scroll_into_view_if_needed()
    cards = section.locator(".family-way-card")
    expect(cards).to_have_count(2)
    expect(cards.first).not_to_contain_text("registered")
    expect(cards.first).not_to_contain_text(" – ")
    expect(page.locator("body")).not_to_contain_text("registered · Free")
    live, own = cards.evaluate_all(GEOMETRY)

    if side_by_side:
        # Owner 2026-12-11: the live cohort card says neither its dates nor how
        # many registered; its fact line is the length alone.
        assert live["factLines"] < 1.5 and own["factLines"] < 1.5, (live, own)
        assert abs(live["top"] - own["top"]) < 1
        assert abs(live["height"] - own["height"]) < 1
        # Each action sits at its card's foot.
        assert abs(live["underAction"] - own["underAction"]) < 1
    else:
        # A phone stacks the two cards, each at its own height.
        assert live["bottom"] <= own["top"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    section.screenshot(path=SCREENSHOTS / f"join-cards-{suffix}.png")
