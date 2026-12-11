"""A signed-in member with an unconfirmed address, in a real browser (intake 223bd9d8).

One click on Register holds a pending seat and shows the "we sent you an
email" callout -- not "You're registered" -- with Resend, and without the
create-an-account offer meant for guests.  Following the emailed link then
confirms the seat.  Every address is ``example.invalid``; nothing leaves the
test outbox.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest
from community_base.events.models import EventRegistration
from community_base.mail.models import EmailDelivery
from django.contrib.auth import get_user_model
from django.test import Client
from django.utils import timezone
from playwright.sync_api import Page, expect

from events.identity import canonical_detail_path, create_event_identity
from onboarding.tests.helpers import answered_member
from playwright_tests.accessibility_support import assert_accessible_page
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/event-first-touch")


@pytest.mark.parametrize(
    ("width", "height", "suffix"), [(1440, 900, "desktop"), (360, 800, "mobile")]
)
def test_unconfirmed_member_waits_on_the_email_link(
    page: Page, live_server, width: int, height: int, suffix: str
) -> None:
    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title="First touch check",
        starts_at=timezone.now() + timedelta(days=4),
        source_repository="synthetic/event-first-touch",
        source_revision="r1",
        source_key=f"first-touch-{suffix}",
        event_type="webinar",
        status="upcoming",
    )
    path = canonical_detail_path(event.content_id)
    email = f"member-{suffix}@example.invalid"
    user = get_user_model().objects.create_user(username=email, email=email, password="pw")
    client = Client()
    client.force_login(answered_member(user))
    page.context.add_cookies(
        [{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}]
    )
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"{live_server.url}{path}")
    # A signed-in member registers in one click, inside the registration modal.
    page.get_by_test_id("event-register-open").click()
    dialog = page.locator("dialog#event-register-dialog")
    expect(dialog).to_be_visible()
    one_click = dialog.locator("form.event-register-one-click")
    consent = one_click.locator('input[name="newsletter_consent"]')
    if consent.count():
        consent.first.check()
    one_click.locator('button[type=submit]').click()
    page.wait_for_load_state()

    pending = page.locator(".event-register-pending")
    expect(pending).to_be_visible()
    expect(pending).to_contain_text("One last step")
    expect(pending).to_contain_text(email)
    expect(page.locator(".event-register-offer")).to_have_count(0)
    expect(page.get_by_text("You're registered for this event.")).to_have_count(0)
    seat = EventRegistration.objects.get(normalized_email=email)
    assert seat.status == EventRegistration.Status.PENDING_VERIFICATION
    sent = set(
        EmailDelivery.objects.filter(recipient_email=email).values_list("purpose", flat=True)
    )
    assert sent == {"event-registration-verify"}

    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    close = page.get_by_role("button", name="Close without changing")
    if close.count() and close.first.is_visible():
        close.first.click()
    pending.scroll_into_view_if_needed()
    page.screenshot(path=SCREENSHOTS / f"pending-{suffix}.png")
    assert_accessible_page(page, f"event first touch pending {suffix}")

    verify_url = EmailDelivery.objects.get(
        recipient_email=email, purpose="event-registration-verify"
    ).context_data["verify_url"]
    page.goto(f"{live_server.url}{verify_url[verify_url.index('/events/') :]}")
    expect(page.get_by_text("You're registered for this event.")).to_be_visible()
    seat.refresh_from_db()
    assert seat.status == EventRegistration.Status.CONFIRMED
    page.get_by_text("You're registered for this event.").scroll_into_view_if_needed()
    page.screenshot(path=SCREENSHOTS / f"confirmed-{suffix}.png")
