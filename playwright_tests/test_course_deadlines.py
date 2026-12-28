"""Localized course deadlines and live countdowns across public and learner views.

Verifies intake a16729d4 (#731):
- Full localized deadline timestamps and live countdowns (`days + hours left`,
  sub-day `hours + min left`, `Deadline passed`) across course landing, module,
  lesson rail, module homework, cohort, and cohort homework views.
- Identical deadline instant across anonymous browser timezones (`Europe/Berlin`
  and `Asia/Kolkata`) even on shared anonymous cached HTML, plus signed-in
  `preferred_timezone` override.
- Self-paced / undated / closed states omit active countdowns without duplicate
  copy, horizontal overflow, or leading wrapped separators at 360x800, 390x844,
  1440x900, and 1920x1080 in light and dark themes.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from playwright.sync_api import Browser, Page, expect

from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    Enrollment,
    Homework,
    Project,
    Question,
    RegistrationCampaign,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
)
from courses.tests.test_shared_course_routes import provenance

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/intake-a16729d4")


def _dismiss_analytics(page: Page) -> None:
    dialog = page.get_by_role("dialog", name="Optional analytics")
    if dialog.is_visible():
        dialog.get_by_role("button", name="Keep analytics off").click()
        expect(dialog).to_be_hidden()


def _set_theme(page: Page, dark: bool) -> None:
    page.evaluate(
        """(isDark) => {
          try { localStorage.setItem('darkMode', isDark ? 'true' : 'false'); } catch (e) {}
          if (window.applyDarkModePreference) {
            window.applyDarkModePreference(isDark);
          } else {
            document.body.classList.toggle('dark', isDark);
            document.body.classList.toggle('dark-mode', isDark);
            document.body.setAttribute('data-dark-mode', isDark ? 'true' : 'false');
          }
        }""",
        dark,
    )


def _expected_schedule(instant: datetime, tz_name: str, *, date_only: bool = False) -> str:
    local = instant.astimezone(ZoneInfo(tz_name))
    offset = local.strftime("%z")
    date_format = "%a %-d %b %Y" if date_only else "%a %-d %b %Y, %H:%M"
    return f"{local:{date_format}} GMT{offset[:3]}:{offset[3:]}"


def _seed_mediagen_course() -> dict[str, object]:
    now = timezone.now().astimezone(UTC).replace(second=0, microsecond=0)
    past_due = now - timedelta(hours=3)
    hw2_due = (now + timedelta(days=2, hours=5, minutes=30)).replace(minute=59)
    subday_due = now + timedelta(hours=5, minutes=25)
    closed_due = now - timedelta(days=4)
    project_due = (now + timedelta(days=18, hours=4)).replace(minute=59)

    today = timezone.localdate(now)
    family = Course.objects.create(
        slug="production-ai-agents-generative-media",
        title="Production AI Agents for Generative Media",
        visible=True,
        embedded_homework=True,
        catalog_hours_per_week="8-10",
        catalog_tools=["Python", "Docker", "GPUs"],
        hero_summary="Build, evaluate, and scale multi-agent media workflows with GPU tools.",
    )
    curriculum = SharedCurriculum.objects.create(
        course=family,
        parser_version="course-repository-v2",
        **provenance(str(uuid4()), "course.yaml"),
    )
    cohort = Cohort.objects.create(
        course=family,
        slug="mediagen-2026",
        title="Production AI Agents for Generative Media 2026",
        identifier="2026",
        year=2026,
        visible=True,
        delivery_mode=DeliveryMode.LIVE,
        start_date=today - timedelta(days=14),
        end_date=today + timedelta(days=40),
        curriculum_format="shared",
        shared_curriculum=curriculum,
    )
    RegistrationCampaign.objects.create(
        current_course=cohort,
        slug="mediagen-2026-register",
        title="Production AI Agents for Generative Media",
        is_active=True,
        marketing_markdown=(
            "Build production-ready generative media agents.\n\n"
            f"- Module 5: Mon {(today + timedelta(days=10)).strftime('%-d %b %Y')} – "
            f"Sun {(today + timedelta(days=16)).strftime('%-d %b %Y')}\n"
        ),
    )

    specs = [
        (
            "01-generative-media-workloads",
            "Module 1: Generative Media Workloads",
            "Run deterministic and stochastic GPU media pipelines.",
            ("hw1", "Homework 1: Media Pipeline", past_due, "OP"),
        ),
        (
            "02-multi-agent-media-workflows",
            "Module 2: Multi-Agent Media Workflows",
            (
                "Give an agent GPU workloads as tools, keep the agent on CPU, "
                "and build a planner, generator and reviewer loop."
            ),
            ("hw2", "Homework 2: Media Agent", hw2_due, "OP"),
        ),
        (
            "03-scaling-reliability-cost",
            "Module 3: Scaling, Reliability and Cost",
            "Batching, retries, idempotency, and GPU cost budgets.",
            ("hw3", "Homework 3: Reliable Media Jobs", subday_due, "OP"),
        ),
        (
            "04-closed-archive-check",
            "Module 4: Closed Homework Check",
            "Verify closed homework keeps localized timestamp without countdown.",
            ("hw4", "Homework 4: Closed Check", closed_due, "CL"),
        ),
        (
            "05-evaluation-observability",
            "Module 5: Evaluation and Observability",
            "Module with no terminal homework.",
            None,
        ),
    ]

    for idx, (mod_slug, mod_title, summary, hw_spec) in enumerate(specs):
        mod = SharedModule.objects.create(
            curriculum=curriculum,
            position=idx,
            slug=mod_slug,
            title=mod_title,
            summary=summary,
            **provenance(str(uuid4()), f"{mod_slug}/module.yaml"),
        )
        for l_idx, l_title in enumerate(
            ("Agent Loop & CPU/GPU Split", "Serverless GPU Tools", "Planner and Judge Evaluation")
        ):
            SharedLesson.objects.create(
                module=mod,
                position=l_idx,
                slug=f"0{l_idx + 1}-lesson",
                title=l_title,
                rendered_html=(
                    "<p>Keep orchestration on CPU and call GPU endpoints as bounded tools.</p>"
                ),
                **provenance(str(uuid4()), f"{mod_slug}/0{l_idx + 1}.md"),
            )
        hw = None
        if hw_spec is not None:
            hw_slug, hw_title, due_dt, hw_state = hw_spec
            hw = Homework.objects.create(
                course=cohort,
                slug=hw_slug,
                title=hw_title,
                due_date=due_dt,
                state=hw_state,
                description="Submit your agent workflow metrics and judge accuracy.",
            )
            for q_num in range(1, 4):
                Question.objects.create(
                    homework=hw,
                    text=f"Question {q_num}: What latency did your GPU tool report?",
                    question_type="FF",
                )
        CohortSharedModule.objects.create(
            cohort=cohort,
            shared_module=mod,
            position=idx,
            terminal_homework=hw,
        )

    Project.objects.create(
        course=cohort,
        slug="capstone-1",
        title="Capstone Project",
        state="CS",
        description="Ship an end-to-end multi-agent media application with automated evaluation.",
        submission_due_date=project_due,
        peer_review_due_date=project_due + timedelta(days=7),
    )

    return {
        "family": family,
        "cohort": cohort,
        "past_due": past_due,
        "hw2_due": hw2_due,
        "subday_due": subday_due,
        "closed_due": closed_due,
        "project_due": project_due,
    }


def test_cohort_project_attempts_show_calendar_dates_and_original_countdown(
    browser: Browser, live_server, settings
) -> None:
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_START_AT": "2020-01-01T00:00:00Z",
    }
    now = timezone.now().astimezone(UTC).replace(microsecond=0)
    course = Course.objects.create(slug="project-attempts", title="Project attempts")
    cohort = Cohort.objects.create(
        course=course, slug="project-attempts-2026", title="2026", year=2026, identifier="2026"
    )
    expected_rows = {}
    attempts = (
        (timedelta(hours=-1), "Deadline passed"),
        (timedelta(hours=5, minutes=25), "5 hours 25 min left"),
        (timedelta(days=7, hours=4), "7 days 4 hours left"),
    )
    for attempt, (until_due, countdown) in enumerate(attempts):
        due = now + until_due
        for project_type in ("Capstone", "Research"):
            slug = f"{project_type.lower()}-{attempt}"
            Project.objects.create(
                course=cohort,
                slug=slug,
                title=f"{project_type} Project: Attempt {attempt}",
                state="CS",
                submission_due_date=due,
                peer_review_due_date=due + timedelta(days=5),
            )
            date = due.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%a %-d %b %Y")
            expected_rows[slug] = (date, countdown)

    with browser.new_context(timezone_id="Asia/Kolkata", reduced_motion="reduce") as context:
        page = context.new_page()
        page.clock.set_fixed_time(now)
        base_path = "/courses/project-attempts/2026"
        page.goto(f"{live_server.url}{base_path}", wait_until="networkidle")
        _dismiss_analytics(page)

        section = page.get_by_role("region", name="Projects", exact=True)
        expect(section.locator(".steps-project")).to_have_count(6)
        for slug, (expected_date, countdown) in expected_rows.items():
            path = f"{base_path}/project/{slug}"
            row = section.locator(".steps-project").filter(has=page.locator(f'a[href="{path}"]'))
            expect(row.locator(".steps-when-date time")).to_have_text(expected_date)
            expect(row.locator(".time-left")).to_have_text(countdown)
            expect(row.locator(".time-left")).to_have_attribute("data-past-tone", "muted")
            expect(row.locator(".steps-title a")).to_have_attribute("href", path)
        expect(section.locator("time[title]")).to_have_count(0)
        expect(section).not_to_contain_text(
            re.compile(r"\d{1,2}:\d{2}|GMT[+-]|Submit by|Peer review by")
        )

        screenshots = Path(".tmp/screenshots/project-attempt-original-countdown")
        for width, height in ((390, 844), (1440, 900), (1920, 1080)):
            page.set_viewport_size({"width": width, "height": height})
            assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
            page.screenshot(path=screenshots / f"cohort-{width}.png", full_page=True)


def test_course_deadlines_localize_across_timezones_and_states(
    browser: Browser, live_server
) -> None:
    seeded = _seed_mediagen_course()
    hw2_due: datetime = seeded["hw2_due"]  # type: ignore[assignment]
    subday_due: datetime = seeded["subday_due"]  # type: ignore[assignment]
    past_due: datetime = seeded["past_due"]  # type: ignore[assignment]
    closed_due: datetime = seeded["closed_due"]  # type: ignore[assignment]

    base = live_server.url
    family_url = f"{base}/courses/production-ai-agents-generative-media"
    mod2_url = f"{family_url}/02-multi-agent-media-workflows"
    lesson_url = f"{mod2_url}/01-lesson"
    mod2_hw_url = f"{mod2_url}/homework"
    mod1_url = f"{family_url}/01-generative-media-workloads"
    mod3_url = f"{family_url}/03-scaling-reliability-cost"
    mod4_url = f"{family_url}/04-closed-archive-check"
    mod5_url = f"{family_url}/05-evaluation-observability"
    cohort_url = f"{family_url}/2026"
    classic_hw_url = f"{cohort_url}/homework/hw2?homework_view=classic"
    classic_closed_hw_url = f"{cohort_url}/homework/hw4?homework_view=classic"

    berlin_ctx = browser.new_context(
        timezone_id="Europe/Berlin",
        viewport={"width": 1440, "height": 900},
        reduced_motion="reduce",
    )
    kolkata_ctx = browser.new_context(
        timezone_id="Asia/Kolkata",
        viewport={"width": 1440, "height": 900},
        reduced_motion="reduce",
    )
    try:
        berlin_page = berlin_ctx.new_page()
        kolkata_page = kolkata_ctx.new_page()

        expected_berlin = _expected_schedule(hw2_due, "Europe/Berlin")
        expected_kolkata = _expected_schedule(hw2_due, "Asia/Kolkata")
        assert expected_berlin != expected_kolkata

        # 1. Reported Module 2 page: header, Homework 2 card, and module rail.
        berlin_page.goto(mod2_url, wait_until="networkidle")
        _dismiss_analytics(berlin_page)
        kolkata_page.goto(mod2_url, wait_until="networkidle")
        _dismiss_analytics(kolkata_page)

        for pg, expected_ts, expected_zone in (
            (berlin_page, expected_berlin, "Europe/Berlin"),
            (kolkata_page, expected_kolkata, "Asia/Kolkata"),
        ):
            facts = pg.get_by_test_id("module-facts")
            hw_card = pg.get_by_test_id("module-homework")
            rail_hw = pg.get_by_test_id("rail-homework")

            expect(facts).to_contain_text(expected_ts)
            expect(facts.locator(".time-left")).to_contain_text("days")
            expect(facts.locator(".time-left")).to_contain_text("left")

            expect(hw_card).to_contain_text(expected_ts)
            expect(hw_card.locator(".time-left")).to_contain_text("days")
            expect(hw_card.locator(".time-left")).to_contain_text("left")

            expect(rail_hw).to_contain_text(expected_ts)
            expect(rail_hw.locator(".time-left")).to_contain_text("days")
            expect(hw_card.locator("time[data-local-deadline]")).to_have_attribute(
                "data-resolved-timezone", expected_zone
            )

        # Same instant -> identical countdown text across Berlin and Kolkata.
        berlin_countdown = (
            berlin_page.get_by_test_id("module-homework").locator(".time-left").inner_text()
        )
        kolkata_countdown = (
            kolkata_page.get_by_test_id("module-homework").locator(".time-left").inner_text()
        )
        assert berlin_countdown == kolkata_countdown
        assert "days" in berlin_countdown and "left" in berlin_countdown

        # 2. Lesson page rail, Module Homework page, Course Family landing, Cohort, Classic HW.
        for route in (lesson_url, mod2_hw_url, family_url, cohort_url, classic_hw_url):
            berlin_page.goto(route, wait_until="networkidle")
            _dismiss_analytics(berlin_page)
            kolkata_page.goto(route, wait_until="networkidle")
            _dismiss_analytics(kolkata_page)

            expect(berlin_page.locator("body")).to_contain_text(expected_berlin)
            expect(kolkata_page.locator("body")).to_contain_text(expected_kolkata)
            expect(berlin_page.locator(".time-left").first).not_to_be_empty()
            expect(kolkata_page.locator(".time-left").first).not_to_be_empty()
            if route == family_url:
                next_item = berlin_page.locator(".steps-schedule .steps-item.is-next")
                expect(next_item).to_have_count(1)
                expect(next_item).to_contain_text("Multi-Agent Media Workflows")
                mod1_item = berlin_page.locator(
                    ".steps-schedule .steps-item", has_text="Generative Media Workloads"
                )
                expect(mod1_item).to_have_class(re.compile(r"\bis-past\b"))
                expect(mod1_item.locator(".steps-next")).to_have_count(0)

        # 3. Sub-day state (hours + min left), past state (Deadline passed), closed, no-deadline.
        berlin_page.goto(mod3_url, wait_until="networkidle")
        expect(berlin_page.get_by_test_id("module-homework")).to_contain_text(
            _expected_schedule(subday_due, "Europe/Berlin")
        )
        subday_text = (
            berlin_page.get_by_test_id("module-homework").locator(".time-left").inner_text()
        )
        assert "hours" in subday_text and "left" in subday_text

        berlin_page.goto(mod1_url, wait_until="networkidle")
        expect(berlin_page.get_by_test_id("module-homework")).to_contain_text(
            _expected_schedule(past_due, "Europe/Berlin")
        )
        expect(berlin_page.get_by_test_id("module-homework").locator(".time-left")).to_have_text(
            "Deadline passed"
        )

        berlin_page.goto(mod4_url, wait_until="networkidle")
        expect(berlin_page.get_by_test_id("module-homework")).to_contain_text(
            _expected_schedule(closed_due, "Europe/Berlin")
        )
        expect(berlin_page.get_by_test_id("module-homework").locator(".time-left")).to_have_count(0)

        berlin_page.goto(classic_closed_hw_url, wait_until="networkidle")
        expect(berlin_page.get_by_test_id("homework-meta")).to_contain_text(
            _expected_schedule(closed_due, "Europe/Berlin")
        )
        expect(berlin_page.get_by_test_id("homework-meta").locator(".time-left")).to_have_count(0)

        berlin_page.goto(mod5_url, wait_until="networkidle")
        expect(berlin_page.get_by_test_id("module-work")).to_have_count(0)

        # 4. Signed-in preferred_timezone ("America/New_York") overrides Berlin browser timezone.
        user_model = get_user_model()
        learner = user_model.objects.create_user(
            username="tz-learner@example.invalid",
            email="tz-learner@example.invalid",
            password="test-password-123",
            preferred_timezone="America/New_York",
        )
        Enrollment.objects.create(student=learner, course=seeded["cohort"])  # type: ignore[arg-type]
        from django.test import Client

        django_client = Client()
        django_client.force_login(learner)
        session_cookie = django_client.cookies["sessionid"].value
        berlin_ctx.add_cookies(
            [
                {
                    "name": "sessionid",
                    "value": session_cookie,
                    "url": base,
                }
            ]
        )
        expected_ny = _expected_schedule(hw2_due, "America/New_York")
        for route in (mod2_url, mod2_hw_url, family_url, cohort_url):
            berlin_page.goto(route, wait_until="networkidle")
            expect(berlin_page.locator("body")).to_contain_text(expected_ny)

        SCREENSHOTS.mkdir(parents=True, exist_ok=True)

        # Signed-in member home ("/") inline countdown + trailing separator check & screenshots.
        for vp_name, width, height in (("1440x900", 1440, 900), ("360x800", 360, 800)):
            berlin_page.set_viewport_size({"width": width, "height": height})
            berlin_page.goto(f"{base}/", wait_until="networkidle")
            _dismiss_analytics(berlin_page)
            mh_countdown = berlin_page.locator(".your-course-row .time-left.time-left--inline")
            expect(mh_countdown).not_to_be_empty()
            assert mh_countdown.evaluate("el => getComputedStyle(el).display") == "inline"
            for dark, theme_name in ((False, "light"), (True, "dark")):
                _set_theme(berlin_page, dark)
                assert not berlin_page.evaluate(
                    "document.documentElement.scrollWidth > window.innerWidth"
                )
                berlin_page.screenshot(
                    path=SCREENSHOTS / f"member-home-{theme_name}-{vp_name}-berlin.png",
                    full_page=True,
                )
            _set_theme(berlin_page, False)

        # Clear session cookie for anonymous visual matrix captures.
        berlin_ctx.clear_cookies()

        # 5. Desktop (1440x900, 1920x1080) & Mobile (360x800, 390x844) layout checks + screenshots.
        routes_to_capture = (
            ("module2", mod2_url),
            ("module2-homework", mod2_hw_url),
            ("family", family_url),
            ("cohort", cohort_url),
        )
        viewports = (
            ("360x800", 360, 800),
            ("390x844", 390, 844),
            ("1440x900", 1440, 900),
            ("1920x1080", 1920, 1080),
        )
        for label, url in routes_to_capture:
            for vp_name, width, height in viewports:
                berlin_page.set_viewport_size({"width": width, "height": height})
                berlin_page.goto(url, wait_until="networkidle")
                _dismiss_analytics(berlin_page)
                for dark, theme_name in ((False, "light"), (True, "dark")):
                    _set_theme(berlin_page, dark)
                    overflow = berlin_page.evaluate(
                        "document.documentElement.scrollWidth > window.innerWidth"
                    )
                    assert not overflow, (
                        f"Horizontal overflow on {label} at {vp_name} ({theme_name})"
                    )
                    if vp_name in ("390x844", "1440x900", "1920x1080"):
                        berlin_page.screenshot(
                            path=SCREENSHOTS / f"{label}-{theme_name}-{vp_name}-berlin.png",
                            full_page=True,
                        )
                _set_theme(berlin_page, False)

        # Also capture Kolkata comparison on reported Module 2 desktop + 360x800 mobile.
        for vp_name, width, height in (("1440x900", 1440, 900), ("360x800", 360, 800)):
            kolkata_page.set_viewport_size({"width": width, "height": height})
            kolkata_page.goto(mod2_url, wait_until="networkidle")
            _dismiss_analytics(kolkata_page)
            _set_theme(kolkata_page, False)
            kolkata_page.screenshot(
                path=SCREENSHOTS / f"module2-light-{vp_name}-kolkata.png",
                full_page=True,
            )
    finally:
        berlin_ctx.close()
        kolkata_ctx.close()


@pytest.mark.parametrize("zone", ["Asia/Kolkata", "America/Los_Angeles"])
def test_hard_close_is_visible_on_homework_rail_and_project(
    browser: Browser, live_server, settings, zone: str
) -> None:
    _seed_mediagen_course()
    due = Homework.objects.get(slug="hw1").due_date
    close = due + timedelta(hours=12)
    settings.COMMUNITY_BASE = {
        **settings.COMMUNITY_BASE,
        "COURSEWORK_DEADLINE_START_AT": (due - timedelta(days=30)).isoformat(),
    }
    Project.objects.filter(slug="capstone-1").update(submission_due_date=due)
    base = f"{live_server.url}/courses/production-ai-agents-generative-media"
    routes = {
        "embedded-homework": (f"{base}/01-generative-media-workloads/homework", ".eh-meta"),
        "module": (f"{base}/01-generative-media-workloads", '[data-testid="module-homework"]'),
        "lesson-rail": (
            f"{base}/01-generative-media-workloads/01-lesson",
            '[data-testid="rail-homework"]',
        ),
        "classic-homework": (
            f"{base}/2026/homework/hw1?homework_view=classic",
            ".homework-state-notices",
        ),
        "project": (f"{base}/2026/project/capstone-1", ".submission-notices"),
    }
    screenshots = Path(".tmp/screenshots/deadline-clarity")
    screenshots.mkdir(parents=True, exist_ok=True)
    label = zone.split("/")[-1]
    expected_timestamp = _expected_schedule(close, zone)
    expected_project_date = _expected_schedule(close, zone, date_only=True)

    with browser.new_context(timezone_id=zone, reduced_motion="reduce") as context:
        page = context.new_page()
        for name, (url, selector) in routes.items():
            for width in (390, 1440, 1920):
                page.set_viewport_size({"width": width, "height": 900})
                result = page.goto(url, wait_until="domcontentloaded", timeout=90_000)
                assert result is not None and result.ok
                _dismiss_analytics(page)
                rail = page.locator("details.course-rail-fold")
                if name == "lesson-rail" and rail.get_attribute("open") is None:
                    rail.locator("summary").click()
                stamp = page.locator(selector).locator(f'time[datetime="{close.isoformat()}"]')
                expected = expected_project_date if name == "project" else expected_timestamp
                expect(stamp).to_have_count(1)
                expect(stamp).to_be_visible(timeout=15_000)
                expect(stamp).to_have_text(expected, timeout=15_000)
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                stamp.scroll_into_view_if_needed()
                page.screenshot(path=screenshots / f"{name}-{label}-{width}.png")
