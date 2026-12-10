"""#670 W4b: a join-flow suspension, its appeal, Studio review, and the enforce state.

A fake Moderator replaces the network (the real client, jobs and read-back run),
so the suspension email is recorded only after the confirmed deactivation, and
approval asks Moderator to reinstate the same Slack account exactly once.
"""

import re
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.backends.ses_local import render_delivery
from community_base.mail.models import EmailDelivery
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from core import mail_templates
from core.audit import AuditWriteContext
from slack_access import enforcement, join_settings, joins, services
from slack_access.models import JoinFlowAppeal, LinkedInEvidence, MemberJoinEvent
from slack_access.tests.test_join_enforcement import MOD_TOKEN, MOD_URL, FakeModerator

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "w4b-slack-join-appeal"
WORKSPACE = "TSYNTH01"
POST = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"


@pytest.fixture
def fake(settings, monkeypatch):
    settings.MOD_API_URL = MOD_URL
    settings.MOD_API_TOKEN = MOD_TOKEN
    settings.SLACK_WORKSPACE_ID = WORKSPACE
    moderator = FakeModerator()
    monkeypatch.setattr("slack_access.moderator.requests.request", moderator)
    monkeypatch.setattr("slack_access.moderator.time.sleep", lambda seconds: None)
    return moderator


def _person(name, *, staff=False, permissions=()):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    if permissions:
        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="slack_access", codename__in=permissions
            )
        )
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
            # Keep analytics off up front so the consent banner never covers a page.
            {"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url},
        ]
    )


def _shot(page, name):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


def _suspend(fake, user, slack_user_id):
    """Enforce, ingest an outside-flow join, confirm deactivation, run the read-back."""

    join_settings.set_mode(
        "enforce",
        expected_revision=join_settings.current_mode().revision,
        source="test",
        context=AuditWriteContext(),
    )
    result = joins.ingest(
        joins.JoinReport(
            workspace_id=WORKSPACE,
            slack_user_id=slack_user_id,
            event_id=f"Ev{slack_user_id}",
            event_time=timezone.now(),
            email=user.email,
        )
    )
    join = MemberJoinEvent.objects.get(pk=result.join.pk)
    assert join.moderator_id  # The durable job ran after the ingest commit.
    assert not EmailDelivery.objects.filter(template_key="slack-join-suspended").exists()
    fake.deactivate(join.moderator_id)
    enforcement.sync()
    join.refresh_from_db()
    assert join.suspension == "suspended"
    assert EmailDelivery.objects.filter(template_key="slack-join-suspended").count() == 1
    return join


@pytest.mark.parametrize("width", [1440, 390])
def test_suspended_member_appeals_with_linkedin_and_staff_reinstate(page, live_server, fake, width):
    applicant = _person(f"w4b-appellant-{width}")
    services.apply(applicant, who="Synthetic who", work="Synthetic work", what="Data")
    join = _suspend(fake, applicant, f"UAPPEAL{width:05d}")
    page.set_viewport_size({"width": width, "height": 900})

    _sign_in(page, live_server, applicant)
    # The request page while suspended: the appeal link, and no member-invite link.
    page.goto(live_server.url + "/community/slack/")
    expect(page.get_by_role("link", name="Appeal the suspension")).to_be_visible()
    expect(page.get_by_text("Invite someone you know")).to_have_count(0)
    _shot(page, f"{width}-request-page-suspended")
    page.goto(live_server.url + reverse("slack-access:appeal"))
    expect(page.get_by_role("heading", name="Appeal your Slack suspension")).to_be_visible()
    expect(page.get_by_text("before your request was approved")).to_be_visible()
    expect(page.get_by_text("every appeal needs one of these")).to_be_visible()
    _shot(page, f"{width}-appeal-routes")
    evidence = LinkedInEvidence.objects.get(application__user=applicant)
    expect(page.locator("[data-linkedin-post]")).to_contain_text(
        f"Verification code {evidence.code}"
    )
    page.get_by_label("Published post URL").fill(POST)
    page.get_by_role("button", name="Submit for review").click()
    expect(page.get_by_text("Your LinkedIn post is awaiting review")).to_be_visible()
    _shot(page, f"{width}-appeal-submitted")

    staff = _person(f"w4b-staff-{width}", staff=True, permissions=["review_applications"])
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-appeals"))
    expect(page.get_by_role("heading", name="Slack suspension appeals")).to_be_visible()
    expect(page.get_by_role("heading", name=f"Slack member {join.slack_user_id}")).to_be_visible()
    expect(page.get_by_role("button", name="Approve and reactivate")).to_have_count(0)
    _shot(page, f"{width}-studio-appeal-review")
    for label in (
        "The post is public.",
        re.compile("The post.s author is the applicant"),
        "The profile displays LinkedIn identity verification.",
        re.compile("The post matches the approved template"),
    ):
        page.get_by_label(label).check()
    page.get_by_role("button", name="Verify evidence").click()
    expect(page.get_by_role("button", name="Approve and reactivate")).to_be_visible()
    page.get_by_role("button", name="Approve and reactivate").click()
    expect(page.get_by_role("status")).to_contain_text("The decision was recorded")
    appeal = JoinFlowAppeal.objects.get(join=join)
    assert (appeal.state, appeal.route) == ("approved", "linkedin")
    assert appeal.reinstatement_requested_at is not None
    assert fake.count("POST", "/reinstate") == 1
    page.goto(live_server.url + reverse("studio:slack-appeals") + "?state=approved")
    expect(page.get_by_text("Requested from Moderator")).to_be_visible()
    _shot(page, f"{width}-studio-appeal-approved")

    fake.reactivate(join.moderator_id)
    enforcement.sync()
    assert EmailDelivery.objects.filter(template_key="slack-appeal-approved").count() == 1
    _sign_in(page, live_server, applicant)
    page.goto(live_server.url + reverse("slack-access:appeal"))
    expect(page.get_by_text("Your Slack account is active again")).to_be_visible()
    _shot(page, f"{width}-appeal-reinstated")
    assert fake.count("POST", "/reinstate") == 1


