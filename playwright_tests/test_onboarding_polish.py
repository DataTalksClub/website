"""#670 W7 polish, in a real browser at desktop and phone widths.

* The Studio Slack review queue separates each application, and the LinkedIn
  author check names the applicant (never "the author is the author").
* A course's Company answer is never asked again: the onboarding
  questionnaire is the profile step (a short bio and optional links).
* An event that closed before the emailed link was opened sends the visitor
  back to the event page saying the address is confirmed.

Synthetic ``dev+...@dtcdev.click`` people only.  Screenshots, with the
consent banner dismissed, go to ``.tmp/screenshots/w7-polish``.
"""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.conf import settings as django_settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from onboarding import services as onboarding_services
from onboarding.models import PendingIntent
from slack_access import services
from slack_access.schemas import LINKEDIN_AUTHOR_CHECK

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "w7-polish"
POST = "https://www.linkedin.com/posts/synthetic-person_dtc-activity-7100000000000000000-abcd"
CONFIRM_PATH = re.compile(r"(/onboarding/confirm/[^/]+/)")


def _person(name, *, staff=False):
    user = get_user_model().objects.create_user(
        username=name, email=f"dev+{name}@dtcdev.click", is_staff=staff
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)
    return user


def _sign_in(page, live_server, user):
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


def _no_banner(page, live_server):
    # "Keep analytics off" up front, so the consent banner never covers a page.
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    )


def _shot(page, name, width):
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.screenshot(path=str(SCREENSHOTS / f"{name}-{width}.png"), full_page=True)


def _confirm_path(email):
    delivery = EmailDelivery.objects.filter(
        purpose=onboarding_services.VERIFY_PURPOSE, recipient_email=email
    ).latest("pk")
    match = CONFIRM_PATH.search(delivery.context_data["confirm_url"])
    assert match is not None
    return match.group(1)


@pytest.mark.parametrize("width", [1440, 390])
def test_review_queue_separates_applications(page: Page, live_server, width):
    staff = _person(f"w7-reviewer-{width}", staff=True)
    staff.user_permissions.add(
        *Permission.objects.filter(
            content_type__app_label="slack_access", codename="review_applications"
        ),
        Permission.objects.get(content_type__app_label="core", codename="access_studio"),
    )
    for name in ("w7-first", "w7-second"):
        applicant = _person(f"{name}-{width}")
        services.apply(applicant)
    # The first one posted without a profile URL: the check is the post's author.
    services.submit_linkedin(
        get_user_model().objects.get(username=f"w7-first-{width}"), post_url=POST
    )

    page.set_viewport_size({"width": width, "height": 900})
    _no_banner(page, live_server)
    _sign_in(page, live_server, staff)
    page.goto(live_server.url + reverse("studio:slack-review"))
    rows = page.locator(".row-list > .list-row")
    expect(rows).to_have_count(2)
    expect(page.get_by_label(LINKEDIN_AUTHOR_CHECK)).to_be_visible()
    # The first card's Decline sits above a divider, clear of the next heading.
    decline = rows.nth(0).get_by_role("button", name="Decline", exact=True)
    heading = rows.nth(1).get_by_role("heading", level=2)
    gap = heading.bounding_box()["y"] - (
        decline.bounding_box()["y"] + decline.bounding_box()["height"]
    )
    assert gap >= 16, gap
    border = rows.nth(1).evaluate("el => getComputedStyle(el).borderTopStyle")
    border_prev = rows.nth(0).evaluate("el => getComputedStyle(el).borderBottomStyle")
    assert "solid" in (border, border_prev), (border, border_prev)
    _shot(page, "studio-slack-review", width)


