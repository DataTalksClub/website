"""Studio branch preview, confirmed website suspension and Slack outcome recording."""

from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from slack_access.models import InvitationEdge, Membership, RosterMember

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "w5-slack-branch"


def _person(name, *, staff=False, first_name=""):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff, first_name=first_name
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
            # "Keep analytics off", so the consent banner never covers a screenshot.
            {"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url},
        ]
    )


def _shot(page, name):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [1440, 390])
def test_branch_preview_suspend_and_record_slack_outcome(page, live_server, settings, width):
    settings.SLACK_WORKSPACE_ID = "TSYNTH01"
    staff = _person(f"slack-branch-moderator-{width}", staff=True)
    staff.user_permissions.add(
        Permission.objects.get(content_type__app_label="slack_access", codename="ban_members")
    )
    upstream = Membership.objects.create(slack_user_id=f"UUPSTRM{width}")
    voucher = Membership.objects.create(
        slack_user_id=f"UVOUCHR{width}",
        user=_person(f"slack-branch-voucher-{width}", first_name="Synthetic Voucher"),
    )
    incident = Membership.objects.create(slack_user_id=f"USPAMMR{width}")
    child = Membership.objects.create(slack_user_id=f"UCHILDR{width}")
    unrelated = Membership.objects.create(slack_user_id=f"UUNRELT{width}")
    InvitationEdge.objects.create(voucher=upstream, invitee=voucher, source="vouch")
    InvitationEdge.objects.create(voucher=upstream, invitee=unrelated, source="vouch")
    InvitationEdge.objects.create(voucher=voucher, invitee=incident, source="vouch")
    InvitationEdge.objects.create(voucher=incident, invitee=child, source="historical_evidence")

    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-moderation"))
    _shot(page, f"{width}-lookup")
    page.get_by_label("Incident Slack member ID").fill(incident.slack_user_id)
    page.get_by_role("button", name="Preview branch", exact=True).click()
    table = page.get_by_role("region", name="Branch members")
    expect(table).to_be_visible()
    for member in (voucher, incident, child):
        expect(table.get_by_role("cell", name=member.slack_user_id).first).to_be_visible()
    expect(table).not_to_contain_text(upstream.slack_user_id)
    expect(table).not_to_contain_text(unrelated.slack_user_id)
    expect(table).to_contain_text("Synthetic Voucher")
    expect(page.get_by_text("3 members are in scope", exact=False)).to_be_visible()
    # #670 copy: the incident and its direct voucher (the root) are labelled, and
    # the Slack-outcome form waits for the website suspension.
    expect(table.get_by_role("row", name="Incident")).to_contain_text(incident.slack_user_id)
    expect(table.get_by_role("row", name="Direct voucher")).to_contain_text(voucher.slack_user_id)
    expect(table).to_contain_text("Root (not walked up)")
    expect(page.get_by_role("button", name="Record Slack outcome")).to_have_count(0)
    _shot(page, f"{width}-preview")

    page.get_by_label("I confirm the incident and the suspension of this branch.").check()
    page.get_by_role("button", name="Suspend website access", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("Website access suspended for 3 members")
    expect(
        page.get_by_text(
            "Deactivate the Slack accounts in Moderator, then record each outcome here."
        )
    ).to_be_visible()
    _shot(page, f"{width}-suspended")
    assert set(
        Membership.objects.exclude(banned_at=None).values_list("slack_user_id", flat=True)
    ) == {voucher.slack_user_id, incident.slack_user_id, child.slack_user_id}

    page.goto(
        live_server.url
        + reverse("studio:slack-moderation")
        + f"?slack_user_id={incident.slack_user_id}"
    )
    page.get_by_label("Slack member ID", exact=False).last.select_option(incident.slack_user_id)
    page.get_by_label("Slack account state").select_option("deactivated")
    page.get_by_role("button", name="Record Slack outcome", exact=True).click()
    expect(page.get_by_role("status").first).to_contain_text("Recorded Slack state deactivated")
    _shot(page, f"{width}-status")
    assert RosterMember.objects.get(membership=incident).slack_state == "deactivated"
