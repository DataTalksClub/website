"""The Academy's forms, in a browser.

The pages are the synthetic Academy tree published through the real parsers.
Most scenarios route the site's own form endpoints (``/academy/api/``) with
Playwright, to check the exact request body the page sends and the visible
state after it; one posts to the real endpoint and checks the stored row.  No
email leaves the machine (the test mail backend is in memory).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Page, Route, expect

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

#: The forms' endpoints on the site (``academy.api``), as a route pattern.
API = "**/academy/api/**"
API_PREFIX = "/academy/api"
VIEWPORTS = (
    ({"width": 1440, "height": 900}, "desktop"),
    ({"width": 390, "height": 844}, "mobile"),
)
SCREENSHOTS = Path(".tmp/screenshots/academy/browser")


@pytest.fixture
def academy(live_server):
    from academy.tests.content import publish

    publish()
    # The synthetic sessions run 21 to 23 November 2026; pin "now" before them
    # so every session is still offered (an ended one leaves the form).  The
    # live server answers in this process, so the patch reaches it.
    before = datetime(2026, 11, 1, tzinfo=UTC)
    with mock.patch("academy.presentation.timezone.now", return_value=before):
        yield live_server


def backend(page: Page, responses: dict[str, dict]) -> list[dict]:
    """Route the Academy API and record submissions."""

    calls: list[dict] = []

    def handle(route: Route) -> None:
        request = route.request
        path = urlsplit(request.url).path.removeprefix(API_PREFIX)
        if path != "/pageview":
            calls.append(
                {
                    "method": request.method,
                    "path": path,
                    "url": request.url,
                    "body": json.loads(request.post_data) if request.post_data else None,
                }
            )
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(responses.get(path, {"ok": True})),
        )

    page.route(API, handle)
    return calls


def no_overflow(page: Page) -> None:
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= page.viewport_size["width"] + 1


def shot(page: Page, name: str) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"{name}.png", full_page=True)


def test_guide_index_wraps_long_titles_on_mobile(page: Page, live_server) -> None:
    from academy.tests.content import academy_tree, pages_copy, publish

    pages = pages_copy()
    title = "A practical guide to moving from software development to AI engineering in Germany"
    pages["guides-synthetic"][0]["heading"] = title
    publish(academy_tree(pages=pages))
    page.set_viewport_size({"width": 360, "height": 800})
    response = page.goto(f"{live_server.url}/academy/guides/")
    assert response is not None and response.status == 200
    heading = page.get_by_role("heading", name=title)
    expect(heading).to_be_visible()
    assert heading.evaluate(
        """heading => {
          const lineHeight = parseFloat(getComputedStyle(heading).lineHeight);
          return heading.clientHeight > 2 * lineHeight
            && heading.scrollHeight === heading.clientHeight;
        }"""
    )
    no_overflow(page)
    page.set_viewport_size({"width": 1366, "height": 900})
    expect(heading).to_have_css("-webkit-line-clamp", "2")


ACADEMY_PAGES = (
    "/academy/",
    "/academy/agentic-engineering/",
    "/academy/ai-engineering/",
    "/academy/sessions/",
    "/academy/bildungsgutschein/",
    "/academy/faq/",
    "/academy/privacy/",
    "/academy/impressum/",
    "/academy/confirm/",
    "/academy/sessions/materials/?session=1",
)
#: German compounds and the funding line are the long words a narrow phone meets.
LONG_GERMAN_LINE = (
    "FÖRDERUNG PER BILDUNGSGUTSCHEIN (AZAV) IN KÜRZE, AUSSERDEM WEITERBILDUNGSBERATUNG."
)


@pytest.mark.parametrize("width", (320, 360, 390))
def test_no_academy_page_scrolls_sideways_on_a_narrow_phone(
    page: Page, live_server, width: int
) -> None:
    from academy.tests.content import PAGES, academy_tree, pages_copy, publish

    pages = pages_copy()
    pages["bildungsgutschein"][0]["hero"]["funding_line"] = LONG_GERMAN_LINE
    publish(academy_tree(pages=pages))
    assert PAGES["bildungsgutschein"][0]["hero"]["funding_line"] != LONG_GERMAN_LINE
    backend(page, {})
    page.set_viewport_size({"width": width, "height": 800})
    for path in ACADEMY_PAGES:
        response = page.goto(f"{live_server.url}{path}")
        assert response is not None and response.status == 200, path
        width_used = page.evaluate("document.documentElement.scrollWidth")
        assert width_used <= width, f"{path} is {width_used - width}px wider than {width}px"


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_waitlist_signup_and_quick_questions(
    page: Page, academy, viewport: dict[str, int], suffix: str
) -> None:
    page.set_viewport_size(viewport)
    calls = backend(page, {})
    page.goto(f"{academy.url}/academy/?utm_source=synthetic&utm_campaign=test")
    expect(page.get_by_role("heading", level=1)).to_have_text("Synthetic home headline")
    no_overflow(page)
    card = page.locator("#signup-hero")
    card.get_by_label("Synthetic program").select_option("ai-engineering")
    card.get_by_label("Synthetic name").fill("Synthetic Person")
    card.get_by_label("Synthetic email").fill("synthetic@example.invalid")
    card.get_by_role("button", name="Synthetic join").click()
    expect(card.get_by_text("Synthetic payment error.")).to_be_visible()
    assert calls == []
    card.get_by_label("Synthetic payment").select_option("Self-funded")
    card.get_by_role("button", name="Synthetic join").click()
    expect(card.get_by_role("heading", name="Synthetic confirm your email")).to_be_visible()
    assert len(calls) == 1
    body = calls[0]["body"]
    assert calls[0]["path"] == "/signup"
    assert list(body) == [
        "email",
        "name",
        "track",
        "payment_plan",
        "utm_source",
        "utm_campaign",
        "referrer",
        "page",
        "lang",
        "consent_version",
        "website",
    ]
    assert body["email"] == "synthetic@example.invalid"
    assert body["name"] == "Synthetic Person"
    assert body["track"] == "ai-engineering"
    assert body["payment_plan"] == "Self-funded"
    assert body["utm_source"] == "synthetic"
    assert body["page"] == "/"
    assert body["consent_version"] == "2026-11-13.v1"
    assert body["website"] == ""
    survey = card.get_by_role("link", name="Synthetic survey").get_attribute("href")
    assert survey == (
        "https://example.invalid/survey?usp=pp_url&entry.1984241375=A.%20AI%20Engineering"
        "&entry.1840392648=synthetic%40example.invalid"
    )
    chip = card.get_by_role("button", name="Option native")
    chip.click()
    expect(chip).to_have_attribute("aria-pressed", "true")
    assert calls[1]["body"] == {
        "email": "synthetic@example.invalid",
        "track": "ai-engineering",
        "answers": {"german_level": "native"},
    }
    # Campaign parameters follow the reader to the other Academy pages.
    # The program card's name is its one link.
    tracks = page.locator("[data-tracks]")
    link = tracks.get_by_role("link", name="Agentic Engineering", exact=True)
    assert "utm_source=synthetic" in (link.get_attribute("href") or "")
    no_overflow(page)
    shot(page, f"home-signed-up-{suffix}")


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_program_page_failure_then_success(
    page: Page, academy, viewport: dict[str, int], suffix: str
) -> None:
    page.set_viewport_size(viewport)
    calls = backend(page, {"/signup": {"ok": False}})
    page.goto(f"{academy.url}/academy/agentic-engineering/")
    no_overflow(page)
    # The page's one waitlist form, in the closing panel.
    card = page.locator("#signup-hero")
    card.get_by_label("Synthetic payment").select_option("Bildungsgutschein")
    card.get_by_label("Synthetic email").fill("not-an-address")
    card.get_by_role("button", name="Synthetic join").click()
    expect(card.get_by_text("Synthetic email error.")).to_be_visible()
    card.get_by_label("Synthetic email").fill("synthetic@example.invalid")
    card.get_by_role("button", name="Synthetic join").click()
    expect(card.get_by_role("alert").filter(has_text="Synthetic failure")).to_be_visible()
    assert calls[-1]["body"]["track"] == "agentic-engineering"
    assert calls[-1]["body"]["page"] == "/agentic-engineering/"
    page.unroute(API)
    backend(page, {})
    card.get_by_role("button", name="Synthetic join").click()
    expect(card.get_by_role("heading", name="Synthetic confirm your email")).to_be_visible()
    # The confirmation warning shows only now, after submitting.
    expect(card.locator("[data-success] [data-confirm-notice]")).to_be_visible()
    shot(page, f"program-signed-up-{suffix}")


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_session_registration(page: Page, academy, viewport: dict[str, int], suffix: str) -> None:
    """The sessions are ordinary events: each upcoming one links to its event page."""

    from community_base.events.models import Event, EventSeries

    from events.identity import create_event_identity
    from test_support.event_pictures import TEST_EVENT_PICTURE

    series = EventSeries.objects.create(
        name="Synthetic Series", slug="synthetic-series", cadence="none"
    )
    paths = {}
    for number in (1, 2, 3):
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title=f"Synthetic Series #{number}: Session {number}",
            event_type="webinar",
            speakers=[("janedoe", "Jane Doe")],
            description="What the session is about.",
            starts_at=datetime(2030, 1, number, 16, tzinfo=UTC),
        )
        Event.objects.filter(pk=event.pk).update(event_series=series, series_position=number)
        paths[number] = f"/events/{event.public_id}/{event.slug}"
    page.set_viewport_size(viewport)
    calls = backend(page, {})
    page.goto(f"{academy.url}/academy/sessions/?utm_source=synthetic")
    no_overflow(page)
    register = page.locator("#register")
    expect(register.locator("form")).to_have_count(0)
    links = register.get_by_role("link", name="Register for this session")
    expect(links).to_have_count(3)
    for index, number in enumerate((1, 2, 3)):
        expect(links.nth(index)).to_have_attribute("href", paths[number])
    shot(page, f"sessions-register-{suffix}")
    links.first.click()
    page.wait_for_url(f"**{paths[1]}")
    assert calls == []


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_session_materials_from_the_qr_code(
    page: Page, academy, viewport: dict[str, int], suffix: str
) -> None:
    page.set_viewport_size(viewport)
    calls = backend(page, {})
    page.goto(f"{academy.url}/academy/sessions/materials/?session=2&utm_medium=qr")
    no_overflow(page)
    form = page.locator("#register")
    form.get_by_label("Synthetic session email").fill("synthetic@example.invalid")
    form.get_by_label("Option other").check()
    form.get_by_role("button", name="Synthetic send recording").click()
    expect(form.get_by_role("heading", name="Synthetic materials success.")).to_be_visible()
    body = calls[0]["body"]
    assert body["form"] == "qr"
    assert body["session"] == "session-2"
    assert body["status"] == "other"
    assert body["utm_medium"] == "qr"
    assert "sessions" not in body
    shot(page, f"materials-sent-{suffix}")


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_double_opt_in_confirmation(
    page: Page, academy, viewport: dict[str, int], suffix: str
) -> None:
    page.set_viewport_size(viewport)
    calls = backend(
        page,
        {"/confirm": {"ok": True, "state": "confirmed", "back": "/academy/ai-engineering/"}},
    )
    response = page.goto(f"{academy.url}/academy/confirm/?token=synthetic-token")
    assert response is not None
    assert "no-store" in response.headers["cache-control"]
    heading = page.get_by_role("heading", level=1)
    expect(heading).to_have_text("Synthetic confirmed title")
    expect(page.get_by_text("Synthetic confirmed message.")).to_be_visible()
    back = page.get_by_role("link", name="Synthetic back")
    expect(back).to_have_attribute("href", "/academy/ai-engineering/")
    assert [(call["method"], call["path"], call["body"]) for call in calls] == [
        ("POST", "/confirm", {"token": "synthetic-token"})
    ]
    no_overflow(page)
    shot(page, f"confirm-done-{suffix}")
    page.goto(f"{academy.url}/academy/confirm/")
    expect(page.get_by_role("heading", level=1)).to_have_text("Synthetic missing title")
    assert len(calls) == 1


def test_the_qr_form_reaches_the_real_endpoint(page: Page, academy) -> None:
    """The page posts to the signup endpoint, which stores the request."""

    from academy.models import AcademySignup

    page.route("**/academy/api/pageview", lambda route: route.fulfill(json={"ok": True}))
    with page.expect_request_finished(
        lambda request: request.url.endswith("/academy/api/pageview")
    ):
        page.goto(f"{academy.url}/academy/sessions/materials/?session=1")
    form = page.locator("#register")
    form.get_by_label("Synthetic session email").fill("synthetic@example.invalid")
    form.get_by_role("button", name="Synthetic send recording").click()
    expect(form.get_by_role("heading", name="Synthetic materials success.")).to_be_visible()
    row = AcademySignup.objects.get()
    assert (row.kind, row.session, row.confirmed_at) == ("recording", "session-1", None)


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
def test_the_syllabus_form_asks_its_questionnaire(
    page: Page, academy, viewport: dict[str, int], suffix: str
) -> None:
    """Name, address and both questions are required; the real endpoint stores them."""

    from academy.models import AcademySignup

    page.set_viewport_size(viewport)
    page.route("**/academy/api/pageview", lambda route: route.fulfill(json={"ok": True}))
    page.goto(f"{academy.url}/academy/ai-engineering/")
    card = page.locator("#syllabus[data-academy-syllabus]")
    send = card.get_by_role("button", name="Synthetic syllabus button en")
    send.click()
    # Nothing is sent; every missing field says so, and the first one has the focus.
    for error in (
        "Synthetic syllabus name error en.",
        "Synthetic syllabus email error en.",
        "Synthetic syllabus question error programming_experience en.",
        "Synthetic syllabus question error work_situation en.",
    ):
        expect(card.get_by_text(error)).to_be_visible()
    expect(card.get_by_label("Synthetic syllabus name en")).to_be_focused()
    assert not AcademySignup.objects.exists()
    no_overflow(page)
    shot(page, f"syllabus-form-errors-{suffix}")

    card.get_by_label("Synthetic syllabus name en").fill("Synthetic Reader")
    card.get_by_label("Synthetic syllabus email en").fill("synthetic@example.invalid")
    experience = card.get_by_label("Synthetic syllabus question programming_experience en")
    experience.select_option("over-5-years")
    expect(
        card.get_by_text("Synthetic syllabus question error programming_experience en.")
    ).to_be_hidden()
    send.click()
    # One question is still open.
    expect(card.get_by_text("Synthetic syllabus question error work_situation en.")).to_be_visible()
    assert not AcademySignup.objects.exists()
    card.get_by_label("Synthetic syllabus question work_situation en").select_option("between-jobs")
    card.get_by_label("Option de").check()
    send.click()
    expect(card.get_by_text("Synthetic syllabus success en.")).to_be_visible()
    expect(card.locator("[data-success] [data-confirm-notice]")).to_be_visible()
    row = AcademySignup.objects.get()
    assert (row.kind, row.program, row.pdf_lang, row.name) == (
        "syllabus",
        "ai-engineering",
        "de",
        "Synthetic Reader",
    )
    assert row.answers == {
        "programming_experience": "over-5-years",
        "work_situation": "between-jobs",
    }
    assert row.confirmed_at is None
    shot(page, f"syllabus-form-sent-{suffix}")
