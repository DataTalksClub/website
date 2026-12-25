"""A learner saves stepped inline homework answers and submits from Review & submit."""

from pathlib import Path
from uuid import uuid4

import pytest
from community_base.homework_steps.models import HomeworkDraft
from django.conf import settings
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    DeliveryMode,
    Homework,
    HomeworkState,
    Question,
    SharedCurriculum,
    SharedModule,
    Submission,
)
from courses.tests.test_shared_course_routes import provenance
from courses.views.homework_steps import assignment_key

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]


def _open_homework(page, live_server, *, require_url=False, public_link_cap=0):
    family = Course.objects.create(
        slug="browser-homework-course", title="Browser Homework Course", embedded_homework=True
    )
    curriculum = SharedCurriculum.objects.create(
        course=family,
        parser_version="course-repository-v2",
        **provenance(str(uuid4()), "course.yaml"),
    )
    module = SharedModule.objects.create(
        curriculum=curriculum,
        position=0,
        slug="01-homework",
        title="Homework module",
        **provenance(str(uuid4()), "01-homework/module.yaml"),
    )
    cohort = Cohort.objects.create(
        course=family,
        slug="browser-homework-cohort",
        title="Browser Homework Cohort",
        identifier="2026",
        year=2026,
        curriculum_format="shared",
        shared_curriculum=curriculum,
        delivery_mode=DeliveryMode.LIVE,
    )
    homework = Homework.objects.create(
        course=cohort,
        title="Two question homework",
        description="Work through each question, then review your answers.",
        due_date=timezone.now() + timezone.timedelta(days=7),
        state=HomeworkState.OPEN.value,
        slug="browser-homework",
        homework_url_field=require_url,
        learning_in_public_cap=public_link_cap,
        time_spent_lectures_field=False,
        time_spent_homework_field=False,
        faq_contribution_field=False,
    )
    CohortSharedModule.objects.create(
        cohort=cohort, shared_module=module, position=0, terminal_homework=homework
    )
    Question.objects.create(
        homework=homework,
        text="Choose a letter",
        question_type="MC",
        possible_answers="Alpha\nBeta",
        correct_answer="1",
    )
    Question.objects.create(homework=homework, text="Explain your choice", question_type="FF")
    member = User.objects.create_user(username="browser-homework-learner")
    client = Client()
    client.force_login(member)
    page.context.add_cookies(
        [
            {
                "name": settings.SESSION_COOKIE_NAME,
                "value": client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": live_server.url,
            }
        ]
    )
    cohort_path = reverse("cohort_homework", args=[family.slug, cohort.identifier, homework.slug])
    module_path = reverse("shared_module_homework", args=[family.slug, module.slug])
    page.goto(f"{live_server.url}{cohort_path}")
    expect(page).to_have_url(f"{live_server.url}{module_path}")
    page.get_by_role("button", name="Keep analytics off").click()
    return homework, member


@pytest.mark.core_gate
def test_homework_steps_save_resume_and_submit_at_desktop_and_mobile(page: Page, live_server):
    homework, member = _open_homework(page, live_server)
    expect(page.locator('[data-testid="homework-rail-steps"]')).to_be_visible()
    expect(page.get_by_text("Choose a letter", exact=True)).to_be_visible()
    expect(page.locator("[data-embedded-homework]")).to_have_attribute(
        "data-autosave-ready", "true"
    )
    page.get_by_label("Alpha").check()
    expect(page.locator("[data-autosave-status]")).to_have_text("all answers saved")

    page.get_by_role("button", name="Save & continue").click()
    expect(page.get_by_text("Explain your choice", exact=True)).to_be_visible()
    expect(page.locator("[data-embedded-homework]")).to_have_attribute(
        "data-autosave-ready", "true"
    )

    answer_section = page.locator(".eh-q").filter(has_text="Explain your choice")
    answer = answer_section.locator("[data-answer-input]")
    answer_url = answer_section.get_attribute("data-save-url")
    assert answer_url is not None
    save_url = f"{live_server.url}{answer_url}"
    page.route(save_url, lambda route: route.fulfill(json={"saved": False}))
    answer.fill("Because it comes first")
    expect(answer_section.locator("[data-question-status]")).to_have_text("Not saved: try again")
    expect(answer).to_have_value("Because it comes first")
    page.unroute(save_url)
    page.get_by_role("button", name="Save & review").click()

    expect(page.get_by_role("heading", name="Review & submit")).to_be_visible()
    review_summary = page.locator('[data-testid="homework-review-summary"]')
    expect(review_summary).to_contain_text("Alpha")
    expect(review_summary).to_contain_text("Because it comes first")
    assert not Submission.objects.filter(student=member, homework=homework).exists()

    screenshot_dir = Path(settings.BASE_DIR) / ".tmp" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=screenshot_dir / "homework-inline-desktop.png", full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(page.get_by_role("heading", name="Review & submit")).to_be_visible()
    expect(review_summary).to_contain_text("Alpha")
    expect(review_summary).to_contain_text("Because it comes first")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=screenshot_dir / "homework-inline-mobile.png", full_page=True)

    page.get_by_role("button", name="Submit homework").click()
    expect(page.get_by_role("button", name="Update submission")).to_be_visible()
    assert Submission.objects.filter(student=member, homework=homework).count() == 1


