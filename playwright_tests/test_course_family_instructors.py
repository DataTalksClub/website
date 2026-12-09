"""A course family's instructors, drawn as an event page draws its speakers.

Owner feedback 2026-12-09: the Instructors chapter must be "the usual way we
include people to events", not a row of its own.  What only a browser can
answer: the events' people block (``public/_event_speaker.html`` in a
``.person-about-list``) renders with the profile's portrait, role, bio and own
links, an instructor without a profile keeps the initials fallback, and a
360px phone gets no horizontal scroll.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from courses.models import Course
from test_support.course_catalog import make_cohort

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/course-family-instructors")
# The reviewed people fixture's `synthetic-rich-profile` record.
PROFILE_NAME = "Synthetic Rich Profile"
PROFILE_BIO = "Synthetic rich profile biography text."


def _family_path() -> str:
    family = Course.objects.create(
        slug="instructors-zoomcamp",
        title="Instructors Zoomcamp",
        description="A free course.",
        instructors=[
            {"name": PROFILE_NAME, "url": "https://example.invalid/outside"},
            {"name": "Nadia Noprofile", "url": "https://example.invalid/nadia"},
        ],
    )
    start = timezone.localdate() + timedelta(days=40)
    make_cohort(family, start.year + 1, start_date=start)
    return f"/courses/{family.slug}"


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [
        ({"width": 1440, "height": 900}, "desktop"),
        ({"width": 360, "height": 800}, "phone"),
    ],
)
def test_instructors_use_the_event_speakers_people_block(
    page: Page,
    live_server,
    viewport: ViewportSize,
    suffix: str,
) -> None:
    page.set_viewport_size(viewport)
    response = page.goto(f"{live_server.url}{_family_path()}")
    assert response is not None and response.status == 200

    section = page.locator('section[aria-labelledby="instructors-heading"]')
    expect(section).to_be_visible()
    people = section.locator(".person-about-list > article.person-about")
    expect(people).to_have_count(2)

    profile = people.filter(has_text=PROFILE_NAME)
    expect(profile.get_by_role("link", name=PROFILE_NAME, exact=True)).to_have_attribute(
        "href", "/people/synthetic-rich-profile.html"
    )
    expect(profile.locator("img.person-chip-portrait")).to_have_count(1)
    expect(profile.locator(".person-about-bio")).to_have_text(PROFILE_BIO)
    expect(profile.locator(".person-about-links a").first).to_be_visible()

    bare = people.filter(has_text="Nadia Noprofile")
    expect(bare.locator(".person-chip-initials")).to_have_text("NN")
    expect(bare.get_by_role("link")).to_have_count(0)

    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    section.scroll_into_view_if_needed()
    section.screenshot(path=SCREENSHOTS / f"instructors-{suffix}.png")
