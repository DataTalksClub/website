"""An event of a course cohort: the cohort chip, and its Q&A link into the shared room.

The journey a learner takes from a cohort event's page: the chip under the
title names the cohort and links its page; "Course Q&A -> Ask a question"
opens the cohort's one shared room (hosted by another event of the cohort),
where the question lands.  Registration stays the page's primary action.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Browser, ViewportSize, expect

from events.cohorts import set_event_cohort
from events.tests.cohort_fixtures import make_event
from test_support.course_catalog import make_cohort, make_family

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

EVIDENCE = Path(".tmp/event-cohort-qna")
VIEWPORTS: tuple[tuple[ViewportSize, str], ...] = (
    ({"width": 1440, "height": 900}, "desktop"),
    ({"width": 390, "height": 844}, "mobile"),
)


@pytest.mark.parametrize(("viewport", "label"), VIEWPORTS)
def test_cohort_event_links_the_cohort_and_its_shared_room(
    browser: Browser, live_server, viewport: ViewportSize, label: str
) -> None:
    make_cohort(make_family("de-zoomcamp", "Data Engineering Zoomcamp"), 2027)
    host = make_event("DE Zoomcamp 2027 Pre-Course Q&A")
    second = make_event("DE Zoomcamp 2027 Launch Stream", days=10)
    set_event_cohort(host, "de-zoomcamp/2027", hosts_qna=True)
    set_event_cohort(second, "de-zoomcamp/2027")
    room = f"/events/{host.public_id}/{host.slug}/qna/"

    context = browser.new_context(viewport=viewport)
    page = context.new_page()
    try:
        page.goto(f"{live_server.url}/events/{second.public_id}/{second.slug}")
        chip = page.get_by_test_id("event-cohort-chip")
        expect(chip).to_have_attribute("href", "/courses/de-zoomcamp/2027")
        expect(chip).to_contain_text("Data Engineering Zoomcamp 2027")
        # Registration keeps the one primary button; Q&A stays gated until registered.
        expect(page.locator(".event-register .cta-primary").first).to_be_visible()
        expect(page.get_by_test_id("event-qna-link")).to_have_count(0)

        from community_base.events.models import EventRegistration
        from django.contrib.auth import get_user_model
        from django.test import Client

        member = get_user_model().objects.create_user(
            username=f"cohort-qna-{label}",
            email=f"cohort-qna-{label}@example.invalid",
            password="pw",
        )
        EventRegistration.objects.create(
            event=second,
            user=member,
            original_email=member.email,
            normalized_email=member.email,
            status=EventRegistration.Status.CONFIRMED,
        )
        client = Client()
        client.force_login(member)
        context.add_cookies(
            [
                {
                    "name": "sessionid",
                    "value": client.cookies["sessionid"].value,
                    "url": live_server.url,
                }
            ]
        )
        page.goto(f"{live_server.url}/events/{second.public_id}/{second.slug}")
        link = page.get_by_test_id("event-qna-link")
        expect(link).to_have_attribute("href", room)
        expect(page.locator(".event-qna strong")).to_have_text("Course Q&A")
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(EVIDENCE / f"event-page-{label}.png"), full_page=True)

        link.click()
        expect(page).to_have_url(f"{live_server.url}{room}")
        # The shared room's heading is the cohort's own title — the meaningful
        # series heading, never a generic "Course Q&A" label (owner, 2026-12-16).
        expect(page.locator("h1")).to_have_text("Data Engineering Zoomcamp 2027")
        page.locator("#qna-text").fill("Will the 2027 cohort use the same project rules?")
        page.locator("#qna-question-form button[type=submit]").click()
        expect(page.locator(".qna-item")).to_have_count(1, timeout=10_000)
        # The optimistic row settles once the server has stored the question.
        expect(page.locator(".qna-item")).not_to_contain_text("Submitting", timeout=10_000)
        page.screenshot(path=str(EVIDENCE / f"shared-room-{label}.png"), full_page=True)

        # The second event's own room page sends a printed link or QR there too.
        page.goto(f"{live_server.url}/events/{second.public_id}/{second.slug}/qna/")
        expect(page).to_have_url(f"{live_server.url}{room}")
    finally:
        page.evaluate(
            "() => { const top = window.setTimeout(function () {}, 0);"
            " for (let i = 0; i <= top; i++) window.clearTimeout(i); }"
        )
        page.wait_for_timeout(150)
        context.close()