@pytest.mark.parametrize("width", [1440, 390])
def test_course_questionnaire_is_the_profile_step(page: Page, live_server, width):
    from courses.models import Cohort, Course, CourseRegistration, RegistrationCampaign

    family = Course.objects.create(slug=f"w7-zoomcamp-{width}", title="W7 Zoomcamp")
    cohort = Cohort.objects.create(
        course=family,
        slug=f"w7-zoomcamp-2027-{width}",
        title="W7 Zoomcamp 2027",
        description="Course description",
        year=2027,
        start_date=timezone.localdate() + timedelta(days=30),
    )
    RegistrationCampaign.objects.create(
        slug=f"w7-zoomcamp-{width}", title="W7 Zoomcamp", current_course=cohort, is_active=True
    )
    email = f"dev+w7-course-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    _no_banner(page, live_server)
    with patch(
        "courses.email_validation._mx_records_for_domain",
        return_value=[SimpleNamespace(exchange="mx.example.net.", preference=10)],
    ):
        page.goto(f"{live_server.url}{reverse('course_family', args=[family.slug])}#register")
        form = page.locator("#register [data-registration-form]").last
        fold = page.locator("#register [data-registration-email-fold] summary")
        if fold.count() and fold.first.is_visible():
            fold.first.click()
        form.locator('input[name="email"]').fill(email)
        form.locator('input[name="name"]').fill("Synthetic Person")
        form.locator('input[name="country"]').fill("Germany")
        form.locator('select[name="role"]').select_option(CourseRegistration.Role.DATA_SCIENTIST)
        form.locator('input[name="company_name"]').fill("Synthetic Labs")
        form.locator('input[name="accepted_newsletter"]').check()
        form.locator("[data-registration-submit]").click()

        page.wait_for_url("**/onboarding/course/")
        # The course form already asked the company. The questionnaire is the
        # profile step (intake 2955fb98): a short bio and optional links.
        for absent in ("Who are you?", "What do you do?", "Where do you work or study?"):
            expect(page.get_by_label(absent)).to_have_count(0)
        bio = page.get_by_label("Short bio")
        expect(bio).to_have_value("")
        bio.fill("Synthetic data science")
        page.get_by_label("LinkedIn profile URL").fill(
            "https://www.linkedin.com/in/synthetic-learner/"
        )
        _shot(page, "course-questionnaire-profile-step", width)
        page.get_by_role("button", name="Register", exact=True).click()
        expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()
    assert PendingIntent.objects.get(email=email).entrance == {
        "about_me": "Synthetic data science",
        "linkedin_url": "https://www.linkedin.com/in/synthetic-learner/",
        "x_url": "",
        "personal_website_url": "",
    }


@pytest.mark.parametrize("width", [1440, 390])
def test_closed_event_landing_confirms_the_email(page: Page, live_server, width):
    from community_base.events.models import Event, EventRegistration

    from events.identity import create_event_identity
    from test_support.event_pictures import TEST_EVENT_PICTURE

    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        title=f"Synthetic W7 webinar {width}",
        event_type="webinar",
        speakers=[("janedoe", "Jane Doe")],
        description="What the synthetic session is about.",
        starts_at=timezone.now() + timedelta(days=5),
    )
    path = f"/events/{event.public_id}/{event.slug}"
    email = f"dev+w7-event-{width}@dtcdev.click"
    page.set_viewport_size({"width": width, "height": 900})
    _no_banner(page, live_server)
    page.goto(live_server.url + path)
    reveal = page.locator("[aria-controls=event-register-email-form]")
    if reveal.count() and reveal.first.is_visible():
        reveal.first.click()
    form = page.locator("#event-register-email-form")
    form.locator("input[name=email]").fill(email)
    form.locator("input[name=newsletter_consent]").check()
    form.get_by_role("button", name="Register").click()
    page.wait_for_url("**/onboarding/event/")
    page.get_by_label("Short bio").fill("Synthetic work")
    page.get_by_role("button", name="Register", exact=True).click()
    expect(page.get_by_role("heading", name="Check your email", level=1)).to_be_visible()

    # The event ends before the visitor opens the emailed link.
    # Saved through the model, so the page's published-records snapshot follows.
    event = Event.objects.get(pk=event.pk)
    event.start_datetime = timezone.now() - timedelta(days=2)
    event.end_datetime = event.start_datetime + timedelta(hours=1)
    event.save()
    page.goto(live_server.url + _confirm_path(email))
    page.get_by_role("button", name="Confirm my email", exact=True).click()
    page.wait_for_url(re.compile(r"\?registered=closed&confirmed=email$"))
    notice = page.get_by_role("alert").filter(has_text="Registration for this event is closed.")
    expect(notice).to_be_visible()
    expect(notice).to_contain_text("Your email address is confirmed.")
    assert not EventRegistration.objects.exists()
    page.locator("#event-register-heading").scroll_into_view_if_needed()
    _shot(page, "event-closed-confirmed", width)