def test_required_homework_url_allows_draft_save_but_blocks_blank_submit(page: Page, live_server):
    homework, member = _open_homework(page, live_server, require_url=True)
    page.locator('[data-testid="homework-rail-steps"]').get_by_role(
        "link", name="Review & submit"
    ).click()
    expect(page.get_by_role("heading", name="Review & submit")).to_be_visible()

    homework_url = page.locator('input[name="homework_url"]')
    drafts = HomeworkDraft.objects.filter(user=member, assignment_key=assignment_key(homework))
    assert not drafts.exists()
    page.get_by_role("button", name="Save answers").click()
    expect(page.get_by_text("Your answers are saved.", exact=True)).to_be_visible()
    draft = drafts.get()
    assert draft.revision > 0
    assert draft.final_fields.get("homework_url", "") == ""
    assert not Submission.objects.filter(student=member, homework=homework).exists()

    revision_after_save = draft.revision
    page.get_by_role("button", name="Submit homework").click()
    expect(homework_url).to_be_focused()
    assert homework_url.evaluate("field => field.validity.valueMissing")
    draft.refresh_from_db()
    assert draft.revision == revision_after_save
    assert not Submission.objects.filter(student=member, homework=homework).exists()

    homework_url.fill("https://github.com/example/project")
    page.get_by_role("button", name="Submit homework").click()
    expect(page.get_by_role("button", name="Update submission")).to_be_visible()
    submission = Submission.objects.get(student=member, homework=homework)
    assert submission.homework_link == "https://github.com/example/project"


def test_invalid_public_link_keeps_homework_review_and_draft_visible(page: Page, live_server):
    homework, member = _open_homework(page, live_server, public_link_cap=2)
    review_link = page.get_by_test_id("homework-rail-steps").get_by_role(
        "link", name="Review & submit"
    )
    # A visible form can still be loading deferred scripts. Let each document
    # finish loading before the next navigation can cancel its requests.
    with page.expect_navigation(wait_until="load"):
        review_link.click()
    with page.expect_navigation(wait_until="load"):
        page.get_by_role("button", name="Submit homework").click()
    expect(page.get_by_role("button", name="Update submission")).to_be_visible()
    with page.expect_navigation(wait_until="load"):
        review_link.click()
    review_url = page.url
    links = page.get_by_role("textbox", name="Learning in public links")
    draft_text = "https://example.com/post\n\nHere is what I learned today."
    submission = Submission.objects.get(student=member, homework=homework)
    submitted_at = submission.submitted_at

    links.fill(draft_text)
    links.blur()
    # Finish the blur save before submitting so both writes use the latest revision.
    expect(page.locator("[data-autosave-status]")).to_have_text("all answers saved")

    screenshot_dir = Path(settings.BASE_DIR) / ".tmp" / "screenshots"
    screenshot_dir.mkdir(parents=True, exist_ok=True)
    for width in (390, 1440, 1920):
        page.set_viewport_size({"width": width, "height": 900})
        expect(links).to_have_accessible_description(
            "Paste one HTTP or HTTPS URL per line, up to 2. Paste only the links to your posts."
        )
        # A rejected POST reloads the same review URL.
        with page.expect_navigation(wait_until="load"):
            page.get_by_role("button", name="Update submission").click()
        expect(page).to_have_url(review_url)
        error = page.get_by_role("alert").filter(has_text="Check line 3.")
        expect(error).to_be_visible()
        expect(links).to_have_value(draft_text)
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=screenshot_dir / f"homework-invalid-link-{width}.png", full_page=True)

    submission.refresh_from_db()
    assert submission.submitted_at == submitted_at
    assert submission.learning_in_public_links == []


def test_text_autosave_blur_and_timer_send_one_revision_per_edit(page: Page):
    page.clock.install()
    page.set_content("""
    <form data-embedded-homework data-draft-token="test" data-revision="0">
      <input name="csrfmiddlewaretoken" value="test">
      <input name="revision" value="0">
      <section data-question-key="why" data-question-kind="text" data-save-url="/save">
        <textarea data-answer-input></textarea><span data-question-status></span>
      </section>
    </form>
    """)
    page.evaluate("""() => {
        window.revisions = [];
        window.fetch = async (_, {body}) => {
            window.revisions.push(body.get("revision"));
            return {status: 200, json: async () => ({saved: true, revision: revisions.length})};
        };
    }""")
    page.add_script_tag(path=str(settings.BASE_DIR / "courses/static/embedded_homework.js"))
    answer = page.locator("textarea")
    answer.fill("first")
    answer.blur()
    page.clock.fast_forward(1000)
    expect(page.locator("[data-question-status]")).to_have_text("Saved")
    assert page.evaluate("window.revisions") == ["0"]
    answer.fill("second")
    page.clock.fast_forward(1000)
    answer.blur()
    expect(page.locator("input[name=revision]")).to_have_value("2")
    assert page.evaluate("window.revisions") == ["0", "1"]

    # A failed timer save must still allow the blur retry at the same revision.
    page.evaluate("""() => {
        const save = window.fetch;
        window.fetch = async (_, options) => {
            window.fetch = save;
            window.revisions.push(options.body.get("revision"));
            throw new Error("offline");
        };
    }""")
    answer.fill("third")
    page.clock.fast_forward(1000)
    expect(page.locator("[data-question-status]")).to_have_text("Not saved: check your connection")
    answer.blur()
    expect(page.locator("[data-question-status]")).to_have_text("Saved")
    assert page.evaluate("window.revisions") == ["0", "1", "2", "2"]
