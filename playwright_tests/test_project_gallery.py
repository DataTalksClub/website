from datetime import timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models import Cohort, Course, Enrollment, Project, ProjectSubmission, User
from playwright_tests.accessibility_support import axe_issues

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]
EVIDENCE = Path(__file__).resolve().parents[1] / ".tmp/screenshots/issue-421"


@pytest.fixture
def project_gallery_data():
    first = Course.objects.create(
        slug="gallery-engineering",
        title="Practical Data Engineering, Analytics and Reliable Production Pipelines Zoomcamp",
    )
    second = Course.objects.create(slug="gallery-models", title="Models Zoomcamp")
    rows = []
    for index, (family, year, repository) in enumerate(
        (
            (first, 2025, "https://github.com/example/" + "long-project-" * 9 + "capstone"),
            (first, 2025, "https://github.com/example/needle-pipeline"),
            (second, 2024, ""),
        )
    ):
        cohort, _ = Cohort.objects.get_or_create(
            course=family,
            identifier=f"fall-{year}",
            defaults={"slug": f"{family.slug}-{year}", "year": year, "title": family.title},
        )
        project, _ = Project.objects.get_or_create(
            course=cohort,
            slug="capstone",
            defaults={
                "title": "Capstone: " + "Documenting a practical pipeline " * 3,
                "submission_due_date": timezone.now() + timedelta(days=1),
                "peer_review_due_date": timezone.now() + timedelta(days=2),
                # Scored: an unpassed row reads "Not passed", not "In review".
                "state": "CO",
            },
        )
        learner = User.objects.create_user(username=f"gallery-learner-{index}")
        enrollment = Enrollment.objects.create(
            student=learner,
            course=cohort,
            display_name=(
                "LearnerWithAnExceptionallyLongUnbrokenPublicDisplayName"
                if index == 0
                else f"Gallery Learner {index}"
            ),
        )
        rows.append(
            ProjectSubmission.objects.create(
                project=project,
                student=learner,
                enrollment=enrollment,
                github_link=repository,
                passed=index != 1,
            )
        )
    return first, second, rows


def _set_theme(page: Page, theme: str) -> None:
    is_dark = page.locator("body.dark-mode").count() == 1
    if is_dark != (theme == "dark"):
        page.locator("#dark-mode-toggle").click()
    expect(page.locator("body.dark-mode")).to_have_count(int(theme == "dark"))


def test_family_project_gallery_shows_full_selected_filter_labels(
    page: Page, live_server, project_gallery_data
) -> None:
    family, _, _ = project_gallery_data
    family.title = "Data Engineering Zoomcamp"
    family.save(update_fields=["title"])
    page.set_viewport_size({"width": 1366, "height": 900})
    cohort = family.cohorts.get().identifier
    # The site gallery names the picked course in its Course select; a
    # course's own gallery is that course's path, so it has no Course select
    # (one gallery per course, filters are GET parameters on it).
    site = f"{reverse('all_projects')}?course={family.slug}&year={cohort}&sort=recent"
    own = f"{reverse('family_projects', args=[family.slug])}?year={cohort}&sort=recent"
    for path, has_course in ((site, True), (own, False)):
        response = page.goto(f"{live_server.url}{path}")
        assert response is not None and response.status == 200
        course = page.get_by_label("Course", exact=True)
        if has_course:
            expect(course).to_have_value(family.slug)
        else:
            expect(course).to_have_count(0)
        expect(page.get_by_label("Cohort", exact=True)).to_have_value(cohort)
        expect(page.get_by_label("Sort by", exact=True)).to_have_value("recent")
        page.evaluate("document.fonts.ready")
        for select in page.locator(".gallery-filter-bar select").all():
            assert select.evaluate(
                """select => {
                  const style = getComputedStyle(select);
                  const canvas = document.createElement('canvas').getContext('2d');
                  canvas.font = style.font;
                  const textWidth = canvas.measureText(select.selectedOptions[0].text).width;
                  const textRoom = select.clientWidth
                    - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
                  return textWidth <= textRoom;
                }"""
            ), (path, select.input_value())


