"""The application course's hero: one line, one action, and module 1 for its readers only.

Owner feedback 2026-12-11 on /courses/production-ai-agents-generative-media:
"too much slop remove extra things, Y registered (dot) ends on X (dot) ... if I
already registered then I can start with module 1. if I'm not why do I see it?"

A visitor's hero is the title, the lede, one quiet line ("1,843 registered ·
ends on Fri 5 Feb 2027 · 8 weeks · 8–10 h/week · free") and "Apply for this
course" alone, and nothing on the page offers them module 1.  A reader who
registered sees their status sentence and "Start module 1" as the one primary
action.  The page's rules are pinned by
courses/tests/test_course_family_landing.py; only a browser can say whether
that line wraps between its facts and that button fits a 360 px phone.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, ViewportSize, expect

from courses.models import (
    Course,
    CourseRegistration,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
)
from test_support.course_catalog import make_cohort

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/course-family-application-hero")

VIEWPORTS: tuple[tuple[ViewportSize, str], ...] = (
    ({"width": 1920, "height": 1080}, "wide"),
    ({"width": 1440, "height": 900}, "desktop"),
    ({"width": 390, "height": 844}, "phone"),
    ({"width": 360, "height": 800}, "phone-360"),
)

#: Production AI Agents for Generative Media 2026, its first three modules.
MODULES = (
    (
        "consistent-media-generation-on-serverless-gpus",
        "Consistent Media Generation on Serverless GPUs",
    ),
    ("multi-agent-media-workflows", "Multi-Agent Media Workflows"),
    ("batch-media-generation-at-scale", "Batch Media Generation at Scale"),
)

#: The readers the hero speaks to, and what each finds in it.  ``None`` is the
#: visitor; the signed-in reader without a row and the visitor are shown alike.
VISITOR = "visitor"
READER_WITHOUT_A_REGISTRATION = "reader"
UNDER_REVIEW = "under-review"
ACCEPTED = "accepted"

APPLY = "Apply for this course"
START = "Start module 1"


@dataclass(frozen=True)
class ApplicationCourse:
    path: str
    module_url: str
    readers: dict[str, object]


@pytest.fixture
def application_course() -> ApplicationCourse:
    """A family like Production AI Agents for Generative Media 2026 on the day of
    the owner's screenshot: a cohort that runs to 5 Feb 2027 behind an approval
    wall, its materials on the platform, 1,843 registered.

    A fixture, not a helper called from the test body: the ``page`` fixture
    runs the test in an async context where the ORM refuses to run, so the
    rows must exist before the browser navigates.
    """
    family = Course.objects.create(
        slug="application-hero",
        title="Production AI Agents for Generative Media",
        description="Build, scale and monitor agents that run image, video and audio models.",
        github_repo_url="https://github.com/example/application-hero",
        catalog_hours_per_week="8–10",
    )
    today = timezone.localdate()
    cohort = make_cohort(family, 2026, start_date=today - timedelta(days=26))
    cohort.end_date = today + timedelta(days=54)
    cohort.curriculum_format = "shared"
    cohort.requires_registration_approval = True
    cohort.save(update_fields=["end_date", "curriculum_format", "requires_registration_approval"])
    curriculum = SharedCurriculum.objects.create(course=family)
    for position, (slug, title) in enumerate(MODULES):
        SharedModule.objects.create(
            curriculum=curriculum, position=position, slug=slug, title=title, summary="One module."
        )
    campaign = RegistrationCampaign.objects.create(
        slug=family.slug,
        title=family.title,
        edition_label="2026 cohort",
        current_course=cohort,
        requires_approval=True,
        registration_baseline_cohort=cohort,
        registration_baseline_count=1843,
    )
    readers: dict[str, object] = {VISITOR: None}
    for name, status in (
        (READER_WITHOUT_A_REGISTRATION, None),
        (UNDER_REVIEW, CourseRegistration.Status.PENDING),
        (ACCEPTED, CourseRegistration.Status.APPROVED),
    ):
        user = get_user_model().objects.create_user(username=name, email=f"{name}@example.invalid")
        readers[name] = user
        if status is not None:
            CourseRegistration.objects.create(
                campaign=campaign,
                course=cohort,
                email=user.email,
                user=user,
                name=name,
                country="DE",
                region="Europe",
                status=status,
            )
    return ApplicationCourse(
        path=reverse("course_family", args=[family.slug]),
        module_url=reverse("shared_module", args=[family.slug, MODULES[0][0]]),
        readers=readers,
    )


def _open_as(page: Page, live_server, user) -> None:
    """Open the next page as ``user`` (``None``: a visitor) who already dismissed the
    consent banner, which would otherwise cover the foot of a phone capture."""

    page.context.clear_cookies()
    page.context.add_cookies(
        [{"name": "dtc_analytics_consent", "value": "v1.deny", "url": live_server.url}]
    )
    if user is not None:
        client = Client()
        client.force_login(user)
        page.context.add_cookies(
            [
                {
                    "name": settings.SESSION_COOKIE_NAME,
                    "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                    "url": live_server.url,
                }
            ]
        )


def test_one_line_one_action_and_module_1_only_for_a_registered_reader(
    page: Page,
    live_server,
    application_course: ApplicationCourse,
) -> None:
    course = application_course
    for viewer in (VISITOR, READER_WITHOUT_A_REGISTRATION, UNDER_REVIEW, ACCEPTED):
        registered = viewer in (UNDER_REVIEW, ACCEPTED)
        for viewport, suffix in VIEWPORTS:
            page.set_viewport_size(viewport)
            _open_as(page, live_server, course.readers[viewer])
            response = page.goto(f"{live_server.url}{course.path}")
            assert response is not None and response.status == 200, (viewer, suffix)
            page.evaluate("document.fonts.ready")

            hero = page.locator("section.family-hero")
            state = hero.locator(".course-hero-state")
            expect(state).to_contain_text(" registered · ends on ")
            expect(state).to_contain_text(" · free")
            # The count is said on that line only, in no chip and no second line.
            expect(hero.locator(".registration-count")).to_have_count(0)
            expect(hero.locator(".chip")).to_have_count(0)
            expect(hero.locator(".status-pill")).to_have_count(0)

            action = hero.locator(".registration-hero-actions")
            expect(action.locator(".cta")).to_have_count(1)
            button = action.locator(".cta")
            expect(button).to_have_class("cta cta-primary interactive-lift")
            if registered:
                expect(action.locator(".family-action-status")).to_have_count(1)
                expect(button).to_have_text(START)
                expect(button).to_have_attribute("href", course.module_url)
                # Their self-paced card is a second way to the same module.
                expect(
                    page.locator(".family-materials-card").get_by_role("link", name=START)
                ).to_have_attribute("href", course.module_url)
            else:
                expect(action.locator(".family-action-status")).to_have_count(0)
                expect(button).to_have_text(APPLY)
                expect(page.locator("body")).not_to_contain_text(START)
                browse = page.locator(".family-materials-card").get_by_role(
                    "link", name="Browse the program"
                )
                expect(browse).to_have_attribute("href", "#course-program")

            # The line may wrap on a phone, between two facts: each fact is one
            # inline box on one line, with the separator that follows it.
            split = state.locator(".course-hero-fact").evaluate_all(
                "(facts) => facts.filter((fact) => fact.getClientRects().length !== 1)"
                ".map((fact) => fact.textContent)"
            )
            assert split == [], (viewer, suffix, split)

            # The page and its one button never run sideways.
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), (
                viewer,
                suffix,
            )
            box = button.bounding_box()
            assert box is not None and box["x"] >= 0
            assert box["x"] + box["width"] <= viewport["width"] + 0.5, (viewer, suffix, box)

            SCREENSHOTS.mkdir(parents=True, exist_ok=True)
            _capture(page, hero, SCREENSHOTS / f"hero-{viewer}-{suffix}.png")
            _capture(
                page,
                page.locator('section[aria-labelledby="register-heading"]'),
                SCREENSHOTS / f"how-it-works-{viewer}-{suffix}.png",
            )


def _capture(page: Page, element, path: Path) -> None:
    """The page's own pixels, clipped to ``element``.

    Not ``element.screenshot()``: for a card taller than the viewport that
    capture paints the fixed skip link inside the picture.
    """

    page.evaluate("window.scrollTo(0, 0)")
    box = element.bounding_box()
    assert box is not None
    page.screenshot(
        path=path,
        full_page=True,
        clip={"x": box["x"], "y": box["y"], "width": box["width"], "height": box["height"]},
    )
