"""Exercise consent and payload guards in a browser without contacting analytics."""

from pathlib import Path
from urllib.parse import urlsplit

import pytest
from django.template.loader import render_to_string
from playwright.sync_api import Page, expect

from core.middleware import SECURITY_HEADERS
from core.source_policy import UMAMI_ORIGIN, UMAMI_WEBSITE_ID, umami_public_path

pytestmark = pytest.mark.core


def install_page(
    page: Page, host: str = "datatalks.club", path: str = "/privacy", referer: str | None = None
) -> list:
    footer = render_to_string(
        "core/_site_footer.html",
        {
            "umami_script_url": (
                f"{UMAMI_ORIGIN}/script.js" if umami_public_path(urlsplit(path).path) else ""
            ),
            "umami_website_id": UMAMI_WEBSITE_ID,
            "umami_page_path": urlsplit(path).path,
        },
    )
    html = (
        "<!doctype html><html><head><title>Synthetic private title</title></head>"
        f"<body>{footer}<script src='/preferences.js'></script></body></html>"
    )
    script = Path("core/static/core/analytics_preferences.js").read_text()
    requests = []
    # This provider double calls the documented before-send hook with a hostile
    # payload. The assertion verifies the boundary, not provider implementation.
    provider = """window.umami = {track: function (name) {
      var raw = {
        title: document.title, url: location.href, referrer: 'https://example.com/?token=synthetic',
        id: 'synthetic-user', data: {email: 'synthetic@example.invalid', file: 'secret.parquet'}
      };
      if (typeof name === 'string' && name) raw.name = name;
      var payload = window.dtcUmamiBeforeSend('event', raw);
      if (payload) fetch('/captured', {method: 'POST', body: JSON.stringify(payload)});
    }};"""

    def route(request_route):
        request = request_route.request
        if request.url == f"{UMAMI_ORIGIN}/script.js":
            requests.append("script")
            request_route.fulfill(body=provider, content_type="application/javascript")
        elif request.url.endswith("/preferences.js"):
            request_route.fulfill(body=script, content_type="application/javascript")
        elif request.url.endswith("/captured"):
            requests.append(request.post_data_json)
            request_route.fulfill(body="{}", content_type="application/json")
        else:
            request_route.fulfill(
                body=html,
                content_type="text/html",
                headers={
                    "Content-Security-Policy": SECURITY_HEADERS["Content-Security-Policy"],
                },
            )

    page.route("**/*", route)
    page.goto(f"https://{host}{path}", wait_until="networkidle", referer=referer)
    return requests


@pytest.mark.parametrize(
    "path",
    [
        "/privacy",
        "/blog/safe-slug.html",
        "/books/safe-slug.html",
        "/podcast/s01/e01-safe-slug",
        "/podcast/safe-slug.html",
        "/people/safe-person.html",
        "/wiki/safe-topic",
        "/courses/safe-course",
        "/events/123/safe-event",
        "/faq/safe-course.html",
        "/tools/parquet-viewer",
    ],
)
def test_consent_allow_minimizes_payload_and_withdrawal_blocks_later_sends(page: Page, path: str):
    requests = install_page(page, path=path + "?utm_source=synthetic#synthetic-fragment")
    assert requests == []
    page.get_by_role("button", name="Allow analytics", exact=True).click()
    expect(page.locator("script[data-website-id]")).to_have_attribute("data-auto-track", "false")
    page.wait_for_function("window.umami !== undefined")
    page.wait_for_timeout(50)
    assert requests == [
        "script",
        {
            "website": UMAMI_WEBSITE_ID,
            "hostname": "datatalks.club",
            "url": path,
            "language": "en-US",
            "screen": page.evaluate("screen.width + 'x' + screen.height"),
        },
    ]
    page.evaluate("history.pushState({}, '', '/register/synthetic-token')")
    assert page.evaluate("window.dtcUmamiBeforeSend('event', {})") is None
    page.evaluate("history.back()")
    page.wait_for_url("**" + path + "?utm_source=synthetic#synthetic-fragment")
    page.get_by_role("button", name="Analytics preferences", exact=True).click()
    page.get_by_role("button", name="Keep analytics off", exact=True).click()
    page.evaluate("window.umami.track()")
    assert len(requests) == 2
    page.reload(wait_until="networkidle")
    assert len(requests) == 2