@pytest.mark.parametrize("width", [360, 768, 1366])
def test_gallery_actions_align_with_the_whole_filter_grid(
    page: Page, live_server, project_gallery_data, width: int
) -> None:
    family, _, rows = project_gallery_data
    page.set_viewport_size({"width": width, "height": 900})
    catalog = reverse("all_projects")
    course = reverse("family_projects", args=[family.slug])
    cohort = course + f"?year={rows[0].project.course.identifier}"
    form = page.get_by_role("form", name="Filter learner projects")
    apply = form.get_by_role("button", name="Apply filters", exact=True)
    clear = form.get_by_role("link", name="Clear filters", exact=True)
    hints = form.locator(".gallery-filter-hints")

    for path, has_clear, hint_count in (
        (catalog, False, 2),
        (course, True, 1),
        (cohort, True, 0),
        (course + "?sort=unknown", True, 1),
    ):
        page.goto(live_server.url + path)
        grid = form.locator(".gallery-filter-bar").bounding_box()
        primary = apply.bounding_box()
        assert grid is not None and primary is not None
        assert primary["x"] == pytest.approx(grid["x"], abs=1)
        assert primary["y"] > grid["y"] + grid["height"]

        if width >= 768:
            assignment = page.get_by_label("Assignment", exact=True).bounding_box()
            sort = page.get_by_label("Sort by", exact=True).bounding_box()
            assert assignment is not None and sort is not None
            assert assignment["y"] == pytest.approx(sort["y"], abs=1)

        expect(clear).to_have_count(int(has_clear))
        if has_clear:
            secondary = clear.bounding_box()
            assert secondary is not None
            assert secondary["x"] > primary["x"] + primary["width"]
            assert secondary["y"] + secondary["height"] / 2 == pytest.approx(
                primary["y"] + primary["height"] / 2, abs=1
            )

        expect(hints).to_have_count(int(hint_count > 0))
        if hint_count:
            expect(hints.locator("span")).to_have_count(hint_count)
            help_row = hints.bounding_box()
            assert help_row is not None
            assert help_row["y"] > primary["y"] + primary["height"]

    filtered_url = live_server.url + cohort + "&sort=recent"
    page.goto(filtered_url)
    page.get_by_label("Sort by", exact=True).focus()
    page.keyboard.press("Tab")
    expect(apply).to_be_focused()
    with page.expect_navigation(url=filtered_url):
        page.keyboard.press("Enter")
    apply.focus()
    page.keyboard.press("Tab")
    expect(clear).to_be_focused()
    page.keyboard.press("Enter")
    expect(page).to_have_url(live_server.url + catalog)
    expect(clear).to_have_count(0)


@pytest.mark.parametrize("width", [1440, 768, 390, 320])
def test_project_gallery_dependency_table_and_statuses_in_both_themes(
    page: Page, live_server, project_gallery_data, width: int
) -> None:
    family, _, rows = project_gallery_data
    page.set_viewport_size({"width": width, "height": 900 if width >= 768 else 844})
    page.emulate_media(reduced_motion="reduce")
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    gallery_url = f"{live_server.url}{reverse('all_projects')}"

    for theme in ("light", "dark"):
        page.goto(gallery_url)
        _set_theme(page, theme)
        page.evaluate("document.fonts.ready")

        expect(page.get_by_label("Cohort", exact=True)).to_be_disabled()
        expect(page.get_by_label("Assignment", exact=True)).to_be_disabled()
        expect(page.get_by_role("button", name="Apply filters", exact=True)).to_be_visible()
        expect(page.get_by_role("heading", name="Projects", exact=True)).to_be_visible()
        # Owner feedback: no Reviews column; title-first Project cell.
        expect(page.locator(".gallery-table th", has_text="Reviews")).to_have_count(0)
        expect(page.locator(".gallery-table th", has_text="Status")).to_have_count(1)
        if width > 768:
            expect(page.get_by_role("columnheader", name="Project", exact=True)).to_be_visible()
            expect(page.get_by_role("columnheader", name="Status", exact=True)).to_be_visible()
        else:
            expect(page.locator('.gallery-submission-row td[data-label="Status"]')).to_have_count(2)
        expect(page.locator(".gallery-submission-row")).to_have_count(2)
        expect(page.locator(".gallery-submission-row").last).to_contain_text(
            "Repository link unavailable"
        )

        # Filters never change the path: they are GET parameters on it.
        page.get_by_label("Course", exact=True).select_option(family.slug)
        page.wait_for_url(
            f"{live_server.url}{reverse('all_projects')}?course={family.slug}",
            wait_until="domcontentloaded",
        )
        expect(page.get_by_label("Cohort", exact=True)).to_be_enabled()
        expect(page.get_by_label("Assignment", exact=True)).to_be_disabled()

        cohort = rows[0].project.course.identifier
        page.get_by_label("Cohort", exact=True).select_option(cohort)
        page.wait_for_url(
            f"{live_server.url}{reverse('all_projects')}?course={family.slug}&year={cohort}",
            wait_until="domcontentloaded",
        )
        expect(page.get_by_label("Assignment", exact=True)).to_be_enabled()
        expect(page.locator(".gallery-submission-row")).to_have_count(2)
        expect(page.locator(".gallery-status.is-passed")).to_have_text("Passed")
        expect(page.locator(".gallery-status:not(.is-passed)")).to_have_text("Not passed")
        page.get_by_label("Assignment", exact=True).select_option("capstone")
        expect(page.get_by_label("Assignment", exact=True)).to_have_value("capstone")

        repository = page.locator(".gallery-cell-repository a").first
        expect(repository).to_have_attribute("href", rows[0].github_link)
        expect(repository).to_have_attribute("rel", "noopener noreferrer")
        assert page.evaluate(
            "document.documentElement.scrollWidth === document.documentElement.clientWidth"
        )
        for target in page.locator(
            ".gallery-filters select, .gallery-filters button, .gallery-filters a, .pagination a"
        ).all():
            box = target.bounding_box()
            assert box is not None and box["height"] >= 44
        assert axe_issues(page, f"project-gallery-{width}-{theme}") == []
        page.screenshot(
            path=str(EVIDENCE / f"representative-{width}-{theme}.png"),
            full_page=True,
        )


