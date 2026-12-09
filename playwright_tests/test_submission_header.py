"""The homework/project header facts line and the project page at phone width."""

from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from courses.models import Cohort, Course, Project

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
