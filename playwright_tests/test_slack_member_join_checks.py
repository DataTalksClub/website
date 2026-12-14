"""Studio Slack join checks, ban timing and outcome recording."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from slack_access.models import MemberJoinEvent

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "w4a-slack-join-checks"


def _sign_in(page, live_server, user):
    page.context.clear_cookies()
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


def _dismiss_consent(page):
    button = page.get_by_role("button", name="Keep analytics off")
    if button.count():
        button.first.click()


def _shot(page, name):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


def _join(slack_user_id, classification, reason, action):
    return MemberJoinEvent.objects.create(
        event_id=f"Ev{slack_user_id}",
        workspace_id="TSYNTH01",
        slack_user_id=slack_user_id,
        event_time=datetime(2026, 12, 9, 12, 0, tzinfo=UTC),
        classification=classification,
        reason=reason,
        intended_action=action,
        enforcement="not_requested",
    )


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_operator_records_join_outcomes(page, live_server, width):
    staff = get_user_model().objects.create_user(
        username=f"slack-join-operator-{width}",
        email=f"dev+slack-join-operator-{width}@dtcdev.click",
        is_staff=True,
    )
    EmailAddress.objects.create(user=staff, email=staff.email, verified=True, primary=True)
    staff.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="slack_access",
            codename__in=["review_applications"],
        )
    )
    bypass = _join(f"UOUTSD{width}", "outside_flow", "no_dtc_identity", "moderator_ban")
    pending = _join(f"UPENDG{width}", "outside_flow", "no_dtc_identity", "moderator_ban")
    queued_at = timezone.now() - timedelta(minutes=21)
    MemberJoinEvent.objects.filter(pk=pending.pk).update(
        enforcement=MemberJoinEvent.Enforcement.ENQUEUED, enforcement_requested_at=queued_at
    )
    MemberJoinEvent.objects.filter(pk=bypass.pk).update(
        enforcement=MemberJoinEvent.Enforcement.ENQUEUED,
        enforcement_requested_at=queued_at,
        deactivation_confirmed_at=queued_at + timedelta(minutes=12),
        suspension=MemberJoinEvent.Suspension.SUSPENDED,
    )
    _join(f"UAPPRV{width}", "website_approved", "approved_before_join", "none")
    _join(f"UREVIW{width}", "review", "missing_email", "review")

    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-member-joins"))
    _dismiss_consent(page)
    expect(page.get_by_role("heading", name="Slack join checks")).to_be_visible()
    expect(page.get_by_text("Unavailable. Ban requests are saved and retried.")).to_be_visible()
    joins = page.get_by_role("region", name="Recent joins")
    totals = page.get_by_role("region", name="Joins by check result")
    join_bounds, total_bounds = joins.bounding_box(), totals.bounding_box()
    assert join_bounds and total_bounds
    assert join_bounds["x"] == pytest.approx(total_bounds["x"], abs=1)
    assert join_bounds["width"] == pytest.approx(total_bounds["width"], abs=1)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(joins).to_contain_text(bypass.slack_user_id)
    expect(joins).to_contain_text("Outside the approval flow")
    expect(joins).to_contain_text("Pending for")
    expect(joins).to_contain_text("720 s after queueing")
    _shot(page, f"{width}-queue-unavailable")

    page.get_by_label(f"Actual outcome for {bypass.slack_user_id}").select_option(
        "confirmed_bypass"
    )
    page.get_by_role("button", name=f"Save outcome for {bypass.slack_user_id}").click()
    expect(page.get_by_role("status")).to_contain_text("The outcome was recorded")
    expect(page.get_by_label(f"Actual outcome for {bypass.slack_user_id}")).to_have_value(
        "confirmed_bypass"
    )
    bypass.refresh_from_db()
    assert bypass.outcome == "confirmed_bypass"
    agreement = page.locator("dl").nth(1)
    expect(agreement).to_contain_text("Compared joins")
    _shot(page, f"{width}-outcome")
