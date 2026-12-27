"""The homework/project header facts line, the project page at phone width, and the
homework form's back-to-lesson row."""

import re
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    Enrollment,
    Homework,
    PeerReview,
    Project,
    ProjectState,
    ProjectSubmission,
    SharedCurriculum,
    SharedLesson,
    SharedModule,
    User,
)
from courses.tests.test_shared_course_routes import provenance
from playwright_tests.test_unit_page_design import (
    LONG_TITLE,
    _settle_analytics_preferences,
    _settle_fonts,
)

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

LONG_URL = (
    "https://github.com/DataTalksClub/llm-zoomcamp/blob/main/cohorts/2025/"
    + "project-brief-" * 8
    + "README.md"
)

FIRST_ON_LINE = """(root) => {
  const kids = [...root.children].filter((el) => el.getClientRects().length);
  return kids.filter((el) => {
    const style = getComputedStyle(el, '::before').content;
    return style && style !== 'none' && style !== 'normal' && style !== '""';
  }).length;
}"""


@pytest.fixture
def project_url(live_server) -> str:
    family = Course.objects.create(slug="header-course", title="Header Course")
    cohort = Cohort.objects.create(
        course=family, identifier="2025", slug="header-2025", year=2025, title="Header 2025"
    )
    Project.objects.create(
        course=cohort,
        slug="project1",
        title="Project 1",
        state="CS",
        description=f"Read the brief at {LONG_URL} before you start.",
        submission_due_date=timezone.now() + timedelta(days=5),
        peer_review_due_date=timezone.now() + timedelta(days=12),
    )
    return live_server.url + reverse(
        "cohort_project", args=[family.slug, cohort.identifier, "project1"]
    )


@pytest.mark.parametrize("width", [360, 390])
def test_project_page_has_no_horizontal_scroll_and_no_leading_separator(
    page: Page, project_url: str, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": 780})
    page.goto(project_url, wait_until="networkidle")
    expect(page.locator(".project-description")).to_contain_text("project-brief-")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    meta = page.locator("[data-testid=project-meta]")
    expect(meta.locator(".time-left")).not_to_be_empty()
    # The separator trails the due item; the countdown never carries a leading one.
    assert page.evaluate(FIRST_ON_LINE, meta.element_handle()) == 0
    due_after = page.evaluate(
        "(el) => getComputedStyle(el.querySelector('.submission-meta-due'), '::after').content",
        meta.element_handle(),
    )
    assert "·" in due_after
    # Force a wrap: the countdown starts its own line without a dot.
    page.evaluate("(el) => { el.style.width = '140px'; }", meta.element_handle())
    due = meta.locator(".submission-meta-due").bounding_box()
    left = meta.locator(".time-left").bounding_box()
    assert due is not None and left is not None
    assert left["y"] >= due["y"] + due["height"] - 1


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_project_form_has_one_border_per_input(page: Page, project_url: str, width: int) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(project_url, wait_until="networkidle")
    field = page.locator('[data-project-field="github_link"]')
    expect(field).to_be_visible()
    expect(field).to_have_css("border-top-width", "0px")
    expect(field).to_have_css("background-color", "rgba(0, 0, 0, 0)")
    expect(field.locator("input")).to_have_css("border-top-style", "solid")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


CALENDAR_DEADLINE = re.compile(r"^[A-Z][a-z]{2} \d{1,2} [A-Z][a-z]{2} \d{4} GMT[+-]\d{2}:\d{2}$")


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_project_deadline_and_peer_review_notice_show_historical_copy(
    page: Page, project_url: str, live_server, width: int
) -> None:
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(project_url, wait_until="networkidle")
    _settle_analytics_preferences(page)
    meta = page.get_by_test_id("project-meta")
    expect(meta.locator("time")).to_have_attribute("data-local-deadline", "date-offset")
    expect(meta.locator("time")).to_have_text(CALENDAR_DEADLINE)
    expect(meta.locator(".time-left")).not_to_be_empty()
    notices = page.locator(".submission-notices")
    expect(notices).to_contain_text("Submissions are saved only for logged-in students.")
    expect(notices).not_to_contain_text(re.compile(r"Peer review starts after|Submit by"))
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    screenshots = Path(".tmp/screenshots/restored-project-surfaces")
    page.screenshot(path=screenshots / f"project-{width}.png", full_page=True)
    page.goto(project_url + "/eval", wait_until="networkidle")
    expect(page.locator(".notice.info").filter(has_text="Peer review opens")).to_have_text(
        "Peer review opens after submissions close and reviewers are assigned."
    )
    expect(page.get_by_test_id("review-deadline")).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=screenshots / f"peer-review-{width}.png", full_page=True)

    project = Project.objects.get(course__slug="header-2025", slug="project1")
    project.state = ProjectState.PEER_REVIEWING.value
    project.save(update_fields=["state"])
    reviewer = User.objects.create_user(username="synthetic-reviewer")
    author = User.objects.create_user(username="synthetic-author")
    reviewer_submission = ProjectSubmission.objects.create(
        student=reviewer,
        project=project,
        enrollment=Enrollment.objects.create(student=reviewer, course=project.course),
    )
    reviewed_submission = ProjectSubmission.objects.create(
        student=author,
        project=project,
        enrollment=Enrollment.objects.create(student=author, course=project.course),
        github_link="https://github.com/example/project",
        commit_id="abcdef1",
    )
    review = PeerReview.objects.create(
        reviewer=reviewer_submission, submission_under_evaluation=reviewed_submission
    )
    client = Client()
    client.force_login(reviewer)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    page.goto(project_url + "/eval", wait_until="networkidle")
    review_deadline = page.get_by_test_id("review-deadline").locator("time")
    expect(review_deadline).to_have_attribute("data-local-deadline", "date-offset")
    expect(review_deadline).to_have_text(CALENDAR_DEADLINE)
    page.screenshot(path=screenshots / f"peer-review-active-{width}.png", full_page=True)

    url = reverse(
        "cohort_projects_eval_submit", args=["header-course", "2025", "project1", review.pk]
    )
    page.goto(live_server.url + url, wait_until="networkidle")
    stamp = page.locator(".submission-specs time")
    expect(stamp).to_have_attribute("data-local-deadline", "date-offset")
    expect(stamp).to_have_text(CALENDAR_DEADLINE)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=screenshots / f"peer-review-form-{width}.png", full_page=True)


