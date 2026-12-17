import re

import pytest
from django.urls import reverse
from playwright.sync_api import Page, expect

from courses.models import (
    Course,
    Enrollment,
    ProjectRepoEnrichment,
    ProjectSubmission,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
    User,
)
from test_support.course_catalog import make_cohort

pytestmark = [pytest.mark.full, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("width,height", [(1440, 900), (768, 1024), (390, 844), (320, 740)])
def test_course_value_precedes_route_choice_and_anchors_work(
    page: Page, live_server, width: int, height: int
) -> None:
    family = Course.objects.create(
        slug="landing-review-course",
        title="Practical Prediction Zoomcamp",
        starting_point="You can write Python and want to apply it to a real dataset.",
        prerequisites="You can write Python and use the command line.",
        progression=[
            {
                "heading": "I have a dataset and a question",
                "description": "I want to turn raw information into a useful answer.",
            },
            {
                "heading": "I build and evaluate a model",
                "description": "I prepare data, train a model, and test its predictions.",
            },
            {
                "heading": "I publish a prediction service",
                "description": "I deploy a working project that other people can use.",
            },
        ],
        outcome="Build a prediction service you can test, deploy, and explain.",
        github_repo_url="https://github.com/example/course",
    )
    cohort = make_cohort(family, 2026, project_count=1)
    RegistrationCampaign.objects.create(
        slug="landing-review-course", title=family.title, current_course=cohort
    )
    curriculum = SharedCurriculum.objects.create(course=family)
    for position, title in enumerate(
        ["Prepare the data", "Train a model", "Evaluate predictions", "Deploy the service"]
    ):
        summary = f"Practice how to {title.lower()} in the course project."
        if position == 0:
            summary = "https://example.com/" + "unbroken-syllabus-summary-url" * 12
        SharedModule.objects.create(
            curriculum=curriculum,
            position=position,
            slug=f"skill-{position}",
            title=title,
            summary=summary,
        )
    learner = User.objects.create_user(username="landing-learner")
    enrollment = Enrollment.objects.create(student=learner, course=cohort)
    submission = ProjectSubmission.objects.create(
        project=cohort.project_set.first(),
        student=learner,
        enrollment=enrollment,
        github_link="https://github.com/example/learner-project",
        # The inline gallery only shows passed work now (owner feedback: the
        # vote/score/pass badge was dropped, so every row shown here must
        # already have passed).
        passed=True,
    )
    # "See what people have built" shows only showcase-ready repositories
    # (live, high-confidence, validated title and summary).
    ProjectRepoEnrichment.objects.create(
        repo="example/learner-project",
        repo_lower="example/learner-project",
        title="Learner Prediction Service",
        card_summary="A deployed prediction service for a real dataset.",
        confidence="high",
        availability="live",
        showcase_ok=True,
    )
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    response = page.goto(f"{live_server.url}{reverse('course_family', args=[family.slug])}")
    assert response is not None and response.status == 200
    page.evaluate("document.fonts.ready")
    for theme in ("light", "dark"):
        if theme == "dark":
            page.locator("#dark-mode-toggle").click()
            expect(page.locator("body.dark-mode")).to_have_count(1)
        page.evaluate("scrollTo(0,0)")
        expect(page.locator(".course-hero-lede")).to_have_text(family.outcome)
        # The prerequisites answer "who it's for" in their own chapter,
        # after what the course teaches -- not a stage-card fact.
        expect(page.locator("#audience-heading")).to_have_text("Who it's for")
        expect(page.locator(".family-audience")).to_contain_text("Prerequisites")
        expect(page.locator(".family-audience")).to_contain_text(family.prerequisites)
        expect(page.locator(".family-prerequisites")).to_have_count(0)
        # The journey uses the shared three-stage cards include
        # (core/_stage_cards.html -> core/_stage_card.html), with only the
        # card grid breaking out to the wider landing shell width.
        journey = page.locator(".stage-cards .stage-card")
        expect(journey).to_have_count(3)
        # The cards carry no dashed-divider proof block any more -- the same
        # clean shape as the home page's climb cards.
        expect(page.locator(".journey-proof")).to_have_count(0)
        for card in range(3):
            # The description is the card's only paragraph.
            expect(journey.nth(card).locator(":scope > p")).to_have_count(1)
        for index, step in enumerate(family.progression):
            expect(journey.nth(index)).to_contain_text(step["heading"])
        expected_stem = "course-learning-dark" if theme == "dark" else "course-learning"
        if width >= 768:
            # A phone gets the title, lede and action; wider screens the drawing.
            expect(page.locator(".course-hero-art")).to_be_visible()
            visible_hero_art = page.locator(".course-hero-art img:visible")
            expect(visible_hero_art).to_have_count(1)
            hero_src = visible_hero_art.get_attribute("src")
            assert expected_stem in hero_src and ".webp" in hero_src
        else:
            expect(page.locator(".course-hero-art")).to_be_hidden()
        # The family's own scene is drawn once, by the hero: the stages draw
        # the shared journey artwork instead of repeating it.
        journey_art = page.locator(".stage-cards .stage-card img:visible")
        expect(journey_art).to_have_count(3)
        for index in range(3):
            source = journey_art.nth(index).get_attribute("src")
            assert "course-learning" not in source
        # Each stage carries its progressive numbered badge (1, 2, 3), so the
        # three stages read as a sequence.
        expect(page.locator(".stage-cards .stage-card .step-number")).to_have_count(3)
        # One "Program and schedule" list: the course start, four modules
        # (linked to their public module pages; a summary that is only a link
        # is not drawn as a summary) and the project with its own dates. No
        # separate Projects block.
        program = page.locator("section[aria-labelledby=course-program]")
        expect(program.locator(".steps-title")).to_have_count(6)
        expect(program.locator(".steps-module .steps-title a")).to_have_count(4)
        expect(program.locator(".steps-body")).to_have_count(3)
        expect(program.locator(".steps-project .steps-when")).to_have_count(1)
        expect(program.locator(".steps-attempt")).to_have_count(0)
        expect(page.locator("section[aria-labelledby=project-heading]")).to_have_count(0)
        audience = page.locator(".family-audience").bounding_box()
        value = page.locator(".family-transformation").bounding_box()
        routes = page.locator(".family-register").bounding_box()
        assert audience is not None and value is not None and routes is not None
        # 11-block landing rhythm: who it's for -> what you'll build ->
        # how the course works (two side-by-side cards).
        assert audience["y"] + audience["height"] <= value["y"]
        assert value["y"] + value["height"] <= routes["y"]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), page.evaluate(
            """() => [...document.querySelectorAll('main *')].filter(el => {
                const r = el.getBoundingClientRect(); return r.right > innerWidth;
            }).map(el => ({tag: el.tagName, class: el.className,
                          width: el.getBoundingClientRect().width}))"""
        )
        targets = page.locator(
            ".registration-hero-actions a, .family-register a, "
            ".family-proof-card h3 a, .family-proof-byline a, .family-proof > a"
        )
        for index in range(targets.count()):
            box = targets.nth(index).bounding_box()
            assert box is not None and box["height"] >= 44
        # Hero carries one primary action (open registration) plus a secondary
        # self-paced option; both are also repeated in the closing CTA.  The
        # page hosts the registration, so the action jumps to its section; a
        # self-paced course's action names its intent (#register-self_paced),
        # an anchor inside that section which presets the form's intent.
        registration_url = "#register-self_paced"
        expect(page.locator(f"section#register {registration_url}")).to_have_count(1)
        action = page.locator(".registration-hero-actions .cta-primary")
        expect(action).to_have_count(1)
        expect(action).to_have_attribute("href", registration_url)
        page.keyboard.press("Tab")
        action.focus()
        expect(action).to_be_focused()
        assert action.evaluate("el => parseFloat(getComputedStyle(el).outlineWidth)") >= 3
        assert action.bounding_box()["height"] >= 44
        registration = page.locator(f".family-register a[href='{registration_url}']")
        expect(registration).to_be_visible()
        expect(page.locator("section#register #registration-form-heading")).to_have_count(1)
        proof = page.locator(".family-proof-section .band-more a")
        family_gallery_url = f"{reverse('all_projects')}?course={family.slug}"
        expect(proof).to_have_attribute("href", family_gallery_url)
        # "cards like the rest of the cards - entire card clickable" (owner
        # feedback): the repository title link's ::after is the whole-card
        # overlay, rather than just the underlined repository text.
        proof_card = page.locator(".family-proof-card").first
        expect(proof_card).to_have_class(re.compile(r"\binteractive-card\b"))
        overlay_position = proof_card.evaluate(
            "el => getComputedStyle("
            "el.querySelector('.family-proof-card h3 a'), '::after').position"
        )
        assert overlay_position == "absolute"
        # The byline stays its own, separately reachable link above that
        # overlay (the same z-index treatment archive rows give a
        # .person-chip link inside their own whole-card link).
        byline_link = page.locator(".family-proof-byline a").first
        byline_z_index = byline_link.evaluate("el => getComputedStyle(el).zIndex")
        assert byline_z_index not in ("auto", "0")
        expect(byline_link).to_have_attribute(
            "href",
            reverse(
                "cohort_leaderboard_score_breakdown",
                kwargs={
                    "course_slug": family.slug,
                    "cohort_identifier": cohort.identifier,
                    "enrollment_id": enrollment.id,
                },
            ),
        )
        expect(page.locator(".family-proof-card h3 a").first).to_have_attribute(
            "href", submission.github_link
        )
    proof.click()
    expect(page).to_have_url(f"{live_server.url}{family_gallery_url}")


