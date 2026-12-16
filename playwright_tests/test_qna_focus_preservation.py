from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import Browser, Locator, Page, Response, Route, ViewportSize, expect

from accounts.studio_test_support import make_studio_user
from event_qna import security, services
from event_qna.models import EventQnaSession
from events.identity import create_event_identity
from playwright_tests.test_studio_foundation import authenticated_cookie
from test_support.design_review_data import ensure_checked_event_identity_snapshot
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

EVIDENCE = Path(".tmp/qna-focus-preservation")
VIEWPORTS: tuple[tuple[ViewportSize, str], ...] = (
    ({"width": 1440, "height": 900}, "desktop"),
    ({"width": 390, "height": 844}, "mobile"),
)

Q1 = "How do you choose a retry budget when upstream latency changes throughout the day?"
Q2 = "Which signals distinguish a slow recovery from a stalled recovery?"
Q3 = "Can the replay boundary be moved safely after a schema migration?"
# A page whose first poll hits a transient lock recovers on its next poll;
# give the first list assertion after a load one poll interval of slack.
FIRST_LOAD = 10_000
REMOVED_MESSAGE = "A question was removed from the list."
HOST_PASSCODE = "bounded-focus-42"


@pytest.fixture
def qna_room() -> SimpleNamespace:
    event = ensure_checked_event_identity_snapshot()
    EventQnaSession.objects.create(event=event, state=EventQnaSession.State.OPEN)
    asker, _token = security.new_participant()
    for text, author in ((Q1, "Mina Okafor"), (Q2, "Jon Bell")):
        services.submit_question(event.id, text=text, author_name=author, participant=asker)
    items, _counts, _etag, _session = services.list_questions(event.id)
    ids = [item["question_id"] for item in items]
    return SimpleNamespace(
        event_id=event.id,
        path=f"{services.event_qna_path(event)}/",
        first=ids[0],
        second=ids[1],
    )


def poll_now(page: Page) -> None:
    # The Q&A scripts poll on a timer; the visibilitychange listener runs an
    # immediate poll, which keeps these tests off real-time waits.
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")


def stop_polling(page: Page) -> None:
    # Kill the recurring poll timers before a page goes away: a straggler
    # poll holding the sqlite lock while the live server shuts down leaks
    # into the next test as spurious "database is locked" failures.
    page.evaluate(
        "() => { const top = window.setTimeout(function () {}, 0);"
        " for (let i = 0; i <= top; i++) window.clearTimeout(i); }"
    )
    page.wait_for_timeout(150)


def focused_action(page: Page) -> dict[str, str] | None:
    value: dict[str, str] | None = page.evaluate(
        """() => {
             const el = document.activeElement;
             if (!el || el === document.body) return null;
             const row = el.closest('[data-qna-key]');
             return row
               ? { key: row.getAttribute('data-qna-key'),
                   action: el.getAttribute('data-qna-action') }
               : null;
           }"""
    )
    return value


def focused_is(page: Page, key: str, action: str) -> bool:
    # Identity check: the focused element must be the very node the keyed
    # renderer kept, not a rebuilt lookalike.
    same: bool = page.evaluate(
        """([key, action]) => {
             const button = document.querySelector(
               `[data-qna-key="${key}"] [data-qna-action="${action}"]`);
             return document.activeElement === button;
           }""",
        [key, action],
    )
    return same


def action_button(page: Page, key: str, action: str) -> Locator:
    return page.locator(f'[data-qna-key="{key}"] [data-qna-action="{action}"]')


def row_note(page: Page, key: str) -> Locator:
    return page.locator(f'[data-qna-key="{key}"] .qna-item-note')


def goto_with_retry(page: Page, url: str) -> None:
    # Under load a first request can land in the tail of the previous test's
    # database activity and come back as a transient 500; retry briefly
    # instead of timing out on a missing control.
    response: Response | None = None
    for attempt in range(3):
        response = page.goto(url, wait_until="domcontentloaded")
        if response is not None and response.status == 200:
            return
        page.wait_for_timeout(300 * (attempt + 1))
    assert response is not None and response.status == 200, f"page never loaded cleanly: {url}"


