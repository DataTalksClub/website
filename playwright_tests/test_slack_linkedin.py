"""#670: the /slack approval copy and the LinkedIn ownership route, end to end in a browser."""

import re
from pathlib import Path

import pytest
from allauth.account.models import EmailAddress
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from playwright.sync_api import expect

from slack_access import services
from slack_access.models import Application, LinkedInEvidence, Membership

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "w5-slack-linkedin"
POST = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"
PROFILE = "https://www.linkedin.com/in/synthetic-person/"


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
            }
        ]
    )


def _goto(page, live_server, url):
    # Choose "keep analytics off" up front so the consent banner never covers a page.
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    )
    page.goto(url)


def _shot(page, name):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


def _ensure_slack_page():
    from content.models import SyncedDocument
    from test_support.reference_data import load_synced_site_pages

    kinds = ("podcast_platforms", "slack_page", "newsletter_page")
    if not SyncedDocument.objects.filter(content_kind="slack_page").exists():
        SyncedDocument.objects.filter(content_kind__in=kinds).delete()
        load_synced_site_pages()
    row = SyncedDocument.objects.get(content_kind="slack_page")
    if len(row.record["benefits"]) == 1:
        row.record["benefits"].append(
            {
                **row.record["benefits"][0],
                "title": "Synthetic peer learning",
                "body": "Discuss a project or ask for help with a course.",
            }
        )
        row.save(update_fields=["record"])


@pytest.mark.parametrize("width", [360, 390, 1440, 1920])
def test_slack_page_explains_both_approval_routes(page, live_server, width):
    _ensure_slack_page()
    page.set_viewport_size({"width": width, "height": 900})
    _goto(page, live_server, live_server.url + "/slack")
    section = page.get_by_role("region", name="Two ways to join")
    expect(section).to_contain_text("high volume of spam and scam messages")
    expect(section).to_contain_text("inspired by arXiv")
    expect(section.get_by_role("heading", name="A Slack member vouches for you")).to_be_visible()
    expect(
        section.get_by_role("heading", name="You prove you own a verified LinkedIn profile")
    ).to_be_visible()
    expect(section.get_by_role("link", name="How vouching works →")).to_have_attribute(
        "href", "/docs/general/slack/vouching/"
    )
    expect(section.get_by_role("link", name="How LinkedIn verification works →")).to_have_attribute(
        "href", "/docs/general/slack/linkedin-verification/"
    )
    # No new action: the section explains, the one Join Slack action stays.
    assert section.locator("a.cta").count() == 0
    assert "airtable" not in page.content().lower()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"{width}-slack-landing")
    for heading, phrases in (
        (
            "A Slack member vouches for you",
            ("Copy vouch link", "sample post", "public profile", "Request manual addition"),
        ),
        (
            "You prove you own a verified LinkedIn profile",
            (
                "badge for identity verification",
                "Anyone",
                "@DataTalksClub",
                "https://datatalks.club/slack",
                "final line",
                "paste its URL",
                "review posts daily",
                "delete yours after we approve",
            ),
        ),
    ):
        option = section.locator(".card").filter(
            has=page.get_by_role("heading", name=heading, exact=True)
        )
        expect(option.get_by_role("link", name="Slack request")).to_have_attribute(
            "href", reverse("slack-access:application")
        )
        for phrase in phrases:
            expect(option).to_contain_text(phrase)