@pytest.mark.parametrize("width", [1440, 390, 320])
def test_gallery_invalid_filter_focus_and_targets_in_both_themes(
    page: Page, live_server, project_gallery_data, width: int
) -> None:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": width, "height": 900 if width == 1440 else 844})
    gallery_url = f"{live_server.url}{reverse('all_projects')}"
    for theme in ("light", "dark"):
        page.goto(gallery_url + "?sort=unknown")
        expect(page.locator(".a11y-error-summary")).to_be_focused()
        _set_theme(page, theme)
        expect(page.get_by_label("Sort by", exact=True)).to_have_attribute("aria-invalid", "true")
        error_link = page.locator('.a11y-error-summary a[href="#id_sort"]')
        box = error_link.bounding_box()
        assert box is not None and box["height"] >= 44
        error_link.click()
        expect(page.get_by_label("Sort by", exact=True)).to_be_focused()
        assert axe_issues(page, f"project-gallery-invalid-{width}-{theme}") == []
        assert page.evaluate(
            "document.documentElement.scrollWidth === document.documentElement.clientWidth"
        )
        page.screenshot(path=str(EVIDENCE / f"invalid-{width}-{theme}.png"), full_page=True)


@pytest.mark.parametrize("width", [1440, 390, 320])
def test_gallery_compact_pagination_in_both_themes(
    page: Page, live_server, project_gallery_data, width: int
) -> None:
    family, _, rows = project_gallery_data
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": width, "height": 900 if width == 1440 else 844})
    for index in range(49):
        learner = User.objects.create_user(username=f"gallery-page-{index}")
        enrollment = Enrollment.objects.create(student=learner, course=rows[0].project.course)
        ProjectSubmission.objects.create(
            project=rows[0].project,
            student=learner,
            enrollment=enrollment,
            github_link=f"https://github.com/example/paged-{index}",
            passed=True,
        )
    gallery_url = f"{live_server.url}{reverse('family_projects', args=[family.slug])}"
    query = f"year={rows[0].project.course.identifier}&sort=recent"
    for theme in ("light", "dark"):
        page.goto(gallery_url + "?" + query)
        _set_theme(page, theme)
        for number, count in ((1, 25), (2, 25), (3, 1)):
            expect(page.locator(".gallery-submission-row")).to_have_count(count)
            navigation = page.get_by_role("navigation", name="Project submission pages")
            expect(navigation.locator('[aria-current="page"]')).to_contain_text(str(number))
            previous = navigation.get_by_label("Previous page")
            following = navigation.get_by_label("Next page")
            if number == 1:
                expect(previous).to_have_attribute("aria-disabled", "true")
            else:
                expect(previous).not_to_have_attribute("aria-disabled", "true")
            if number == 3:
                expect(following).to_have_attribute("aria-disabled", "true")
            else:
                expect(following).not_to_have_attribute("aria-disabled", "true")
            for target in navigation.locator("a").all():
                box = target.bounding_box()
                assert box is not None and box["height"] >= 44 and box["width"] >= 44
            assert page.evaluate(
                "document.documentElement.scrollWidth === document.documentElement.clientWidth"
            )
            assert axe_issues(page, f"project-gallery-page-{number}-{width}-{theme}") == []
            page.screenshot(
                path=str(EVIDENCE / f"pagination-{number}-{width}-{theme}.png"),
                full_page=True,
            )
            if number < 3:
                following.click()
                expect(page).to_have_url(gallery_url + f"?page={number + 1}&" + query)


def test_gallery_without_any_submissions_has_a_useful_empty_state(page: Page, live_server):
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    page.set_viewport_size({"width": 320, "height": 844})
    page.goto(f"{live_server.url}{reverse('all_projects')}")
    expect(page.get_by_role("heading", name="No project submissions yet")).to_be_visible()
    expect(page.get_by_text("Only public submissions that passed", exact=False)).to_be_visible()
    assert page.evaluate(
        "document.documentElement.scrollWidth === document.documentElement.clientWidth"
    )
    assert axe_issues(page, "project-gallery-no-submissions") == []
    page.screenshot(path=str(EVIDENCE / "no-submissions-320-light.png"), full_page=True)
