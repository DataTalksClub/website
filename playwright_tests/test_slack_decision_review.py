"""Review an existing member from the Studio queue using a synthetic account."""

from datetime import timedelta

import pytest
from community_base.mail.models import EmailDelivery
from django.contrib.auth.models import Permission
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect

from slack_access import services
from slack_access.decision_delivery import PURPOSE
from slack_access.models import Application, Membership

from .test_slack_linkedin import POST, _goto, _person, _sign_in

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]


def _moderator(name):
    moderator = _person(name, staff=True)
    moderator.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="slack_access", codename="review_applications"
        )
    )
    return moderator


def _capture(page, settings, width, state):
    assert page.evaluate("document.documentElement.scrollWidth") == width
    directory = settings.BASE_DIR / ".tmp" / "screenshots" / "slack-decision-mail"
    directory.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(directory / f"{state}-{width}.png"), full_page=True)


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_studio_confirms_slack_membership_without_invite(page, live_server, settings, width):
    moderator = _moderator(f"slack-decision-reviewer-{width}")
    applicant = _person(f"slack-decision-existing-member-{width}")
    application = services.apply(applicant, who="Synthetic", work="Learning", what="Study data")
    Membership.objects.create(user=applicant, slack_user_id=f"UDECISION{width}")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, moderator)
    _goto(page, live_server, live_server.url + reverse("studio:slack-review"))

    confirm = page.get_by_role("button", name="Approve or confirm membership")
    expect(confirm).to_be_visible()
    _capture(page, settings, width, "studio-review")
    assert not EmailDelivery.objects.filter(recipient_user=applicant).exists()

    confirm.click()
    expect(page.get_by_text("No applications are awaiting review.")).to_be_visible()
    application.refresh_from_db()
    assert application.state == Application.State.JOINED
    assert application.redirect_digest == ""
    delivery = EmailDelivery.objects.get(recipient_user=applicant)
    assert delivery.purpose == PURPOSE
    assert delivery.recipient_email == applicant.email


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_renewal_applicant_can_resubmit_after_linkedin_correction(
    page, live_server, settings, width
):
    applicant = _person(f"slack-decision-renewal-{width}")
    voucher = _person(f"slack-decision-voucher-{width}")
    Membership.objects.create(user=voucher, slack_user_id=f"UDECISIONV{width}")
    application = services.apply(applicant, who="Synthetic", work="Learning", what="Study data")
    services.submit_linkedin(applicant, post_url=POST)
    services.vouch(voucher, application.vouch_key)
    Application.objects.filter(pk=application.pk).update(
        redirect_issued_at=timezone.now() - timedelta(hours=25)
    )
    services.request_manual_renewal(applicant)
    services.review_linkedin(
        _moderator(f"slack-decision-correction-{width}"),
        application.pk,
        outcome="mismatch",
        issue="private",
    )

    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, applicant)
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    expect(page.get_by_text("Your request for manual addition", exact=False)).to_be_visible()
    expect(page.get_by_role("heading", name="Correct your LinkedIn post")).to_be_visible()
    expect(
        page.get_by_role("heading", name="Option 1: ask a member to vouch for you")
    ).to_have_count(0)
    expect(page.get_by_role("alert")).to_contain_text("the post is not public")
    _capture(page, settings, width, "renewal-correction")
    page.get_by_role("button", name="Submit again").click()
    expect(page.get_by_text("Your LinkedIn post is also awaiting review.")).to_be_visible()
    assert EmailDelivery.objects.filter(recipient_user=applicant, purpose=PURPOSE).count() == 1