@pytest.mark.parametrize("width", [1440, 390])
def test_linkedin_route_submit_mismatch_resubmit_verify_and_approve(
    page, live_server, settings, width
):
    settings.SLACK_INVITE_URL = "https://join.slack.com/t/synthetic/shared_invite/test"
    applicant = _person(f"slack-li-applicant-{width}")
    staff = _person(f"slack-li-reviewer-{width}", staff=True)
    staff.user_permissions.add(
        Permission.objects.get(
            content_type__app_label="slack_access", codename="review_applications"
        )
    )
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, applicant)
    # No request yet: /community/slack/ hands over to the onboarding questionnaire (W2a).
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    expect(page).to_have_url(re.compile(r"/onboarding/"))
    _shot(page, f"{width}-application-no-request")
    services.apply(applicant, who="Synthetic", work="Synthetic workplace", what="Study data")
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    expect(page.get_by_text("Status: Awaiting approval", exact=True)).to_be_visible()
    expect(
        page.get_by_text("The community team reviews applications once a day.").first
    ).to_be_visible()
    expect(page.get_by_text("Tell us about yourself to request access")).to_have_count(0)
    application = Application.objects.get(user=applicant)
    code = application.linkedin_evidence.code
    post = page.locator("[data-linkedin-post] p")
    # innerText is what a reader copies: the exact template, blank lines included.
    assert post.inner_text() == (
        "I'm applying to join the @DataTalksClub Slack to "
        "[say what you want to learn or discuss].\n\n"
        "Join the community at https://datatalks.club/slack\n\n"
        f"Verification code {code}"
    )
    _shot(page, f"{width}-application-pending-linkedin")

    page.get_by_label("Published post URL").fill("https://example.invalid/not-linkedin")
    page.get_by_label("Your LinkedIn profile URL").fill(PROFILE)
    page.get_by_role("button", name="Submit for review", exact=True).click()
    expect(page.locator(".a11y-error-summary")).to_be_visible()
    expect(page.get_by_text("Enter a valid LinkedIn post URL").first).to_be_visible()
    page.get_by_label("Published post URL").fill(POST + "?utm_source=share")
    # The profile is optional: the reviewer reaches the author from the post.
    page.get_by_label("Your LinkedIn profile URL").fill("")
    page.get_by_role("button", name="Submit for review", exact=True).click()
    expect(page.get_by_text("Your LinkedIn post is awaiting review")).to_be_visible()
    _shot(page, f"{width}-application-evidence-submitted")

    _sign_in(page, live_server, staff)
    _goto(page, live_server, live_server.url + reverse("studio:slack-review"))
    expect(page.get_by_role("heading", name="LinkedIn ownership evidence")).to_be_visible()
    expect(page.get_by_role("link", name=POST)).to_be_visible()
    expect(page.get_by_role("button", name="Approve", exact=True)).to_have_count(0)
    _shot(page, f"{width}-studio-review-evidence")
    page.get_by_label("What is wrong").select_option("private")
    page.get_by_role("button", name="Mark mismatched", exact=True).click()
    expect(page.get_by_text("Marked mismatched (private)", exact=False)).to_be_visible()

    _sign_in(page, live_server, applicant)
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    expect(page.get_by_role("alert")).to_contain_text("the post is not public")
    _shot(page, f"{width}-application-mismatched")
    page.get_by_role("button", name="Submit again", exact=True).click()
    expect(page.get_by_text("Your LinkedIn post is awaiting review")).to_be_visible()

    _sign_in(page, live_server, staff)
    _goto(page, live_server, live_server.url + reverse("studio:slack-review"))
    for label in (
        "The post is public.",
        "The post's author is the applicant",
        "The profile displays LinkedIn identity verification.",
        "The post matches the approved template",
    ):
        page.get_by_label(label, exact=False).check()
    page.get_by_role("button", name="Verify evidence", exact=True).click()
    page.get_by_role("button", name="Approve", exact=True).click()
    application.refresh_from_db()
    assert application.state == Application.State.APPROVED
    assert application.approval_source == "linkedin"
    assert LinkedInEvidence.objects.get(application=application).reviewed_by == staff

    _sign_in(page, live_server, applicant)
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    expect(page.get_by_role("button", name="Join DataTalks.Club Slack", exact=True)).to_be_visible()


@pytest.mark.parametrize("width", [360, 390, 1440, 1920])
def test_vouch_page_warns_before_the_confirmation(page, live_server, width):
    applicant = _person(f"slack-li-vouchee-{width}")
    voucher = _person(f"slack-li-voucher-{width}")
    Membership.objects.create(user=voucher, slack_user_id=f"ULIVCH{width}")
    application = services.apply(applicant, who="Synthetic", work="Synthetic", what="Data")
    page.set_viewport_size({"width": width, "height": 900})
    vouch_url = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])
    _goto(page, live_server, vouch_url)
    expect(page.locator("main").get_by_role("link", name="Sign in", exact=True)).to_be_visible()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    _sign_in(page, live_server, voucher)
    _goto(page, live_server, vouch_url)
    expect(page.get_by_role("note")).to_contain_text("both accounts can be suspended")
    expect(page.get_by_role("note")).to_contain_text(
        "If you haven't met them, look at their public profile"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"{width}-vouch")
    acknowledgement = page.get_by_label(
        "I've checked who this person is and accept responsibility for vouching for them."
    )
    expect(acknowledgement).not_to_be_checked()
    acknowledgement.check()
    page.get_by_role("button", name="Confirm my vouch", exact=True).click()
    expect(page.get_by_text("Your vouch is recorded.", exact=False)).to_be_visible()
    page.goto(vouch_url)
    expect(page.get_by_role("button", name="Confirm my vouch", exact=True)).to_have_count(0)


