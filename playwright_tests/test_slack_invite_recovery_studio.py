"""A Slack reviewer can recover a single applicant's invite from Studio."""

from datetime import timedelta

import pytest
from django.contrib.auth.models import Permission
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from playwright_tests.test_slack_reconciliation import _person, _sign_in
from slack_access import services
from slack_access.models import Application, Membership

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_reviewers_can_recover_a_consumed_invite(page, live_server, settings, width):
    settings.SLACK_INVITE_URL = ""
    screenshots = settings.BASE_DIR / ".tmp" / "screenshots" / "slack-invite-recovery"
    screenshots.mkdir(parents=True, exist_ok=True)
    staff = _person(f"invite-recovery-staff-{width}", staff=True)
    settings.SLACK_STAFF_APPROVER_EMAIL = staff.email
    staff.user_permissions.add(
        *Permission.objects.filter(
            Q(content_type__app_label="core", codename="access_studio")
            | Q(content_type__app_label="slack_access", codename="review_applications")
        )
    )
    owner = _person(f"invite-recovery-sponsor-{width}")
    applicant = _person(f"invite-recovery-applicant-{width}")
    applicant.first_name = "Sample Applicant"
    applicant.save(update_fields=["first_name"])
    sponsor = Membership.objects.create(user=owner, slack_user_id=f"URECOVERY{width}")
    application = services.apply(applicant, sponsor=sponsor)
    services.rotate_destination(staff, "https://join.slack.com/t/example/shared_invite/first")
    application = services.review(staff, application.pk, approve=True)
    Application.objects.filter(pk=application.pk).update(
        # Opened and run out without a join; an opened invite that is still
        # valid can simply be opened again and needs no recovery.
        redirect_issued_at=timezone.now() - timedelta(hours=25),
        redirect_consumed_at=timezone.now() - timedelta(hours=1),
    )
    services.rotate_destination(staff, "https://join.slack.com/t/example/shared_invite/second")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-review"))
    page.get_by_role("link", name="Approved applications").click()
    link = page.get_by_role("link", name=f"Preview invite recovery for applicant #{applicant.pk}")
    expect(link).to_be_visible()
    page.screenshot(path=str(screenshots / f"{width}-approved.png"), full_page=True)
    link.click()
    expect(page.get_by_role("heading", name="Recover a Slack invitation")).to_be_visible()
    expect(page.get_by_text(f"Sample Applicant #{applicant.pk}", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=str(screenshots / f"{width}-preview.png"), full_page=True)
    page.get_by_label("I verified the Slack destination", exact=False).check()
    page.get_by_role("button", name="Send fresh invitation").click()
    expect(page.get_by_role("status")).to_contain_text("email is queued")
    expect(page.get_by_text(f"Sample Applicant #{applicant.pk}", exact=True)).to_be_visible()
    page.screenshot(path=str(screenshots / f"{width}-result.png"), full_page=True)
    page.get_by_role("link", name="Check invitation status").click()
    expect(page.get_by_text("The applicant already has a current invitation.")).to_be_visible()
    expect(page.get_by_text(f"Sample Applicant #{applicant.pk}", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Send fresh invitation")).to_have_count(0)
