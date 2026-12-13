"""A real browser can submit a survey, and the staff draft preview stores nothing.

The Django test client sends no ``Origin`` header, so it cannot see what a
browser does with the survey pages' referrer policy: under ``no-referrer`` the
form posted with ``Origin: null`` and the CSRF check refused it. These tests
submit through Chromium, choosing the country through the registration
dropdown (``country_combobox.js``) the way a respondent would.
"""

from urllib.parse import urlsplit

import pytest
from allauth.account.models import EmailAddress
from community_base.mail.models import EmailDelivery
from django.conf import settings
from django.test import Client
from django.urls import reverse
from playwright.sync_api import Page, Route, expect

from accounts.models import User
from accounts.studio_test_support import make_studio_user
from surveys import services
from surveys.models import Survey, SurveyResponse, SurveyVersion

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

DEFINITION = {
    "intro": "Synthetic browser survey.",
    "thanks": "Synthetic thanks.",
    "questions": [
        {
            "id": "country",
            "type": "single",
            "prompt": "Where do you live?",
            "required": True,
            "options_source": "countries",
        },
        {
            "id": "role",
            "type": "single",
            "prompt": "Role?",
            "options": [{"value": "ds", "label": "DS"}, {"value": "other", "label": "Other"}],
        },
    ],
}


def _choose_country(page: Page, typed: str, option: str) -> None:
    field = page.locator("[data-country-combobox-input]")
    field.click()
    field.fill(typed)
    page.locator("[data-country-combobox-panel]").get_by_text(option, exact=True).click()
    expect(field).to_have_value(option)


def _dismiss_consent(page: Page) -> None:
    button = page.get_by_role("button", name="Keep analytics off")
    if button.count():
        button.first.click()


def test_respondent_submits_through_the_browser(page: Page, live_server) -> None:
    survey = services.create_survey(slug="browser-survey", title="Browser survey")
    services.save_draft(survey, DEFINITION)
    services.publish(survey)

    page.goto(f"{live_server.url}{reverse('surveys:take', args=['browser-survey'])}")
    _dismiss_consent(page)
    _choose_country(page, "Germ", "Germany")
    page.get_by_label("DS").check()
    page.get_by_role("button", name="Submit answers").click()

    expect(page.get_by_text("Synthetic thanks.")).to_be_visible()
    assert SurveyResponse.objects.get().answers == {"country": "Germany", "role": "ds"}


def test_survey_any_branch_respects_hidden_dependencies(page: Page, live_server) -> None:
    survey = services.create_survey(slug="browser-branches", title="Branching survey")
    services.save_draft(
        survey,
        {
            **DEFINITION,
            "questions": [
                *DEFINITION["questions"],
                {
                    "id": "projects",
                    "prompt": "Do you use AI in projects?",
                    "type": "single",
                    "show_if": {"question": "role", "equals": ["other"]},
                    "options": [{"value": "yes", "label": "Yes"}],
                },
                {
                    "id": "personal",
                    "prompt": "Do you use AI at home?",
                    "type": "single",
                    "options": [{"value": "yes", "label": "At home"}],
                },
                {
                    "id": "usage",
                    "prompt": "How many projects use it?",
                    "type": "number",
                    "min": 0,
                    "section": "Your AI projects",
                    "show_if_any": [
                        {"question": "projects", "equals": ["yes"]},
                        {"question": "personal", "equals": ["yes"]},
                    ],
                },
            ],
        },
    )
    services.publish(survey)
    page.goto(f"{live_server.url}{reverse('surveys:take', args=[survey.slug])}")
    _dismiss_consent(page)
    _choose_country(page, "Germ", "Germany")

    projects = page.get_by_role("heading", name="Your AI projects")
    usage = page.locator("#q_usage")
    expect(projects).to_be_hidden()
    page.get_by_label("Other", exact=True).check()
    page.get_by_label("Yes", exact=True).check()
    expect(projects).to_be_visible()
    expect(usage).to_have_attribute("min", "0")
    usage.fill("2")

    page.get_by_label("DS", exact=True).check()
    expect(projects).to_be_hidden()
    expect(usage).to_be_hidden()
    page.get_by_label("At home", exact=True).check()
    expect(projects).to_be_visible()
    expect(usage).to_have_value("2")
    page.get_by_role("button", name="Submit answers").click()

    expect(page.get_by_text("Synthetic thanks.")).to_be_visible()
    assert SurveyResponse.objects.get().answers == {
        "country": "Germany",
        "role": "ds",
        "personal": "yes",
        "usage": 2,
    }


