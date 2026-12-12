"""A LinkedIn app share link (lnkd.in/p/…) on the evidence form, with synthetic data only.

The single lnkd.in request is replaced by a canned redirect target, so the
browser run never leaves the machine.
"""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.conf import settings as django_settings
from django.urls import reverse
from playwright.sync_api import expect

from slack_access import linkedin_short_links, services
from slack_access.models import LinkedInEvidence

from .test_slack_linkedin import _goto, _person, _sign_in

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(django_settings.BASE_DIR) / ".tmp" / "screenshots" / "slack-linkedin-share-link"
SHORT = "https://lnkd.in/p/Ab3dEf9h"
CANONICAL = "https://www.linkedin.com/posts/synthetic-person_dtc-share-7100000000000000000-abcd/"


def _shot(page, name):
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    # Drop keyboard focus so the skip link does not cover the capture.
    page.evaluate("document.activeElement && document.activeElement.blur()")
    page.screenshot(path=str(SCREENSHOTS / f"{name}.png"), full_page=True)


@pytest.mark.parametrize("width", [360, 1440])
def test_share_link_fallback_then_saves_the_canonical_post(page, live_server, width):
    applicant = _person(f"slack-li-share-{width}")
    services.apply(applicant)
    page.set_viewport_size({"width": width, "height": 900})
    _sign_in(page, live_server, applicant)
    _goto(page, live_server, live_server.url + reverse("slack-access:application"))
    field = page.get_by_label("Published post URL")
    submit = page.get_by_role("button", name="Submit for review", exact=True)

    unavailable = linkedin_short_links.ShortLinkError("dns")
    with patch.object(linkedin_short_links, "_addresses", side_effect=unavailable):
        field.fill(SHORT)
        submit.click()
        expect(page.locator(".a11y-error-summary")).to_be_visible()
    expect(page.get_by_text("We couldn't open this LinkedIn share link.").first).to_be_visible()
    expect(page.get_by_label("Published post URL")).to_have_value(SHORT)
    _shot(page, f"{width}-share-link-fallback")
    assert LinkedInEvidence.objects.get(application__user=applicant).post_url == ""

    with patch.object(linkedin_short_links, "_location", return_value=CANONICAL + "?rcm=x"):
        page.get_by_label("Published post URL").fill(SHORT + "?utm_source=share")
        page.get_by_role("button", name="Submit for review", exact=True).click()
        expect(page.get_by_text("Your LinkedIn post is awaiting review")).to_be_visible()
    _shot(page, f"{width}-share-link-submitted")
    evidence = LinkedInEvidence.objects.get(application__user=applicant)
    assert (evidence.status, evidence.post_url) == ("submitted", CANONICAL)