def open_room(browser: Browser, url: str, viewport: ViewportSize | None = None) -> Page:
    if viewport is None:
        context = browser.new_context()
    else:
        context = browser.new_context(viewport=viewport)
    page = context.new_page()
    goto_with_retry(page, url)
    return page


def join_host(
    live_server, browser: Browser, join_url: str, viewport: ViewportSize | None = None
) -> Page:
    page = open_room(browser, f"{live_server.url}{join_url}", viewport)
    page.locator("#passcode").fill(HOST_PASSCODE)
    with page.expect_navigation():
        page.get_by_role("button", name="Continue").click()
    return page


def click_action(page: Page, key: str, action: str) -> None:
    # Wait for the mutation to reach the server so an observer's next poll
    # is guaranteed to see it. A request can land on a transient database
    # lock and come back 500; the page reverts and reports next to the
    # action, so simply try again.
    button = action_button(page, key, action)
    outcome: Response | None = None
    for attempt in range(3):
        with page.expect_response(
            lambda candidate: (
                "/questions/" in candidate.url
                and candidate.request.method in {"POST", "PATCH", "DELETE"}
            )
        ) as captured:
            button.click()
        outcome = captured.value
        if outcome.ok:
            return
        page.wait_for_timeout(300 * (attempt + 1))
    assert outcome is not None and outcome.ok, "the action never reached the server"


def submit_question_from(page: Page, text: str) -> None:
    form_field = page.locator("#qna-text")
    form_field.fill(text)
    outcome: Response | None = None
    for attempt in range(3):
        with page.expect_response(
            lambda candidate: (
                candidate.request.method == "POST"
                and candidate.url.rstrip("/").endswith("questions")
            )
        ) as captured:
            page.get_by_role("button", name="Send").click()
        outcome = captured.value
        if outcome.ok:
            return
        page.wait_for_timeout(300 * (attempt + 1))
    assert outcome is not None and outcome.ok, "the question never reached the server"


@pytest.mark.parametrize(("viewport", "label"), VIEWPORTS)
def test_participant_focus_survives_poll_updates(
    browser: Browser, live_server, qna_room: SimpleNamespace, viewport: ViewportSize, label: str
) -> None:
    page = open_room(browser, f"{live_server.url}{qna_room.path}", viewport)
    context = page.context
    helpers: list[Page] = []
    try:
        expect(page.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)

        first = action_button(page, qna_room.first, "vote")
        first.focus()
        before = {"key": qna_room.first, "action": "vote"}
        assert focused_action(page) == before

        # A different question arrives from another participant.
        other = open_room(browser, f"{live_server.url}{qna_room.path}")
        helpers.append(other)
        submit_question_from(other, Q3)
        expect(other.locator(".qna-item")).to_have_count(3, timeout=FIRST_LOAD)
        poll_now(page)
        expect(page.locator(".qna-item")).to_have_count(3)
        assert focused_action(page) == before
        assert focused_is(page, qna_room.first, "vote")

        # The focused question's score changes underneath it.
        click_action(other, qna_room.first, "vote")
        expect(action_button(other, qna_room.first, "vote")).to_have_attribute(
            "aria-pressed", "true"
        )
        poll_now(page)
        expect(first).to_contain_text("2")
        assert focused_action(page) == before
        assert focused_is(page, qna_room.first, "vote")

        # Sorting reorders the rows; the focused action keeps its place. The
        # sort is driven without moving focus (as an assistive-tech sort
        # change or the old select's programmatic choice did): a pointer or
        # keyboard activation of the switch legitimately lands focus on it.
        page.locator('.qna-sort-option[data-sort="recent"]').evaluate("element => element.click()")
        expect(page.locator(".qna-item").first).to_contain_text(Q3)
        assert focused_action(page) == before
        assert focused_is(page, qna_room.first, "vote")
    finally:
        for helper in helpers:
            stop_polling(helper)
            helper.context.close()
        stop_polling(page)
        context.close()