@pytest.mark.parametrize("use_generated_name", [False, True])
def test_project_certificate_name_confirmation(
    page: Page, project_url: str, live_server, use_generated_name: bool
) -> None:
    learner = User.objects.create_user(username="project-certificate-learner")
    Enrollment.objects.create(
        student=learner,
        course=Cohort.objects.get(slug="header-2025"),
        display_name="Competent Curie",
    )
    client = Client()
    client.force_login(learner)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    page.goto(project_url)
    page.get_by_role("button", name="Keep analytics off").click()
    page.get_by_label("GitHub link to the project").fill("https://github.com/example/project")
    page.get_by_label("Commit ID", exact=True).fill("abcdef1")
    name = page.get_by_label("Name on your certificate")
    expect(name).to_have_value("Competent Curie")
    checkbox = page.get_by_role("checkbox", name="I confirm this is the name")
    expect(checkbox).not_to_be_checked()
    checkbox.check()
    save = page.get_by_role("button", name="Save submission")
    # The browser harness rejects native dialogs. Record the question and
    # supply the learner's response while exercising the live form handler.
    page.evaluate("""() => {
        window.certificateNamePrompts = [];
        window.confirm = (question) => {
            window.certificateNamePrompts.push(question);
            return window.acceptCertificateName === true;
        };
    }""")
    save.click()
    assert page.evaluate("window.certificateNamePrompts") == [
        "Are you absolutely sure you want the generated name on your certificate? "
        "You will not be able to change it later."
    ]
    expect(save).to_be_visible()
    expect(page.get_by_text("Status: Not saved yet")).to_be_visible()

    if use_generated_name:
        page.evaluate("window.acceptCertificateName = true")
    else:
        name.fill("Ada Example")
        expect(checkbox).not_to_be_checked()
        checkbox.check()
    with page.expect_navigation():
        save.click()
    expect(page.get_by_role("button", name="Update submission")).to_be_visible()
    expect(name).to_have_value("Competent Curie" if use_generated_name else "Ada Example")