def _schedule_family(slug: str, *, dated: bool) -> Course:
    """A family whose running cohort has one past and one upcoming module deadline."""

    from datetime import timedelta

    from django.utils import timezone

    from courses.models import CohortSharedModule, Homework

    family = Course.objects.create(
        slug=slug, title="Schedule Zoomcamp", catalog_tools=["Python", "Docker"]
    )
    today = timezone.localdate()
    start = today - timedelta(days=30) if dated else today - timedelta(days=900)
    cohort = make_cohort(family, start.year, start_date=start)
    cohort.end_date = today + timedelta(days=60) if dated else start + timedelta(days=90)
    cohort.save(update_fields=["end_date"])
    curriculum = SharedCurriculum.objects.create(course=family)
    now = timezone.now() if dated else timezone.now() - timedelta(days=880)
    for position, (title, days) in enumerate(
        (
            ("Introduction to Machine Learning", -14),
            ("Machine Learning for Regression", -7),
            ("Kubernetes and TensorFlow Serving", 5),
        )
    ):
        module = SharedModule.objects.create(
            curriculum=curriculum,
            position=position,
            slug=f"m{position + 1}",
            title=title,
            summary="Frame the problem, train a model and serve it in a container.",
        )
        homework = Homework.objects.create(
            course=cohort,
            slug=f"hw{position + 1}",
            title=f"Homework {position + 1}: {title}",
            due_date=now + timedelta(days=days),
        )
        CohortSharedModule.objects.create(
            cohort=cohort, shared_module=module, position=position, terminal_homework=homework
        )
    for index in (1, 2):
        cohort.project_set.create(
            slug=f"capstone{index}",
            title=f"Capstone {index}",
            submission_due_date=now + timedelta(days=10 + 14 * index),
            peer_review_due_date=now + timedelta(days=17 + 14 * index),
        )
    return family


