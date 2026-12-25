from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from django.conf import settings
from django.test import Client, override_settings
from playwright.sync_api import Page, expect

from accounts.studio_sessions import SESSION_REFERENCE_KEY, revoke_staff_session
from accounts.studio_test_support import make_studio_user
from core.models import AuditEvent

pytestmark = [
    pytest.mark.smoke,
    pytest.mark.django_db(transaction=True),
    pytest.mark.usefixtures("_studio_fixture_settings"),
]

VIEWPORTS = ({"width": 1280, "height": 720}, {"width": 390, "height": 844})


@pytest.fixture
def _studio_fixture_settings():
    with override_settings(
        NOINDEX=False,
        STUDIO_AUDIT_REDACTION_CANARIES=("browser-seeded-canary-86",),
    ):
        yield


def authenticated_cookie(page: Page, live_server, user) -> tuple[Client, uuid.UUID]:
    client = Client()
    client.force_login(user)
    session_id = uuid.UUID(client.session[SESSION_REFERENCE_KEY])
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    return client, session_id


def screenshot_path(name: str, viewport: dict[str, int]) -> Path:
    directory = Path(".tmp/screenshots/issue-86")
    directory.mkdir(parents=True, exist_ok=True)
    device = "desktop" if viewport["width"] > 600 else "mobile"
    return directory / f"{name}-{device}.png"