@pytest.mark.parametrize(("viewport", "label"), VIEWPORTS)
def test_participant_vote_reports_failure_next_to_the_action(
    browser: Browser, live_server, qna_room: SimpleNamespace, viewport: ViewportSize, label: str
) -> None:
    page = open_room(browser, f"{live_server.url}{qna_room.path}", viewport)
    context = page.context
    try:
        expect(page.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)
        first = action_button(page, qna_room.first, "vote")
        first.focus()
        on_action = {"key": qna_room.first, "action": "vote"}

        def reject(route: Route) -> None:
            page.wait_for_timeout(150)
            route.abort("connectionrefused")

        page.route("**/questions/*/vote/", reject)
        page.keyboard.press("Enter")
        expect(first).to_have_attribute("aria-pressed", "false")
        expect(first).to_contain_text("1")
        expect(row_note(page, qna_room.first)).not_to_have_text("")
        assert focused_action(page) == on_action
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=EVIDENCE / f"vote-rejected-{label}.png", full_page=True)

        page.unroute("**/questions/*/vote/")
        click_action(page, qna_room.first, "vote")
        page.wait_for_timeout(200)
        expect(first).to_have_attribute("aria-pressed", "true")
        expect(first).to_contain_text("2")
        expect(row_note(page, qna_room.first)).to_have_text("")
        assert focused_action(page) == on_action
        assert focused_is(page, qna_room.first, "vote")
    finally:
        stop_polling(page)
        context.close()


def test_participant_focus_falls_back_after_a_moderated_removal(
    browser: Browser, live_server, qna_room: SimpleNamespace
) -> None:
    invite = services.create_cohost(
        qna_room.event_id,
        name="focus-host",
        passcode=HOST_PASSCODE,
        actor_ref="review:ux-06",
    )
    page = open_room(browser, f"{live_server.url}{qna_room.path}")
    context = page.context
    helpers: list[Page] = []
    try:
        expect(page.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)
        action_button(page, qna_room.first, "vote").focus()

        host = join_host(live_server, browser, str(invite["join_url"]))
        helpers.append(host)
        expect(host.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)
        click_action(host, qna_room.first, "delete")
        expect(host.locator(".qna-item")).to_have_count(1)
        poll_now(page)
        expect(page.locator(".qna-item")).to_have_count(1)
        assert focused_action(page) == {"key": qna_room.second, "action": "vote"}
        assert focused_is(page, qna_room.second, "vote")
        expect(page.locator("#qna-live")).to_have_text(REMOVED_MESSAGE)

        click_action(host, qna_room.second, "delete")
        expect(host.locator(".qna-item")).to_have_count(0)
        poll_now(page)
        expect(page.locator(".qna-item")).to_have_count(0)
        expect(page.locator("#qna-empty")).to_be_visible()
        assert page.evaluate("document.activeElement.id") == "questions-heading"
    finally:
        for helper in helpers:
            stop_polling(helper)
            helper.context.close()
        stop_polling(page)
        context.close()