@pytest.mark.parametrize("width", [1440, 390])
def test_join_checks_enforce_state_and_switch_back(page, live_server, fake, width):
    staff = _person(
        f"w4b-operator-{width}",
        staff=True,
        permissions=["review_applications", "manage_join_enforcement"],
    )
    applicant = _person(f"w4b-joiner-{width}")
    _suspend(fake, applicant, f"UENFORCE{width:04d}")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-member-joins"))
    expect(page.get_by_text("Enforce: confirmed outside-flow joins")).to_be_visible()
    expect(page.get_by_text("keep measuring how accurate enforcement is")).to_be_visible()
    expect(page.get_by_text("before enforcement starts")).to_have_count(0)
    joins_table = page.get_by_role("region", name="Recent joins")
    expect(joins_table).to_contain_text("Slack deactivation confirmed, suspended")
    expect(joins_table).to_contain_text("Suspension email sent")
    select = page.get_by_label(re.compile("Actual outcome for"))
    expect(select).to_have_count(1)
    # The placeholder fits its control beside the chevron (no clipped "Not recorded").
    fits = select.evaluate(
        """node => {
            const style = getComputedStyle(node);
            // <body> is a flex column, so an in-flow probe would stretch to the
            // page width; positioned absolutely it shrinks to its text.  The
            // ``font`` shorthand can serialize as "", so copy the longhands.
            const probe = document.createElement("span");
            for (const name of ["fontFamily", "fontSize", "fontWeight", "fontStyle",
                                "letterSpacing"]) {
                probe.style[name] = style[name];
            }
            probe.style.position = "absolute";
            probe.style.visibility = "hidden";
            probe.style.whiteSpace = "nowrap";
            probe.textContent = node.options[node.selectedIndex].text;
            document.body.append(probe);
            const text = probe.getBoundingClientRect().width;
            probe.remove();
            const room = node.clientWidth - parseFloat(style.paddingLeft)
                - parseFloat(style.paddingRight);
            return text <= room;
        }"""
    )
    assert fits
    _shot(page, f"{width}-join-checks-enforce")
    page.get_by_role("button", name="Switch back to observe").click()
    expect(page.get_by_role("status")).to_contain_text("The join check mode was saved")
    expect(page.get_by_text("Observe: the intended action is recorded")).to_be_visible()
    assert join_settings.current_mode().mode == "observe"


EMAIL_CONTEXT = {
    "slack-join-suspended": {"appeal_url": "https://datatalks.club/community/slack/appeal/"},
    "slack-appeal-approved": {"request_url": "https://datatalks.club/community/slack/appeal/"},
    "slack-appeal-declined": {"request_url": "https://datatalks.club/community/slack/appeal/"},
}


@pytest.mark.parametrize("width", [1440, 390])
def test_email_renders(page, width):
    templates = {template.key: template for template in mail_templates.load_templates()}
    page.set_viewport_size({"width": width, "height": 900})
    for key, context in EMAIL_CONTEXT.items():
        assert set(templates[key].required_context) == set(context)
        delivery = EmailDelivery(template_key=key, recipient_email="dev+w4b@dtcdev.click")
        rendered = render_delivery(
            delivery,
            {
                "user_name": "Synthetic Member",
                "site_name": "DataTalks.Club",
                "site_url": "https://datatalks.club",
                **context,
            },
        )
        page.set_content(rendered.html, wait_until="domcontentloaded")
        expect(page.locator("body")).to_contain_text("Synthetic Member")
        _shot(page, f"{width}-email-{key}")
    # An account without a name is greeted "Hi," (never "Hi ,").
    nameless = render_delivery(
        EmailDelivery(template_key="slack-join-suspended", recipient_email="dev+w4b@dtcdev.click"),
        {"user_name": "", "site_name": "DataTalks.Club", **EMAIL_CONTEXT["slack-join-suspended"]},
    )
    page.set_content(nameless.html, wait_until="domcontentloaded")
    expect(page.locator("body")).to_contain_text("Hi,")
    expect(page.locator("body")).not_to_contain_text("Hi ,")
    _shot(page, f"{width}-email-slack-join-suspended-nameless")