def assert_private_response(response) -> None:
    assert response.headers["x-robots-tag"] == "noindex, nofollow"
    cache = {part.strip().lower() for part in response.headers["cache-control"].split(",")}
    assert {"private", "no-store"}.issubset(cache)


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_capability_filtered_navigation_and_empty_state(
    page: Page,
    live_server,
    viewport: dict[str, int],
) -> None:
    page.set_viewport_size(viewport)
    content_operator = make_studio_user(
        username=f"content-{viewport['width']}",
        roles=("content_operator",),
    )
    authenticated_cookie(page, live_server, content_operator)
    content_home = page.goto(f"{live_server.url}/studio")
    assert content_home is not None
    assert content_home.status == 200
    assert_private_response(content_home)
    expect(page.get_by_role("heading", name="Studio", exact=True)).to_be_visible()
    expect(page.get_by_role("link", name="Site settings")).to_be_visible()
    expect(
        page.get_by_text("Your account has no Studio sections. Ask a site admin for access.")
    ).to_have_count(0)
    expect(page.get_by_role("link", name="Audit")).to_have_count(0)
    page.screenshot(path=screenshot_path("empty-sections", viewport), full_page=True)

    page.context.clear_cookies()
    auditor = make_studio_user(
        username=f"auditor-{viewport['width']}",
        roles=("content_operator", "auditor"),
    )
    authenticated_cookie(page, live_server, auditor)
    auditor_home = page.goto(f"{live_server.url}/studio")
    assert auditor_home is not None
    assert auditor_home.status == 200
    expect(page.get_by_role("link", name="Audit")).to_be_visible()
    expect(page.get_by_role("link", name="Site settings")).to_be_visible()
    expect(
        page.get_by_text("Your account has no Studio sections. Ask a site admin for access.")
    ).to_have_count(0)
    page.get_by_role("link", name="Audit").focus()
    assert page.get_by_role("link", name="Audit").evaluate(
        "element => getComputedStyle(element).outlineStyle !== 'none'"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.evaluate("window.scrollTo(0, 0)")
    page.screenshot(path=screenshot_path("composed-navigation", viewport), full_page=True)


@pytest.mark.parametrize("viewport", VIEWPORTS)
def test_audit_filter_detail_redaction_and_layout(
    page: Page,
    live_server,
    viewport: dict[str, int],
) -> None:
    page.set_viewport_size(viewport)
    auditor = make_studio_user(
        username=f"audit-browser-{viewport['width']}",
        roles=("auditor",),
    )
    authenticated_cookie(page, live_server, auditor)
    event = AuditEvent.objects.create(
        actor_ref="person@example.test",
        action="browser.audit.fixture",
        target_type="fixture.browser",
        target_label="https://admin.example.test/manage/token",
        outcome=AuditEvent.Outcome.DENIED,
        request_id="browser-request-86",
        correlation_id="browser-correlation-86",
        changes={"authorization": "Bearer browser-token-86"},
        metadata={"summary": "visible browser fixture", "note": "browser-seeded-canary-86"},
    )

    audit = page.goto(f"{live_server.url}/studio/audit")
    assert audit is not None
    assert audit.status == 200
    assert_private_response(audit)
    expect(page.get_by_role("heading", name="Audit events")).to_be_visible()
    expect(page.get_by_role("main")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.get_by_label("Action").fill("browser.audit.fixture")
    page.get_by_role("button", name="Apply filters").click()
    expect(page.get_by_role("link", name="browser.audit.fixture")).to_be_visible()
    page.get_by_role("link", name="browser.audit.fixture").focus()
    assert page.get_by_role("link", name="browser.audit.fixture").evaluate(
        "element => getComputedStyle(element).outlineStyle !== 'none'"
    )
    page.screenshot(path=screenshot_path("audit-list", viewport), full_page=True)

    page.get_by_role("link", name="browser.audit.fixture").click()
    expect(page.get_by_role("heading", name="Audit event", exact=True)).to_be_visible()
    # The immutability note by its full text: the design system studio page head
    # also stamps "Studio · Immutable · Read only" above the record.
    expect(page.get_by_text("Immutable record", exact=True)).to_be_visible()
    expect(page.get_by_text("visible browser fixture", exact=False)).to_be_visible()
    html = page.content()
    for protected in (
        "person@example.test",
        "https://admin.example.test/manage/token",
        "browser-token-86",
        "browser-seeded-canary-86",
    ):
        assert protected not in html
    assert str(event.id) not in page.url or page.url.endswith(f"/{event.id}")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")
    page.screenshot(path=screenshot_path("audit-detail", viewport), full_page=True)


def test_revocation_prevents_back_cache_and_reload(page: Page, live_server) -> None:
    auditor = make_studio_user(username="revoked-browser", roles=("auditor",))
    _client, session_id = authenticated_cookie(page, live_server, auditor)
    timezone_url = f"{live_server.url}/accounts/settings/timezone/"
    timezone_posts = []

    def record_timezone_post(request) -> None:
        if request.url == timezone_url and request.method == "POST":
            timezone_posts.append(request)

    page.on("request", record_timezone_post)
    # The passive preference POST is awaited on this first studio load: the
    # design system studio shell runs the same shared footer scripts as the public
    # shell, so a signed-in page without a stored preference posts it here
    # already, and the later homepage visit renders the stored preference
    # instead of posting a second time.
    with page.expect_response(
        lambda response: response.url == timezone_url and response.request.method == "POST",
        timeout=60_000,
    ) as timezone_response_info:
        loaded = page.goto(f"{live_server.url}/studio/audit")
    assert loaded is not None and loaded.status == 200
    expect(page.get_by_role("heading", name="Audit events")).to_be_visible()

    home = page.goto(f"{live_server.url}/", wait_until="domcontentloaded", timeout=60_000)
    assert home is not None and home.status == 200
    timezone_response = timezone_response_info.value
    assert timezone_response.status == 200
    assert timezone_response.json()["timezone"] == "UTC"
    auditor.refresh_from_db()
    assert auditor.preferred_timezone == "UTC"

    revoke_staff_session(session_id, user=auditor)
    back = page.go_back()
    assert back is not None
    assert back.status == 403
    assert_private_response(back)
    expect(page.get_by_role("heading", name="Your Studio session ended")).to_be_visible()
    expect(page.get_by_role("button", name="Sign in again")).to_be_visible()

    reloaded = page.reload()
    assert reloaded is not None
    assert reloaded.status == 403
    assert_private_response(reloaded)
    expect(page.get_by_role("heading", name="Your Studio session ended")).to_be_visible()
    expect(page.get_by_role("button", name="Sign in again")).to_be_visible()
    assert len(timezone_posts) == 1