@pytest.mark.parametrize(("viewport", "label"), VIEWPORTS)
def test_host_keyboard_moderation_keeps_focus(
    browser: Browser, live_server, qna_room: SimpleNamespace, viewport: ViewportSize, label: str
) -> None:
    invite = services.create_cohost(
        qna_room.event_id,
        name="focus-host",
        passcode=HOST_PASSCODE,
        actor_ref="review:ux-06",
    )
    page = join_host(live_server, browser, str(invite["join_url"]), viewport)
    context = page.context
    helpers: list[Page] = []
    try:
        expect(page.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)
        on_first_status = {"key": qna_room.first, "action": "status"}

        status_first = action_button(page, qna_room.first, "status")
        status_first.focus()
        page.keyboard.press("Enter")
        expect(status_first).to_have_text("Unanswer")
        assert focused_action(page) == on_first_status
        page.keyboard.press("Enter")
        expect(status_first).to_have_text("Answer")
        assert focused_action(page) == on_first_status

        # Another host pins the focused question; the row updates in place.
        host_b = join_host(live_server, browser, str(invite["join_url"]))
        helpers.append(host_b)
        expect(host_b.locator(".qna-item")).to_have_count(2, timeout=FIRST_LOAD)
        click_action(host_b, qna_room.first, "pin")
        expect(action_button(host_b, qna_room.first, "pin")).to_have_text("Unpin")
        poll_now(page)
        expect(page.locator(f'[data-qna-key="{qna_room.first}"].is-pinned')).to_be_visible()
        assert focused_action(page) == on_first_status

        # Own delete removes the row immediately; focus falls back to the
        # first action of the remaining question.
        delete_second = action_button(page, qna_room.second, "delete")
        delete_second.focus()
        page.keyboard.press("Enter")
        expect(page.locator(".qna-item")).to_have_count(1)
        assert focused_action(page) == on_first_status
        expect(page.locator("#qna-live")).to_have_text(REMOVED_MESSAGE)

        # Another host's deletion of the last question lands focus on the
        # documented heading fallback.
        click_action(host_b, qna_room.first, "delete")
        expect(host_b.locator(".qna-item")).to_have_count(0)
        poll_now(page)
        expect(page.locator(".qna-item")).to_have_count(0)
        assert page.evaluate("document.activeElement.id") == "moderation-heading"
        EVIDENCE.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=EVIDENCE / f"host-empty-{label}.png", full_page=True)
    finally:
        for helper in helpers:
            stop_polling(helper)
            helper.context.close()
        stop_polling(page)
        context.close()


