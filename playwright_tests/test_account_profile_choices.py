"""Account settings: Role and Country offer course registration's choices."""

from __future__ import annotations

import pytest
from django.conf import settings
from django.test import Client
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models.learner_profile import LearnerProfile

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("width", (1440, 390))
def test_member_picks_role_and_country_from_the_registration_lists(
    page: Page, live_server, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    email = f"profile-choices-{width}@example.invalid"
    member = User.objects.create_user(username=email, email=email)
    LearnerProfile.objects.create(user=member, registration_role="data_engineer")
    client = Client()
    client.force_login(member)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )

    page.goto(f"{live_server.url}/accounts/settings/")

    role = page.locator("select#id_registration_role")
    expect(role.locator("option:checked")).to_have_text("Data Engineer")
    role.select_option(label="Data Analyst")

    country = page.locator("#id_country")
    country.fill("Germ")
    option = page.locator(".country-combobox-option", has_text="Germany")
    expect(option).to_be_visible()
    # The panel opens under the input, not over the field's label.
    option_box, country_box = option.bounding_box(), country.bounding_box()
    assert option_box is not None and country_box is not None
    assert option_box["y"] > country_box["y"]
    option.click()
    expect(country).to_have_value("Germany")

    page.get_by_role("button", name="Save changes").click()
    expect(page.locator("select#id_registration_role option:checked")).to_have_text("Data Analyst")
    profile = LearnerProfile.objects.get(user=member)
    assert profile.registration_role == "data_analyst"
    assert profile.country == "Germany"