@pytest.mark.parametrize(
    "referer,query,expected",
    [
        ("https://chatgpt.com/c/synthetic-conversation?q=secret", "", "https://chatgpt.com/"),
        ("https://www.perplexity.ai/search/synthetic", "", "https://perplexity.ai/"),
        ("https://gemini.google.com/app/synthetic", "", "https://gemini.google.com/"),
        ("https://claude.ai/chat/synthetic", "", "https://claude.ai/"),
        ("https://copilot.microsoft.com/chats/synthetic", "", "https://copilot.microsoft.com/"),
        (None, "?utm_source=chatgpt.com", "https://chatgpt.com/"),
        ("https://www.google.com/search?q=secret", "", None),
        ("https://chatgpt.com.example.net/", "?utm_source=newsletter", None),
    ],
)
def test_ai_assistant_referral_sends_only_the_assistant_origin(
    page: Page, referer: str | None, query: str, expected: str | None
):
    requests = install_page(page, path="/academy" + query, referer=referer)
    page.get_by_role("button", name="Allow analytics", exact=True).click()
    page.wait_for_function("window.umami !== undefined")
    page.wait_for_timeout(50)
    payload = {
        "website": UMAMI_WEBSITE_ID,
        "hostname": "datatalks.club",
        "url": "/academy",
        "language": "en-US",
        "screen": page.evaluate("screen.width + 'x' + screen.height"),
    }
    if expected:
        payload["referrer"] = expected
    assert requests == ["script", payload]


@pytest.mark.parametrize(
    "host,path",
    [
        ("dev.datatalks.club", "/privacy"),
        ("localhost", "/privacy"),
        ("preview.datatalks.club", "/privacy"),
        ("datatalks.club", "/accounts/login/"),
        ("datatalks.club", "/courses/ml/2026/homework/1"),
        ("datatalks.club", "/register/synthetic-token"),
    ],
)
def test_consent_cannot_enable_private_or_nonproduction_tracking(page: Page, host: str, path: str):
    requests = install_page(page, host=host, path=path)
    page.get_by_role("button", name="Allow analytics", exact=True).click()
    assert requests == []
    assert page.evaluate("window.dtcUmamiBeforeSend('event', {})") is None


@pytest.mark.parametrize("value", ["v1.deny", "v0.allow", "allow", "malformed"])
def test_unknown_or_denied_consent_does_not_load_provider(page: Page, value: str):
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": value, "url": "https://datatalks.club"}]
    )
    assert install_page(page) == []


def test_parquet_viewer_file_opened_event_carries_zero_file_metadata(page: Page):
    requests = install_page(page, path="/tools/parquet-viewer")
    assert page.evaluate("window.dtcTrackToolEvent('file_opened')") is False
    assert requests == []

    page.get_by_role("button", name="Allow analytics", exact=True).click()
    page.wait_for_function("window.umami !== undefined")
    page.wait_for_timeout(50)
    assert len(requests) == 2

    assert (
        page.evaluate(
            "window.dtcTrackToolEvent('file_opened', {file: 'secret.parquet', size: 9984})"
        )
        is True
    )
    page.wait_for_timeout(50)
    assert requests[-1] == {
        "website": UMAMI_WEBSITE_ID,
        "hostname": "datatalks.club",
        "url": "/tools/parquet-viewer",
        "name": "file_opened",
    }

    # Unlisted custom event names and wrong-route calls are dropped.
    assert page.evaluate("window.dtcTrackToolEvent('other_event')") is False
    assert len(requests) == 3
    page.get_by_role("button", name="Analytics preferences", exact=True).click()
    page.get_by_role("button", name="Keep analytics off", exact=True).click()
    assert page.evaluate("window.dtcTrackToolEvent('file_opened')") is False
    assert len(requests) == 3