def test_presenter_question_flow(browser: Browser, live_server) -> None:
    title = "Data Engineering Zoomcamp 2027 Pre-Course Q&A 1"
    # Realistic pre-course questions, scoped to this test: two are seeded
    # before the pages load and one arrives mid-flow from the participant.
    prework = (
        "How much SQL should I be comfortable with before the pre-course, "
        "and which window functions come up most in the projects?"
    )
    first_project = "What does the first project of the 2027 cohort look like on dbt and BigQuery?"
    workload = "How many hours per week did the 2026 cohort actually spend on the course?"

    event = create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=TEST_EVENT_DESCRIPTION,
        event_type="webinar",
        speakers=[("demo-speaker", "Demo Speaker")],
        title=title,
        source_repository="DataTalksClub/events",
        source_revision="3" * 40,
        source_key="presenter-browser-flow",
    )
    services.transition_session(event.content_id, EventQnaSession.State.OPEN)
    for question in (prework, first_project):
        asker, _token = security.new_participant()
        services.submit_question(event.id, text=question, author_name="", participant=asker)

    root_url = f"{live_server.url}{services.event_qna_path(event)}/"
    evidence = Path(".tmp/qna-presenter")
    evidence.mkdir(parents=True, exist_ok=True)
    with browser.new_context() as moderator, browser.new_context() as attendee:
        host = moderator.new_page()
        operator = make_studio_user(username="demo-presenter", roles=("event_operator",))
        authenticated_cookie(host, live_server, operator)
        goto_with_retry(host, root_url + "host/")
        consent = host.get_by_role("button", name="Keep analytics off")
        if consent.is_visible():
            consent.click()
        operator_actions = host.get_by_role("navigation", name="Q&A management")
        expect(operator_actions.get_by_role("link", name="Studio")).to_be_visible()
        studio_url = operator_actions.get_by_role("link", name="Studio").get_attribute("href")
        present_url = operator_actions.get_by_role("link", name="Present").get_attribute("href")
        assert studio_url and present_url

        participant = attendee.new_page()
        denied = participant.request.get(live_server.url + present_url)
        assert denied.status == 403
        goto_with_retry(participant, root_url)

        studio = moderator.new_page()
        goto_with_retry(studio, live_server.url + studio_url)
        expect(studio.get_by_role("link", name="Present", exact=True)).to_have_attribute(
            "href", present_url
        )
        expect(studio.get_by_text("2 visible · 0 answered", exact=True)).to_be_visible()
        presenter = moderator.new_page()
        for width, height in ((390, 844), (1440, 900), (1920, 1080)):
            viewport: ViewportSize = {"width": width, "height": height}
            for page, name in ((host, "host"), (studio, "studio"), (presenter, "present")):
                page.bring_to_front()
                page.set_viewport_size(viewport)
                if name == "present":
                    goto_with_retry(page, live_server.url + present_url)
                    expect(page.get_by_text(prework, exact=True)).to_be_visible(timeout=FIRST_LOAD)
                    expect(page.get_by_test_id("analytics-preferences-dialog")).to_have_count(0)
                assert page.evaluate(
                    "document.documentElement.scrollWidth <= window.innerWidth + 1"
                )
                page.screenshot(path=evidence / f"{name}-{width}.png", full_page=True)
        stop_polling(host)

        qr = presenter.locator("img#qna-present-rail-qr")
        expect(qr).to_be_visible(timeout=FIRST_LOAD)
        presenter.wait_for_function(
            "() => { const img = document.getElementById('qna-present-rail-qr');"
            " return !!img && img.complete && img.naturalWidth > 0; }",
            timeout=FIRST_LOAD,
        )
        join = presenter.locator("#qna-present-join")
        share_url: str | None = presenter.evaluate(
            "() => { const qna = window.EventQna || {}; const config = qna.config || {};"
            " return config.share_url || (config.settings && config.settings.share_url)"
            " || null; }"
        )
        assert isinstance(share_url, str) and share_url, "presenter config has no share_url"
        displayed_join = join.evaluate("el => el.textContent.replace(/\\s+/g, '')")
        expected_join = share_url.replace("https://", "").replace("http://", "")
        assert displayed_join == expected_join, (
            f"join text {displayed_join!r} does not match share_url {expected_join!r}"
        )

        participant.bring_to_front()
        submit_question_from(participant, workload)
        presenter.bring_to_front()
        poll_now(presenter)
        arrived = presenter.locator(".qna-present-item").filter(has_text=workload)
        expect(arrived).to_be_visible(timeout=FIRST_LOAD)
        pin_button = arrived.locator("button[name=pin]")
        expect(pin_button).to_have_attribute("aria-pressed", "false")
        pin_button.click()
        expect(pin_button).to_have_attribute("aria-pressed", "true")
        expect(presenter.locator(".qna-present-item").first).to_contain_text(workload)
        row_font_size = arrived.locator(".qna-question-text").evaluate(
            "el => parseFloat(getComputedStyle(el).fontSize)"
        )
        presenter.locator("#qna-present-spot").click()
        stage_text = presenter.locator("#qna-present-stage #qna-present-text")
        expect(stage_text).to_have_text(workload)
        spotlight_font_size = stage_text.evaluate("el => parseFloat(getComputedStyle(el).fontSize)")
        assert spotlight_font_size == row_font_size, (
            f"spotlight font {spotlight_font_size} not equal to row font {row_font_size}"
        )
        presenter.screenshot(path=evidence / "spotlight-1920.png", full_page=True)
        presenter.locator("#qna-present-spot").click()
        expect(presenter.locator("#qna-present-stage")).to_be_hidden()
        expect(arrived).to_be_visible()
        answered_button = arrived.locator("button[name=answered]")
        answered_button.click()
        expect(arrived).to_have_count(0)
        undo_button = presenter.locator("#qna-present-undo")
        expect(undo_button).to_be_enabled()
        undo_button.click()
        expect(arrived).to_be_visible()
        fullscreen = presenter.locator("#qna-present-full")
        expect(fullscreen).to_be_visible()
        if presenter.evaluate(
            "() => !!(document.documentElement.requestFullscreen && document.fullscreenEnabled)"
        ):
            fullscreen.click()
            presenter.wait_for_function(
                "() => document.fullscreenElement !== null", timeout=FIRST_LOAD
            )
            expect(fullscreen).to_have_attribute("aria-pressed", "true")
            presenter.screenshot(path=evidence / "present-fullscreen-1920.png")
            fullscreen.click()
            presenter.wait_for_function(
                "() => document.fullscreenElement === null", timeout=FIRST_LOAD
            )
            expect(fullscreen).to_have_attribute("aria-pressed", "false")
        else:
            expect(fullscreen).to_be_disabled()
        stop_polling(presenter)
        stop_polling(participant)
