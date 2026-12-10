"""Browser walkthrough of the Studio automatic-livestream panel (synthetic data)."""

from __future__ import annotations

from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.studio_test_support import make_studio_user
from courses.models.learner_profile import ensure_learner_profile
from event_livestream.models import EventLivestream
from events.series_mail import _member_key
from events.tests.cohort_fixtures import make_event

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SHOTS = Path(".tmp/9571d53a/screenshots-r2")
WATCH = "https://www.youtube.com/watch?v=abcDeFG1234"
STATES = {
    "waiting": {"mode": "auto", "state": "waiting"},
    "failed": {
        "mode": "auto",
        "state": "failed",
        "last_error_code": "missing_scopes",
        "last_error_message": "The YouTube connection is missing the livestream scope.",
    },
    "sent": {
        "mode": "auto",
        "state": "sent",
        "broadcast_id": "abcDeFG1234",
        "watch_url": WATCH,
        "studio_url": "https://studio.youtube.com/video/abcDeFG1234/livestreaming",
    },
    "manual": {"mode": "manual", "state": "manual"},
    "live": {
        "mode": "auto",
        "state": "live",
        "broadcast_id": "abcDeFG1234",
        "watch_url": WATCH,
    },
    "prepared": {
        "mode": "auto",
        "state": "prepared",
        "broadcast_id": "abcDeFG1234",
        "watch_url": WATCH,
    },
    "emailed": {
        "mode": "auto",
        "state": "prepared",
        "broadcast_id": "abcDeFG1234",
        "watch_url": WATCH,
        "published_ref": _member_key(WATCH),
    },
    "livenoticed": {
        "mode": "auto",
        "state": "live",
        "broadcast_id": "abcDeFG1234",
        "watch_url": WATCH,
        "published_ref": _member_key(WATCH),
    },
    "failedlong": {
        "mode": "auto",
        "state": "failed",
        "last_error_code": "provider_error",
        "last_error_message": " ".join(["YouTube refused the broadcast update"] * 8)[:300],
    },
}


@pytest.mark.parametrize("width", (360, 1440, 1920))
@pytest.mark.parametrize("scheme", ("light", "dark"))
@pytest.mark.parametrize("state", tuple(STATES))
def test_studio_livestream_panel(page: Page, live_server, width, scheme, state) -> None:
    event = make_event("Synthetic livestream rehearsal: what does a data engineer do?", days=2)
    values = dict(STATES[state])
    if state == "sent":
        values["live_at"] = values["sent_at"] = timezone.now()
    EventLivestream.objects.create(event=event, zoom_meeting_id="81234567890", **values)
    operator = make_studio_user(username=f"ls-{state}-{width}-{scheme}", roles=("site_admin",))
    profile = ensure_learner_profile(operator)
    profile.dark_mode = scheme == "dark"
    profile.save(update_fields=["dark_mode"])
    client = Client()
    client.force_login(operator)
    page.context.add_cookies(
        [{"name": "sessionid", "value": client.cookies["sessionid"].value, "url": live_server.url}]
    )
    page.set_viewport_size({"width": width, "height": 850 if width < 600 else 1000})
    page.emulate_media(color_scheme=scheme)
    detail = reverse("studio:event-identity-detail", args=[event.content_id])
    page.goto(f"{live_server.url}{detail}")
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
    panel = page.locator("#event-livestream")
    expect(panel.get_by_role("heading", name="Automatic livestream")).to_be_visible()
    expect(page.get_by_role("button", name="Save and email attendees")).to_be_visible()
    if state in {"failed", "failedlong"}:
        expect(panel.get_by_role("button", name="Retry")).to_be_visible()
        expect(panel).not_to_contain_text("YouTube will be prepared at")
    if state == "manual":
        expect(panel.get_by_role("button", name="Resume automatic")).to_be_visible()
    if state == "sent":
        expect(panel.get_by_role("link", name=WATCH)).to_be_visible()
    if state == "waiting":
        # The prepare time is shown in the event's own zone, not UTC.
        expect(panel).to_contain_text(" CET and attendees get the link 10 minutes before")
    labels = {"waiting": "Scheduled", "prepared": "Prepared", "emailed": "Link emailed"}
    if state in labels:
        expect(panel.locator(".status-pill")).to_have_text(labels[state])
    if state == "emailed":
        expect(panel).to_contain_text("Attendees were emailed the stream link")
        expect(panel).to_contain_text("would email them again")
    if state == "livenoticed":
        expect(panel).to_contain_text("Attendees already have the link")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SHOTS / f"studio-livestream-{state}-{width}-{scheme}.png", full_page=True)
