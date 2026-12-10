"""The module rail on a shared module page, in a browser.

What only a browser can answer: that the rail stands beside the syllabus on a
desktop with no fold control and lists this module only, and that a phone and
a tablet get a collapsed "Module contents" fold above the content.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from courses.models import Course, SharedCurriculum, SharedLesson, SharedModule

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

SHA = "a" * 40
SCREENSHOTS = Path(".tmp/screenshots/course-rail-collapse")
FIRST_DISPLAY_PROBE = """
window.__railFirstDisplay = 'not-inserted';
var observer = new MutationObserver(function (records, self) {
  var rail = document.getElementById('module-rail');
  if (rail) {
    window.__railFirstDisplay = getComputedStyle(rail).display;
    self.disconnect();
  }
});
observer.observe(document, {childList: true, subtree: true});
"""


def _shot(page: Page, name: str) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / name, full_page=True)


def _settle_analytics_preferences(page: Page) -> None:
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
        expect(preferences).to_be_hidden()


def _provenance(content_id: str, path: str) -> dict[str, str]:
    return {
        "source_content_id": content_id,
        "source_path": path,
        "source_commit_sha": SHA,
        "source_checksum": "b" * 64,
    }


def _course(lessons_in_first: int) -> str:
    course = Course.objects.create(slug="rail-zoomcamp", title="Rail Zoomcamp")
    curriculum = SharedCurriculum.objects.create(
        course=course,
        parser_version="course-repository-v2",
        **_provenance("11111111-1111-4111-8111-111111111111", "course.yaml"),
    )
    for index in range(2):
        module = SharedModule.objects.create(
            curriculum=curriculum,
            position=index,
            slug=f"0{index + 1}-module",
            title=f"Module {index + 1}: Part {index + 1}",
            **_provenance(f"2222222{index}-2222-4222-8222-222222222222", f"0{index}/module.yaml"),
        )
        for lesson in range(lessons_in_first if index == 0 else 3):
            SharedLesson.objects.create(
                module=module,
                position=lesson,
                slug=f"lesson-{lesson + 1}",
                title=f"Lesson {index + 1}.{lesson + 1}",
                rendered_html="<p>Body</p>",
                **_provenance(
                    f"3333333{index}-33{lesson:02d}-4333-8333-333333333333",
                    f"0{index}/lesson-{lesson}.md",
                ),
            )
    return "/courses/rail-zoomcamp/01-module"


@pytest.fixture
def module_path() -> str:
    return _course(3)


def test_a_long_module_lists_every_lesson_and_no_other_module(page: Page, live_server) -> None:
    path = _course(16)
    page.set_viewport_size({"width": 1366, "height": 768})
    page.goto(f"{live_server.url}{path}", wait_until="networkidle")

    rail = page.get_by_test_id("course-rail")
    # One module on the rail: every lesson is listed, nothing waits behind a
    # "Show all" button, and the next module is one arrow link, not its rows.
    expect(rail.get_by_role("link", name="Lesson 1.16")).to_be_visible()
    expect(rail.get_by_role("button", name="Show all")).to_have_count(0)
    expect(rail.get_by_role("button", name="Hide course menu")).to_be_visible()
    expect(rail.get_by_role("link", name="Lesson 2.1")).to_have_count(0)
    expect(rail.get_by_role("link", name="Next module: Part 2")).to_be_visible()
    expect(rail.get_by_test_id("rail-course-link")).to_have_attribute(
        "href", "/courses/rail-zoomcamp"
    )
    expect(rail.locator("select")).to_have_count(0)


def test_desktop_rail_stands_beside_the_syllabus_without_a_fold(
    page: Page, live_server, module_path: str
) -> None:
    page.set_viewport_size({"width": 1366, "height": 900})
    page.goto(f"{live_server.url}{module_path}", wait_until="networkidle")

    rail = page.get_by_test_id("course-rail")
    expect(rail.locator("summary")).to_be_hidden()
    expect(rail.get_by_role("link", name="Lesson 1.2")).to_be_visible()
    expect(rail.get_by_role("link", name="Next module: Part 2")).to_be_visible()
    rail_box = rail.bounding_box()
    syllabus_box = page.get_by_test_id("module-syllabus").bounding_box()
    assert rail_box is not None and syllabus_box is not None
    assert rail_box["x"] + rail_box["width"] <= syllabus_box["x"]


@pytest.mark.parametrize("width", [390, 768])
def test_phone_and_tablet_fold_the_rail_above_the_content(
    page: Page, live_server, module_path: str, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"{live_server.url}{module_path}", wait_until="networkidle")

    rail = page.get_by_test_id("course-rail")
    summary = rail.locator("summary")
    expect(summary).to_be_visible()
    expect(summary).to_contain_text("Module contents")
    expect(summary).to_contain_text("Part 1")
    expect(rail.get_by_role("link", name="Lesson 1.2")).to_be_hidden()
    rail_box = rail.bounding_box()
    syllabus_box = page.get_by_test_id("module-syllabus").bounding_box()
    assert rail_box is not None and syllabus_box is not None
    assert rail_box["y"] + rail_box["height"] <= syllabus_box["y"]

    summary.click()
    expect(rail.get_by_role("link", name="Lesson 1.2")).to_be_visible()


def test_desktop_course_rail_collapses_persists_and_restores(
    page: Page, live_server, module_path: str
) -> None:
    lesson_1 = f"{module_path}/lesson-1"
    lesson_2 = f"{module_path}/lesson-2"
    page.set_viewport_size({"width": 1440, "height": 900})
    page.add_init_script(FIRST_DISPLAY_PROBE)
    page.goto(f"{live_server.url}{lesson_1}", wait_until="networkidle")
    _settle_analytics_preferences(page)

    rail = page.get_by_test_id("course-rail")
    collapse = page.get_by_test_id("module-rail-collapse")
    restore = page.get_by_test_id("module-rail-restore")

    assert page.evaluate("document.documentElement.dataset.moduleRail") == "expanded"
    assert page.evaluate("window.__railFirstDisplay") == "grid"
    expect(rail).to_be_visible()
    expect(collapse).to_be_visible()
    expect(restore).to_be_hidden()
    expect(collapse).to_have_attribute("aria-expanded", "true")
    expect(collapse).to_have_attribute("aria-controls", "module-rail")
    expanded_width = page.evaluate(
        "document.querySelector('.lesson-content').getBoundingClientRect().width"
    )
    _shot(page, "lesson-expanded-desktop.png")

    collapse.click()

    assert page.evaluate("document.documentElement.dataset.moduleRail") == "collapsed"
    assert page.evaluate("localStorage.getItem('moduleRailCollapsed')") == "true"
    expect(rail).to_be_hidden()
    expect(restore).to_be_visible()
    expect(restore).to_have_attribute("aria-expanded", "false")
    expect(restore).to_have_attribute("aria-controls", "module-rail")
    expect(restore).to_be_focused()
    collapsed_width = page.evaluate(
        "document.querySelector('.lesson-content').getBoundingClientRect().width"
    )
    assert abs(collapsed_width - expanded_width) <= 1
    _shot(page, "lesson-collapsed-desktop.png")

    # Navigating to the next lesson keeps the rail collapsed before first paint.
    page.goto(f"{live_server.url}{lesson_2}", wait_until="networkidle")
    assert page.evaluate("window.__railFirstDisplay") == "none"
    expect(rail).to_be_hidden()
    expect(restore).to_be_visible()

    restore.click()
    assert page.evaluate("document.documentElement.dataset.moduleRail") == "expanded"
    assert page.evaluate("localStorage.getItem('moduleRailCollapsed')") == "false"
    expect(rail).to_be_visible()
    expect(collapse).to_be_focused()


def test_mobile_course_rail_hides_desktop_toggle_even_when_collapsed(
    page: Page, live_server, module_path: str
) -> None:
    lesson_1 = f"{module_path}/lesson-1"
    page.set_viewport_size({"width": 390, "height": 844})
    page.add_init_script("localStorage.setItem('moduleRailCollapsed', 'true');")
    page.goto(f"{live_server.url}{lesson_1}", wait_until="networkidle")
    _settle_analytics_preferences(page)

    expect(page.get_by_test_id("module-rail-collapse")).to_be_hidden()
    expect(page.get_by_test_id("module-rail-restore")).to_be_hidden()
    expect(page.get_by_test_id("course-rail").locator("summary")).to_be_visible()
    _shot(page, "lesson-mobile.png")