@pytest.mark.parametrize("width,height", [(1280, 900), (360, 780)])
@pytest.mark.parametrize("dated", [True, False])
def test_program_and_schedule_is_one_list_without_horizontal_scroll(
    page: Page, live_server, width: int, height: int, dated: bool
) -> None:
    family = _schedule_family(f"schedule-{int(dated)}-{width}", dated=dated)
    page.set_viewport_size({"width": width, "height": height})
    page.emulate_media(reduced_motion="reduce")
    response = page.goto(f"{live_server.url}{reverse('course_family', args=[family.slug])}")
    assert response is not None and response.status == 200

    program = page.locator("section[aria-labelledby=course-program]")
    expect(page.locator("#course-dates")).to_have_count(0)
    expect(page.locator("#project-heading")).to_have_count(0)
    when = program.locator(".steps-module .steps-when").first
    if dated:
        expect(program.locator("h2")).to_have_text("Program and schedule")
        expect(program.locator(".status-pill-live")).to_have_count(0)
        expect(program.locator(".is-next .steps-when-date .sr-only").first).to_contain_text(
            "Next deadline"
        )
        expect(program.locator(".is-next .steps-next")).to_have_count(0)
        expect(program.locator(".is-next .steps-title")).to_have_text(
            "Kubernetes and TensorFlow Serving"
        )
        expect(program.locator(".steps-milestone")).to_have_count(2)
        expect(program.locator(".steps-attempt")).to_have_count(0)
        expect(program.locator(".steps-project .steps-when")).to_be_visible()
        expect(program.locator(".steps-project .steps-badge")).to_have_text("")
        title = program.locator(".steps-module .steps-title").first.bounding_box()
        box = when.bounding_box()
        assert title is not None and box is not None
        if width >= 1000:
            # The date column sits beside the title.
            assert box["x"] > title["x"] + title["width"] - 1
        else:
            # A phone has no second column: the date is a chip under the title.
            assert box["y"] >= title["y"] + title["height"] - 1
    else:
        expect(program.locator("h2")).to_have_text("Program")
        expect(program.locator(".steps-when")).to_have_count(0)
        expect(program.locator(".steps-attempt")).to_have_count(0)
        expect(program.locator(".status-pill-live")).to_have_count(0)
        expect(program.locator(".steps-next")).to_have_count(0)
        expect(program.locator(".steps-project")).to_have_count(1)
    # An unnumbered badge (a milestone, a project) is the module's own lavender
    # disc with a dot, not a blank on the card colour (owner, 2026-12-11).
    fills = program.locator(".steps-badge").evaluate_all(
        "badges => badges.map((badge) => getComputedStyle(badge).backgroundColor)"
    )
    assert len(set(fills)) == 1
    rows = program.locator(".steps-item").evaluate_all(
        """items => items.map((item) => {
            const badge = item.querySelector('.steps-badge');
            const link = item.querySelector('.steps-title a');
            const title = item.querySelector('.steps-title');
            const body = item.querySelector('.steps-body');
            const next = body && body.nextElementSibling;
            const gapEl = next && next.classList.contains('steps-when') ? next : null;
            const badgeRect = badge ? badge.getBoundingClientRect() : null;
            const textEl = link || title;
            let textRect = null;
            if (textEl) {
                const range = document.createRange();
                range.selectNodeContents(textEl);
                const rects = range.getClientRects();
                textRect = rects.length ? rects[0] : textEl.getBoundingClientRect();
            }
            const delta = badgeRect && textRect ?
                (badgeRect.top + badgeRect.height / 2) -
                (textRect.top + textRect.height / 2) : null;
            const linkHeight = link ? link.getBoundingClientRect().height : 44;
            const dot = badge && badge.textContent.trim() === '' ?
                parseFloat(getComputedStyle(badge, '::before').width) : null;
            const gap = gapEl && body ?
                gapEl.getBoundingClientRect().top - body.getBoundingClientRect().bottom : null;
            return [delta, linkHeight, dot, gap];
        })"""
    )
    for delta, link_height, dot, gap in rows:
        assert abs(delta) < 3, f"badge/text centre delta {delta}"
        assert link_height >= 44, f"link height {link_height}"
        if dot is not None:
            assert 0 < dot <= 7, f"dot width {dot}"
        if width == 360 and gap is not None:
            assert gap >= 7, f"gap {gap}"
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    for row in range(program.locator(".steps-item").count()):
        box = program.locator(".steps-item").nth(row).bounding_box()
        assert box is not None and box["x"] + box["width"] <= width
