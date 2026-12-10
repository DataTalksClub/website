"""Already-member reconciliation in Studio: preview, confirm, empty readback."""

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

from slack_access.models import Application, Membership, RosterMember, RosterSnapshot

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-reconciliation"
WORKSPACE = "TSYNTH01"


def _person(name, *, staff=False):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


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
            },
            {"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url},
        ]
    )


def _shot(page, name):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


def _pending_member(snapshot, name, index):
    user = _person(name)
    application = Application.objects.create(
        user=user, who="Synthetic", work="Synthetic", what="Synthetic"
    )
    slack_id = f"URECONPW{index:03d}"
    membership = Membership.objects.create(user=user, slack_user_id=slack_id)
    RosterMember.objects.create(
        workspace_id=WORKSPACE,
        slack_user_id=slack_id,
        membership=membership,
        slack_state="active",
        baseline_validated=True,
        baseline_snapshot=snapshot,
        last_snapshot=snapshot,
        state_source="roster",
        state_recorded_at=timezone.now(),
    )
    return application


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_staff_previews_confirms_and_reads_back_reconciliation(page, live_server, settings, width):
    settings.SLACK_WORKSPACE_ID = WORKSPACE
    snapshot = RosterSnapshot.objects.create(
        workspace_id=WORKSPACE, captured_at=timezone.now(), complete=True, is_baseline=True
    )
    applications = [_pending_member(snapshot, f"recon-pw-{width}-{n}", n) for n in range(3)]
    Application.objects.create(
        user=_person(f"recon-pw-none-{width}"), who="Synthetic", work="Synthetic", what="Synthetic"
    )
    staff = _person(f"recon-pw-staff-{width}", staff=True)
    staff.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="slack_access", codename="review_applications"
        )
    )
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, staff)

    page.goto(live_server.url + reverse("studio:slack-reconciliation"))
    expect(
        page.get_by_role("heading", name="Reconcile already-member Slack requests")
    ).to_be_visible()
    expect(page.get_by_text("3 pending requests would be reconciled.")).to_be_visible()
    expect(page.get_by_role("button", name="Mark as already members")).to_be_visible()
    _shot(page, f"{width}-preview")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    page.get_by_label("I confirm these requests are from existing Slack members.").check()
    page.get_by_role("button", name="Mark as already members").click()
    expect(page.get_by_role("status")).to_contain_text("Reconciled 3 requests")
    _shot(page, f"{width}-result")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert {Application.objects.get(pk=a.pk).state for a in applications} == {"joined"}

    page.goto(live_server.url + reverse("studio:slack-reconciliation"))
    expect(page.get_by_text("Nothing to reconcile.")).to_be_visible()
    _shot(page, f"{width}-empty")