@pytest.mark.parametrize("width", [360, 390, 1440, 1920])
def test_member_invitation_retains_explicit_acknowledgement(page, live_server, width):
    voucher = _person(f"slack-member-invitation-{width}")
    Membership.objects.create(user=voucher, slack_user_id=f"UINVITE{width}")
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, voucher)
    _goto(page, live_server, live_server.url + reverse("slack-access:invite"))
    warning = page.locator("#slack-responsibility-warning")
    expect(warning).to_contain_text("both accounts can be suspended")
    expect(warning).to_contain_text("Only vouch for people you know and trust.")
    acknowledgement = page.get_by_label("I know this person and accept this responsibility.")
    expect(acknowledgement).not_to_be_checked()
    expect(page.get_by_role("button", name="Create member invitation")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"{width}-member-invitation")


@pytest.mark.parametrize("width", [360, 390, 1440, 1920])
def test_share_the_pending_application_vouch_link(page, live_server, width):
    applicant = _person(f"slack-share-{width}")
    application = services.apply(
        applicant, who="Private name", work="Private workplace", what="Private answers"
    )
    page.set_viewport_size({"width": width, "height": 900})
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    _sign_in(page, live_server, applicant)
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    url = live_server.url + reverse("slack-access:vouch", args=[application.vouch_key])
    expect(page.get_by_label("Your vouch link")).to_have_value(url)
    if width in (360, 1440):
        _shot(page, f"{width}-application-share-collapsed")
    copy_link = page.get_by_role("button", name="Copy vouch link")
    # "Copied" is shorter than the label, and must not move the field beside it.
    button_width = copy_link.evaluate("button => button.offsetWidth")
    copy_link.click()
    assert page.evaluate("navigator.clipboard.readText()") == url
    copied = page.get_by_role("button", name="Copied", exact=True)
    expect(copied).to_be_visible()
    assert copied.evaluate("button => button.offsetWidth") == button_width
    page.get_by_text("Sample post to ask for a vouch", exact=True).click()
    sample = page.locator("blockquote[data-copy-value]")
    # The owner's post, with the request's own vouch link for its placeholder.
    expect(sample).to_contain_text(url)
    assert sample.locator("p").all_inner_texts() == [
        "Hey everyone! I'm [name], and I [say a little about what you do]. I'd like to join "
        "the DataTalks.Club Slack to [say what you want to learn or discuss]. If you're "
        "already a member and feel comfortable vouching for me, would you use my vouch link?",
        url,
    ]
    page.get_by_role("button", name="Copy sample post").click()
    assert page.evaluate("navigator.clipboard.readText()") == (
        "Hey everyone! I'm [name], and I [say a little about what you do]. "
        "I'd like to join the DataTalks.Club Slack to [say what you want to learn or discuss]. "
        "If you're already a member and feel comfortable vouching for me, "
        f"would you use my vouch link?\n\n{url}"
    )
    # Sharing publishes the link only: no answer, and no single-use invitation.
    expect(page.locator("main")).not_to_contain_text("Private")
    expect(page.locator('input[name="action"][value="redeem"]')).to_have_count(0)
    # One primary action on the page, and the copy controls are not it.
    expect(page.get_by_role("button", name="Submit for review")).to_be_visible()
    for name in ("Copy vouch link", "Copy sample post"):
        expect(page.get_by_role("button", name=name)).to_have_class(
            re.compile(r"\bcta-secondary\b")
        )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.evaluate("document.activeElement?.blur(); window.scrollTo(0, 0)")
    _shot(page, f"{width}-application-share-post")
    # The shared link opens the vouch page, which shows none of the answers.
    page.goto(url)
    expect(page.get_by_role("note")).to_contain_text("both accounts can be suspended")
    expect(page.locator("main")).not_to_contain_text("Private")
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    page.get_by_text("Sample post to ask for a vouch", exact=True).click()
    if width == 360:
        page.evaluate(
            "() => { navigator.clipboard.writeText = () => Promise.reject(new Error('denied')); }"
        )
        page.get_by_role("button", name="Copy sample post").click()
        expect(page.get_by_role("button", name="Copy manually")).to_be_visible()
        assert url in page.evaluate("window.getSelection().toString()")