def test_guest_signs_in_and_requests_a_certificate_in_the_same_browser(
    page: Page, live_server
) -> None:
    survey = services.create_survey(slug="browser-attach", title="Browser survey")
    services.save_draft(survey, DEFINITION)
    services.publish(survey)
    password = "a-sufficiently-long-browser-password-1"
    user = User.objects.create_user(
        username="survey-browser-member",
        email="survey-browser@example.invalid",
        password=password,
        first_name="Ada",
        last_name="Lovelace",
    )
    EmailAddress.objects.create(user=user, email=user.email, verified=True, primary=True)

    page.goto(f"{live_server.url}{reverse('surveys:take', args=[survey.slug])}")
    _dismiss_consent(page)
    _choose_country(page, "Germ", "Germany")
    page.get_by_role("button", name="Submit answers").click()
    edit_url = page.get_by_label("Private edit link").input_value()
    page.locator("main").get_by_role("link", name="Sign in", exact=True).click()
    page.locator("#id_login").fill(user.email)
    page.locator("#id_password").fill(password)
    page.get_by_role("button", name="Sign in", exact=True).click()

    certificate = page.get_by_label("Email me my tree certificate")
    expect(certificate).not_to_be_checked()
    assert SurveyResponse.objects.get().user_id is None
    certificate.check()
    page.get_by_role("button", name="Save to my account").click()
    expect(
        page.get_by_text("Your answers are saved to your DataTalks.Club account.")
    ).to_be_visible()
    saved = SurveyResponse.objects.get()
    assert saved.user_id == user.pk
    delivery = EmailDelivery.objects.get(purpose="survey-tree")
    assert saved.certificate_name == "Ada Lovelace"
    account_edit_url = urlsplit(delivery.context_data["edit_url"]).path
    page.goto(f"{live_server.url}{account_edit_url}")
    expect(page.get_by_role("button", name="Save changes")).to_be_visible()

    page.goto(edit_url)
    expect(page.get_by_role("button", name="Save changes")).to_be_visible()


def test_staff_preview_checks_answers_in_the_browser_and_stores_nothing(
    page: Page, live_server
) -> None:
    survey = services.create_survey(slug="browser-draft", title="Browser draft")
    services.save_draft(survey, DEFINITION)
    staff = make_studio_user(username="browser-staff", roles=("site_admin",))
    client = Client()
    client.force_login(staff)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )

    page.goto(f"{live_server.url}{reverse('studio:survey-preview', args=['browser-draft'])}")
    _dismiss_consent(page)
    page.get_by_role("button", name="Check answers").click()
    expect(page.get_by_text("Check the highlighted questions")).to_be_visible()

    _choose_country(page, "Bra", "Brazil")
    page.get_by_role("button", name="Check answers").click()
    expect(page.get_by_text("Every answer passed validation")).to_be_visible()

    assert SurveyResponse.objects.count() == 0
    assert SurveyVersion.objects.count() == 0
    assert Survey.objects.get().status == Survey.Status.DRAFT
    public = page.request.get(f"{live_server.url}/surveys/browser-draft/")
    assert public.status == 404


def test_staff_preview_combobox_opens_when_typed_before_scripts_finish(
    page: Page, live_server
) -> None:
    """Focusing and typing into the combobox before post-submit scripts finish
    must neither lose focus to the error summary nor leave the dropdown closed.
    """
    survey = services.create_survey(slug="browser-draft-race", title="Browser draft")
    services.save_draft(survey, DEFINITION)
    staff = make_studio_user(username="browser-staff-race", roles=("site_admin",))
    client = Client()
    client.force_login(staff)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )

    page.goto(f"{live_server.url}{reverse('studio:survey-preview', args=['browser-draft-race'])}")
    _dismiss_consent(page)

    held: list[Route] = []

    def hold(route: Route) -> None:
        held.append(route)

    page.route("**/static/country_combobox*.js", hold)
    page.route("**/static/core/accessibility*.js", hold)
    try:
        page.get_by_role("button", name="Check answers").click()
        expect(page.get_by_text("Check the highlighted questions")).to_be_visible()

        field = page.locator("[data-country-combobox-input]")
        field.click()
        field.fill("Bra")

        assert len(held) == 2, f"Expected both hydration scripts to be intercepted, got {len(held)}"
        while held:
            held.pop(0).continue_()

        page.locator("[data-country-combobox-panel]").get_by_text("Brazil", exact=True).click()
        expect(field).to_have_value("Brazil")
    finally:
        while held:
            held.pop(0).continue_()
        page.unroute("**/static/country_combobox*.js")
        page.unroute("**/static/core/accessibility*.js")