#: Each action of a navigation row, measured: how many lines its text takes, and
#: whether a cut label (`.cta-label`) is actually cut. Line tops cluster with a
#: small tolerance: the arrow glyph's box sits a pixel or two off the text's
#: own top, which is one visual row, not two.
ROW_LINKS = """
(nav) => [...nav.querySelectorAll('a.cta')].map((link) => {
  const range = document.createRange();
  range.selectNodeContents(link);
  const tops = [...range.getClientRects()]
    .filter((rect) => rect.width > 0)
    .map((rect) => rect.top)
    .sort((a, b) => a - b);
  const label = link.querySelector('.cta-label');
  const affix = link.querySelector('.cta-affix');
  return {
    name: link.getAttribute('aria-label'),
    lines: tops.filter((top, index) => index === 0 || top - tops[index - 1] > 4).length,
    cut: label ? label.scrollWidth > label.clientWidth : null,
    sameRow: label && affix
      ? Math.abs(affix.getBoundingClientRect().top - label.getBoundingClientRect().top) <= 4
      : null,
  };
})
"""


@pytest.fixture
def shared_homework_url(live_server) -> str:
    """A shared-curriculum homework whose module ends in a long-titled lesson."""
    family = Course.objects.create(slug="header-nav-course", title="Header Nav Course")
    curriculum = SharedCurriculum.objects.create(
        course=family,
        parser_version="course-repository-v2",
        **provenance(str(uuid4()), "course.yaml"),
    )
    module = SharedModule.objects.create(
        curriculum=curriculum,
        position=0,
        slug="01-header-nav",
        title="Header Nav module",
        **provenance(str(uuid4()), "01-header-nav/module.yaml"),
    )
    for position, title in enumerate(("Introduction", f"4. {LONG_TITLE}")):
        SharedLesson.objects.create(
            module=module,
            position=position,
            slug=f"lesson-{position + 1}",
            title=title,
            rendered_html="<p>The lesson.</p>",
            **provenance(str(uuid4()), f"01-header-nav/lesson-{position + 1}.md"),
        )
    cohort = Cohort.objects.create(
        course=family,
        slug="header-nav-2026",
        title="Header Nav 2026",
        identifier="2026",
        year=2026,
        curriculum_format="shared",
        shared_curriculum=curriculum,
    )
    homework = Homework.objects.create(
        course=cohort,
        slug="header-nav-homework",
        title="Header Nav Homework",
        due_date=timezone.now() + timedelta(days=30),
    )
    CohortSharedModule.objects.create(
        cohort=cohort, shared_module=module, position=0, terminal_homework=homework
    )
    return live_server.url + reverse(
        "cohort_homework", args=[family.slug, cohort.identifier, homework.slug]
    )


@pytest.mark.parametrize("width", [390, 768, 1440])
def test_the_back_to_lesson_row_keeps_each_action_on_one_line(
    page: Page, shared_homework_url: str, width: int
) -> None:
    """A long lesson title is cut to one line and "Module overview" keeps its row.

    The title used to wrap inside its link and drop "Module overview" below it
    (owner, 2026-12-11). The cut alone was not enough: with both links free to
    shrink, "Module overview" wrapped onto two lines instead. Only a browser
    can tell that each action still takes exactly one line.
    """
    page.set_viewport_size({"width": width, "height": 900})
    response = page.goto(shared_homework_url, wait_until="networkidle")
    assert response is not None and response.status == 200
    _settle_analytics_preferences(page)
    _settle_fonts(page)

    links = page.locator("nav.submission-navigation-lesson").evaluate(ROW_LINKS)
    assert [link["name"].split(":")[0] for link in links] == [
        "Previous lesson",
        "Back to module overview",
    ], links
    # The lesson title is cut, not wrapped; the plain label is left whole.
    # The arrow sits on the label's own row, outside the cut.
    assert (links[0]["lines"], links[0]["cut"], links[0]["sameRow"]) == (1, True, True), links
    assert (links[1]["lines"], links[1]["cut"]) == (1, None), links
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
