from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import Page, expect

from accounts.models import User
from courses.models import (
    Cohort,
    CohortSharedModule,
    Course,
    CourseRegistration,
    CurriculumFormat,
    Homework,
    HomeworkState,
    Project,
    ProjectState,
    RegistrationCampaign,
    SharedCurriculum,
    SharedModule,
)
from playwright_tests.accessibility_support import target_size_issues
from playwright_tests.course_catalog_contract import assert_copied_course_catalog_link

pytestmark = [pytest.mark.django_db(transaction=True)]

CMP_SOURCE_COMMIT = "98a235283904b4ef9ad29e196298540756cf1bcc"
# The courses index left the byte-exact CMP copy with the design system rebuild (issue #179);
# its digest is now recorded in _docs/adoption/course-platform/integration-patched-files.tsv
# and asserted by core/tests/test_course_platform_adoption.py.
REPO_ROOT = Path(__file__).resolve().parents[1]
COURSE_LIST_TEMPLATE = REPO_ROOT / "courses/templates/courses/course_list.html"
CATALOG_HEADING = "Course catalogue"
SCREENSHOTS = Path(".tmp/screenshots/issue-128-owner-remediation")
VIEWPORTS = (
    ({"width": 1440, "height": 900}, "desktop"),
    ({"width": 390, "height": 844}, "mobile"),
)

ACTIVE_COURSE = {
    "title": "Synthetic CMP Active Course",
    "slug": "synthetic-cmp-active-course",
    "description": "Build a deterministic project through practical assignments and peer review.",
    "start_date": "2026-08-03",
    "end_date": "2026-10-05",
}
REGISTRATION_COURSE = {
    "title": "Synthetic CMP Registration Course",
    "slug": "synthetic-cmp-registration-course",
    "description": "Prepare for a deterministic upcoming course.",
    "start_date": "2099-01-12",
    "end_date": "2099-03-16",
    "registration_url": "https://example.invalid/register",
}
ARCHIVED_COURSE = {
    "title": "Synthetic CMP Archive Course 2024",
    "slug": "synthetic-cmp-archive-course-2024",
    "description": "Review a deterministic completed course.",
    "finished": True,
}

REGISTRATION_CAMPAIGN = {
    "slug": "synthetic-cmp-registration",
    "title": "Machine Learning Zoomcamp",
    "edition_label": "2026 cohort",
    "marketing_markdown": "Learn machine learning engineering in a free online course.",
    # A deterministic 600x282 image exercises the same intrinsic dimensions as
    # the production CMP registration hero without introducing an external test
    # request or a binary fixture.
    "hero_image_url": (
        "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' "
        "width='600' height='282'%3E%3Crect width='600' height='282' "
        "fill='slateblue'/%3E%3C/svg%3E"
    ),
}


@pytest.fixture
def cmp_course_catalog() -> dict[str, Cohort]:
    return {
        "active": Cohort.objects.create(**ACTIVE_COURSE),
        "registration": Cohort.objects.create(**REGISTRATION_COURSE),
        "archived": Cohort.objects.create(**ARCHIVED_COURSE),
    }


@pytest.fixture
def cmp_registration_campaign(settings) -> RegistrationCampaign:
    del settings  # No registered-source configuration to thread through any more.
    course = Cohort.objects.create(
        title="Machine Learning Zoomcamp 2026",
        slug="synthetic-cmp-registration-course-2026",
        description="A deterministic registration layout fixture.",
    )
    return RegistrationCampaign.objects.create(
        current_course=course,
        registration_baseline_cohort=course,
        registration_baseline_count=1,
        **REGISTRATION_CAMPAIGN,
    )


def _assert_no_horizontal_overflow(page: Page) -> None:
    overflow = page.evaluate(
        """() => ({
          innerWidth: window.innerWidth,
          scrollWidth: document.documentElement.scrollWidth,
          mainRight: document.querySelector('main').getBoundingClientRect().right,
        })"""
    )
    assert overflow["scrollWidth"] <= overflow["innerWidth"], overflow
    assert overflow["mainRight"] <= overflow["innerWidth"] + 1, overflow


def _assert_local_page_assets(page: Page, origin: str) -> None:
    assets = page.evaluate(
        """() => [...document.querySelectorAll('link[rel="stylesheet"], script[src]')]
          .map(node => node.href || node.src)"""
    )
    assert assets
    assert all(asset.startswith(f"{origin}/static/") for asset in assets), assets


def _assert_design_breadcrumb_trail(page: Page, *, levels: int) -> None:
    """The design system trail: linked ancestors, a real target on each, text where you are.

    The adopted shell drew a compact crumb row and made the current page a link too.
    Design system (issue #179) states the opposite contract: every ancestor is a link with a
    real target, and the current page is plain text on ``li[aria-current="page"]``.

    The trail was later quietened, because at body size in saturated indigo it competed
    with the heading under it.  Its links now carry the 2rem height a dense inline trail
    wants rather than the 2.75rem a control carries; 32px still clears the 24px WCAG 2.2
    AA target-size floor.  The trail is allowed to wrap onto a second row on a phone, so
    this asserts the levels, the link/text split and the target floor rather than a
    single-line geometry.

    ``levels`` is how many crumbs the page names, so a trail that gains a level — the
    registration page split "<course> registration" into the course and the page — is
    read as the new shape rather than silently satisfying a two-level assertion.
    """

    geometry = page.locator(".breadcrumbs li").evaluate_all(
        """nodes => nodes.map(node => {
          const link = node.querySelector('a');
          return {
            isLink: link !== null,
            linkHeight: link ? link.getBoundingClientRect().height : 0,
            current: node.getAttribute('aria-current'),
            text: node.textContent.trim(),
          };
        })"""
    )
    assert len(geometry) == levels, geometry
    *ancestors, current = geometry
    for ancestor in ancestors:
        assert ancestor["isLink"] and ancestor["current"] is None, geometry
        assert ancestor["linkHeight"] + 0.5 >= 32, geometry
    assert not current["isLink"] and current["current"] == "page", geometry
    assert current["text"], geometry


def _write_attribution_evidence() -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    evidence = {
        "cmp_source_commit": CMP_SOURCE_COMMIT,
        "course_list_sha256": hashlib.sha256(COURSE_LIST_TEMPLATE.read_bytes()).hexdigest(),
        "fixture": [ACTIVE_COURSE, REGISTRATION_COURSE, ARCHIVED_COURSE],
        "template": "courses/templates/courses/course_list.html",
        "viewports": [viewport for viewport, _suffix in VIEWPORTS],
    }
    (SCREENSHOTS / "cmp-parity-attribution.json").write_text(
        json.dumps(evidence, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _dark_mode_toggle(page: Page):
    """Return the page's theme control, whichever shell drew it.

    The adopted catalogue shell labels it "Toggle dark mode"; the design system course page
    (issue #179) labels it by the mode it switches to.  Both are a single button with a
    pressed state, which is what the assertions below actually depend on.
    """

    toggle = page.locator("button#dark-mode-toggle")
    expect(toggle).to_have_count(1)
    assert toggle.get_attribute("aria-label") or toggle.inner_text().strip()
    return toggle


def _capture_dark_mode(page: Page, path: Path) -> None:
    dark_mode = _dark_mode_toggle(page)
    dark_mode.click()
    expect(page.locator("body.dark-mode")).to_have_count(1)
    expect(dark_mode).to_have_attribute("aria-pressed", "true")
    _assert_no_horizontal_overflow(page)
    page.screenshot(path=path, full_page=True)


def _capture_design_dark_mode(page: Page, path: Path) -> None:
    """Design system pages carry their own compact "Dark"/"Light" masthead toggle."""

    dark_mode = page.locator("#dark-mode-toggle")
    dark_mode.click()
    expect(page.locator("body.dark-mode")).to_have_count(1)
    expect(dark_mode).to_have_attribute("aria-pressed", "true")
    _assert_no_horizontal_overflow(page)
    page.screenshot(path=path, full_page=True)


def _assert_registration_hero_is_contained(page: Page) -> dict[str, float]:
    """The campaign artwork stays inside its own column, whatever size it arrives at.

    The image is taken from the page's main landmark: the design system rebuild (issue #179)
    puts the hero artwork in the hero band and the register card in a band of its own, so
    the two no longer share a parent element.  What is asserted is unchanged — the loaded
    image is bounded by the column it sits in and the page does not scroll sideways.
    """

    geometry = page.locator("main").evaluate(
        """main => {
          const image = main.querySelector('img[alt=""]');
          const parent = image.parentElement;
          const imageRect = image.getBoundingClientRect();
          const parentRect = parent.getBoundingClientRect();
          return {
            imageHeight: imageRect.height,
            imageLeft: imageRect.left,
            imageNaturalHeight: image.naturalHeight,
            imageNaturalWidth: image.naturalWidth,
            imageRight: imageRect.right,
            imageWidth: imageRect.width,
            parentLeft: parentRect.left,
            parentRight: parentRect.right,
            scrollWidth: document.documentElement.scrollWidth,
            viewportWidth: window.innerWidth,
          };
        }"""
    )
    assert geometry["imageNaturalWidth"] == 600, geometry
    assert geometry["imageNaturalHeight"] == 282, geometry
    assert geometry["imageWidth"] > 0 and geometry["imageHeight"] > 0, geometry
    assert geometry["imageLeft"] >= geometry["parentLeft"] - 1, geometry
    assert geometry["imageRight"] <= geometry["parentRight"] + 1, geometry
    assert geometry["scrollWidth"] <= geometry["viewportWidth"], geometry
    return geometry


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.full
def test_database_course_catalog_renders_the_design_system_index(
    page: Page,
    live_server,
    cmp_course_catalog: dict[str, Cohort],
    viewport: dict[str, int],
    suffix: str,
) -> None:
    _write_attribution_evidence()
    page.set_viewport_size(viewport)
    bad_responses: list[str] = []
    page.on(
        "response",
        lambda response: (
            bad_responses.append(f"{response.status} {response.url}")
            if response.status >= 400
            else None
        ),
    )

    catalog = page.goto(f"{live_server.url}/courses", wait_until="networkidle")
    assert catalog is not None and catalog.status == 200
    expect(
        page.get_by_role("heading", name="Learn data skills. For free. Together.")
    ).to_be_visible()
    expect(page.locator("main .courses-hero")).to_have_count(1)
    expect(page.locator("main #courses")).to_have_count(1)
    expect(page.locator("head style")).to_have_count(1)
    assert page.locator('link[rel="stylesheet"]:not([href*="/core/css/"])').count() == 0
    expect(page.get_by_role("heading", name=CATALOG_HEADING, exact=True)).to_be_visible()
    expect(page.locator("#course-families-heading")).to_have_count(0)
    expect(page.get_by_text("No active cohort coursework right now.", exact=True)).to_have_count(0)
    course_links = {
        role: assert_copied_course_catalog_link(
            page,
            path=reverse("course_family", kwargs={"course_slug": course.course.slug}),
            title=course.course.title,
        )
        for role, course in cmp_course_catalog.items()
    }
    archived_link = course_links["archived"]
    # The finished-course row now names its own destination instead of wrapping a whole card.
    expect(
        page.get_by_role("link", name=cmp_course_catalog["archived"].course.title, exact=True)
    ).to_have_count(1)
    expect(archived_link.locator("xpath=ancestor::article[@role='link']")).to_have_count(0)
    # Every state is one consistent family card in the unified catalogue.
    expect(
        page.locator("#courses").get_by_role(
            "link", name=cmp_course_catalog["archived"].course.title, exact=True
        )
    ).to_have_count(1)
    # All cards are keyboard-accessible whole-card destinations.
    # Their title anchors are the only semantic targets and stretch over each card.
    course_cards = page.locator("#courses article.card")
    assert course_cards.count() == 3
    assert page.locator("#courses article.card.stretched-card-link").count() == 3
    assert page.locator("#courses article[role='link']").count() == 0
    card_order = [text.strip() for text in page.locator("#courses h3").all_text_contents()]
    # Registration-ready families lead, then active and archived families follow.
    assert card_order == [
        cmp_course_catalog["registration"].course.title,
        cmp_course_catalog["active"].course.title,
        cmp_course_catalog["archived"].course.title,
    ]
    expect(
        page.locator("nav[aria-label='Primary navigation'] a[aria-current='page']")
    ).to_have_text("Courses")
    if suffix == "mobile":
        # One-line phone masthead (issue #179): "Log in" lives in the navigation
        # panel below 40rem, one tap behind the labelled Menu toggle.
        menu_toggle = page.get_by_role("button", name="Menu")
        menu_toggle.click()
        expect(page.get_by_role("link", name="Log in", exact=True)).to_be_visible()
        page.keyboard.press("Escape")
        expect(menu_toggle).to_have_attribute("aria-expanded", "false")
    else:
        expect(page.get_by_role("link", name="Log in", exact=True)).to_be_visible()
    expect(page.locator('link[rel="canonical"]')).to_have_attribute(
        "href", "https://datatalks.club/courses"
    )
    _assert_local_page_assets(page, live_server.url)
    _assert_no_horizontal_overflow(page)
    expect(page.locator("body")).not_to_contain_text("Traceback")
    expect(page.locator("body")).not_to_contain_text("Page not found")
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"course-catalog-cmp-{suffix}.png", full_page=True)

    _capture_design_dark_mode(page, SCREENSHOTS / f"course-catalog-cmp-dark-{suffix}.png")
    page.locator("#dark-mode-toggle").click()
    expect(page.locator("body.dark-mode")).to_have_count(0)
    page.reload(wait_until="networkidle")

    page.keyboard.press("Tab")
    expect(page.locator(".skip-link")).to_be_focused()
    page.keyboard.press("Enter")
    expect(page.locator("#main-content")).to_be_focused()
    detail_path = reverse(
        "course_family",
        kwargs={"course_slug": cmp_course_catalog["active"].course.slug},
    )
    # The title is the card's one native destination.
    active_link = page.locator(f'#courses a[href="{detail_path}"]').first
    active_link.focus()
    expect(active_link).to_be_focused()
    assert active_link.evaluate(
        "node => { const style = getComputedStyle(node); "
        "return style.outlineStyle !== 'none' || style.boxShadow !== 'none'; }"
    )
    page.keyboard.press("Enter")
    expect(page).to_have_url(f"{live_server.url}{detail_path}")
    expect(
        page.get_by_role("heading", level=1, name=ACTIVE_COURSE["title"], exact=True)
    ).to_be_visible()
    # Cohort editions belong to the LMS layer and are hidden from anonymous
    # visitors on the public course landing page.
    expect(page.get_by_role("heading", name="Cohort editions", exact=True)).to_have_count(0)
    _assert_no_horizontal_overflow(page)
    page.screenshot(path=SCREENSHOTS / f"course-detail-cmp-{suffix}.png", full_page=True)

    _capture_dark_mode(page, SCREENSHOTS / f"course-detail-cmp-dark-{suffix}.png")

    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 2})
    expect(page.locator("main h1")).to_be_visible()
    assert page.evaluate("visualViewport.scale") == 2
    _assert_no_horizontal_overflow(page)
    cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})
    assert bad_responses == []


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.full
def test_registration_breadcrumb_matches_cmp_without_losing_target_spacing(
    page: Page,
    live_server,
    settings,
    cmp_registration_campaign: RegistrationCampaign,
    viewport: dict[str, int],
    suffix: str,
) -> None:
    settings.REGISTRATION_ON_COURSE_PAGE = False
    page.set_viewport_size(viewport)
    bad_responses: list[str] = []
    page.on(
        "response",
        lambda response: (
            bad_responses.append(f"{response.status} {response.url}")
            if response.status >= 400
            else None
        ),
    )
    registration_path = reverse(
        "registration_campaign",
        kwargs={"campaign_slug": cmp_registration_campaign.slug},
    )

    response = page.goto(f"{live_server.url}{registration_path}", wait_until="networkidle")

    assert response is not None and response.status == 200
    # Exact match: the page also carries an sr-only "About {title}" section
    # heading, which a substring lookup would resolve as a second heading.
    expect(
        page.get_by_role("heading", name=cmp_registration_campaign.title, exact=True)
    ).to_be_visible()
    breadcrumb = page.get_by_role("navigation", name="Breadcrumb")
    expect(breadcrumb.get_by_role("link", name="Courses", exact=True)).to_be_visible()
    # One level per crumb.  "<title> registration" used to be a single crumb, which wrote
    # the course this form registers for into the trail as text instead of as the link
    # back to it.  The course is its own level now, and "Registration" — the one thing
    # the heading below does not say — is the page.
    expect(
        breadcrumb.get_by_role("link", name="Machine Learning Zoomcamp", exact=True)
    ).to_be_visible()
    expect(
        breadcrumb.get_by_role(
            "link",
            name=f"{cmp_registration_campaign.title} registration",
            exact=True,
        )
    ).to_have_count(0)
    current = page.locator(".breadcrumbs li[aria-current='page']")
    expect(current).to_have_count(1)
    # Design system leaves the page you are on as text, so the last level is read, not linked.
    expect(current).to_have_text("Registration")
    expect(current.get_by_role("link")).to_have_count(0)
    expect(page.get_by_text("1 already registered for 2026 cohort", exact=True)).to_be_visible()
    _assert_design_breadcrumb_trail(page, levels=3)
    assert target_size_issues(page, f"registration-{suffix}") == []
    _assert_local_page_assets(page, live_server.url)
    _assert_no_horizontal_overflow(page)
    assert bad_responses == []
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"registration-cmp-{suffix}.png", full_page=True)

    _capture_dark_mode(page, SCREENSHOTS / f"registration-cmp-dark-{suffix}.png")
    # The design system masthead labels the toggle by the mode it switches to, so the control
    # is taken by its stable id rather than by the copied shell's "Toggle dark mode" name.
    page.locator("#dark-mode-toggle").click()
    expect(page.locator("body.dark-mode")).to_have_count(0)

    cdp = page.context.new_cdp_session(page)
    cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 2})
    assert page.evaluate("visualViewport.scale") == 2
    _assert_design_breadcrumb_trail(page, levels=3)
    _assert_no_horizontal_overflow(page)
    page.screenshot(
        path=SCREENSHOTS / f"registration-cmp-zoom-{suffix}.png",
        full_page=True,
    )
    cdp.send("Emulation.setPageScaleFactor", {"pageScaleFactor": 1})


@pytest.mark.full
def test_registration_pages_emit_exact_production_canonicals(
    page: Page,
    live_server,
    settings,
    cmp_registration_campaign: RegistrationCampaign,
) -> None:
    # The standalone campaign page (still served for a campaign with no course
    # page, and whenever the course-page registration is switched off).
    settings.REGISTRATION_ON_COURSE_PAGE = False
    # A registration page's canonical is its course family page.
    family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
    cohort = cmp_registration_campaign.current_course
    cohort.course = family
    cohort.save(update_fields=["course"])
    campaigns = [
        RegistrationCampaign.objects.create(
            slug="ml-zoomcamp",
            title="Machine Learning Zoomcamp",
            current_course=cmp_registration_campaign.current_course,
        ),
        RegistrationCampaign.objects.create(
            slug="ai-dev-tools",
            title="AI Dev Tools Zoomcamp",
            current_course=cmp_registration_campaign.current_course,
        ),
    ]

    for campaign in campaigns:
        registration_path = reverse(
            "registration_campaign",
            kwargs={"campaign_slug": campaign.slug},
        )
        response = page.goto(
            f"{live_server.url}{registration_path}?utm_source=canonical-test",
            wait_until="networkidle",
        )

        assert response is not None and response.status == 200
        assert response.headers["x-robots-tag"] == "noindex, nofollow"
        canonical = page.locator('link[rel="canonical"]')
        expect(canonical).to_have_count(1)
        expect(canonical).to_have_attribute("href", "https://datatalks.club/courses/ml-zoomcamp")
        assert page.locator('link[rel="canonical"][href^="https://web.dtcdev.click/"]').count() == 0
        assert page.locator('link[rel="canonical"][href*="/register/"]').count() == 0


@pytest.mark.parametrize("viewport_width", (320, 390, 414))
@pytest.mark.full
def test_registration_hero_fits_loaded_image_without_javascript(
    browser,
    live_server,
    settings,
    cmp_registration_campaign: RegistrationCampaign,
    viewport_width: int,
) -> None:
    settings.REGISTRATION_ON_COURSE_PAGE = False
    context = browser.new_context(
        java_script_enabled=False,
        viewport={"width": viewport_width, "height": 844},
        color_scheme="light",
        reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        registration_path = reverse(
            "registration_campaign",
            kwargs={"campaign_slug": cmp_registration_campaign.slug},
        )
        response = page.goto(f"{live_server.url}{registration_path}", wait_until="networkidle")
        assert response is not None and response.status == 200
        expect(page.locator("html.no-js")).to_have_count(1)
        # An anonymous visitor gets the new visitor's one form; the panel is
        # what the hero has to sit above either way.
        expect(page.locator('[data-registration-state="new_visitor"]')).to_have_count(1)
        geometry = _assert_registration_hero_is_contained(page)
        assert (
            abs(
                geometry["imageWidth"] / geometry["imageHeight"]
                - geometry["imageNaturalWidth"] / geometry["imageNaturalHeight"]
            )
            < 0.01
        ), geometry

        # Keep the overflow assertion fail-closed: an intentionally broken
        # presentation rule must be observable before the page is restored.
        mutated = page.locator("img[alt='']").evaluate(
            """image => {
              image.style.maxWidth = 'none';
              image.style.minWidth = '600px';
              image.style.width = '600px';
              image.style.position = 'relative';
              image.style.left = '600px';
              const rect = image.getBoundingClientRect();
              return {
                imageRight: rect.right,
                scrollWidth: document.documentElement.scrollWidth,
                viewportWidth: window.innerWidth,
              };
            }"""
        )
        assert (
            mutated["scrollWidth"] > mutated["viewportWidth"]
            or mutated["imageRight"] > mutated["viewportWidth"]
        ), mutated
        page.reload(wait_until="networkidle")
        _assert_registration_hero_is_contained(page)
        page.screenshot(
            path=Path(".tmp/screenshots/issue-134") / f"registration-no-js-{viewport_width}.png",
            full_page=True,
        )
    finally:
        context.close()


@pytest.mark.core
@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.parametrize("email_confirmed", [False, True], ids=["pending", "confirmed"])
def test_registration_hero_fits_success_state_without_javascript(
    browser,
    live_server,
    settings,
    cmp_registration_campaign: RegistrationCampaign,
    viewport: dict[str, int],
    suffix: str,
    email_confirmed: bool,
) -> None:
    settings.REGISTRATION_ON_COURSE_PAGE = False
    user = User.objects.create_user(
        username="cmp-registration-success",
        email="synthetic-success@example.invalid",
        password="test-password",
    )
    CourseRegistration.objects.create(
        campaign=cmp_registration_campaign,
        course=cmp_registration_campaign.current_course,
        user=user,
        email=user.email,
        name="Synthetic Student",
        country="Germany",
        region="Europe",
        role="data_engineer",
        accepted_newsletter=True,
        email_confirmed=email_confirmed,
    )
    client = Client()
    client.force_login(user)
    session_cookie = client.cookies["sessionid"]

    context = browser.new_context(
        java_script_enabled=False,
        viewport=viewport,
        color_scheme="light",
        reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        page.context.add_cookies(
            [{"name": "sessionid", "value": session_cookie.value, "url": live_server.url}]
        )
        registration_path = reverse(
            "registration_campaign",
            kwargs={"campaign_slug": cmp_registration_campaign.slug},
        )
        response = page.goto(f"{live_server.url}{registration_path}", wait_until="networkidle")
        assert response is not None and response.status == 200
        heading = (
            "You are already registered"
            if email_confirmed
            else "Check your inbox to finish registering"
        )
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        expect(page.locator("[data-pending-confirmation]")).to_have_count(
            0 if email_confirmed else 1
        )
        if not email_confirmed:
            pending = page.locator("[data-pending-confirmation]")
            expect(pending.get_by_text(user.email, exact=True)).to_be_visible()
            expect(pending).to_contain_text(
                "You MUST click the confirmation link in that email to complete your registration."
            )
            expect(
                pending.get_by_role("button", name="Didn't get it? Resend the email")
            ).to_be_visible()
            # The address is the account's: the way out is "Not you? Log out",
            # not a corrected-address form.
            expect(pending.get_by_role("link", name="Log out")).to_be_visible()
            expect(pending.get_by_label("Corrected email address")).to_have_count(0)
        expect(page.locator(".registration-panel form[data-registration-form]")).to_have_count(0)
        _assert_registration_hero_is_contained(page)
    finally:
        context.close()


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.full
def test_no_database_course_catalog_uses_the_design_system_empty_state(
    page: Page,
    live_server,
    viewport: dict[str, int],
    suffix: str,
) -> None:
    assert not Cohort.objects.exists()
    page.set_viewport_size(viewport)

    catalog = page.goto(f"{live_server.url}/courses", wait_until="networkidle")

    assert catalog is not None and catalog.status == 200
    expect(page.locator("main .courses-hero")).to_have_count(1)
    expect(page.locator("main #courses")).to_have_count(1)
    expect(page.get_by_role("heading", name=CATALOG_HEADING, exact=True)).to_be_visible()
    expect(page.get_by_text("No active courses right now.", exact=True)).to_be_visible()
    expect(page.get_by_text("Data Engineering Zoomcamp 2026", exact=True)).to_have_count(0)
    expect(page.locator("#course-families-heading")).to_have_count(0)
    expect(page.get_by_text("No active cohort coursework right now.", exact=True)).to_have_count(0)
    _assert_local_page_assets(page, live_server.url)
    _assert_no_horizontal_overflow(page)
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"course-catalog-empty-{suffix}.png", full_page=True)
    _capture_design_dark_mode(page, SCREENSHOTS / f"course-catalog-empty-dark-{suffix}.png")

    # The homepage catalogue reads the same database as /courses (issue #307), so the
    # same empty database must give it the same designed empty state rather than a 500.
    # The capture above left the shared dark-mode preference set; clear it so the
    # homepage loads light and its own toggle is what switches it.
    page.evaluate("localStorage.removeItem('darkMode')")
    home = page.goto(f"{live_server.url}/", wait_until="networkidle")
    assert home is not None and home.status == 200
    expect(page.locator("[data-featured-course]")).to_have_count(0)
    expect(page.locator(".course-card")).to_have_count(0)
    expect(page.locator("#catalog-scroller")).to_have_count(0)
    expect(page.get_by_text("No free courses right now.", exact=True)).to_be_visible()
    _assert_no_horizontal_overflow(page)
    page.screenshot(path=SCREENSHOTS / f"home-catalog-empty-{suffix}.png", full_page=True)
    _capture_design_dark_mode(page, SCREENSHOTS / f"home-catalog-empty-dark-{suffix}.png")

    missing_detail = page.goto(f"{live_server.url}/courses/de-zoomcamp/2026")
    assert missing_detail is not None and missing_detail.status == 404
    expect(page.get_by_role("heading", name="Page not found")).to_be_visible()
    expect(page.locator('link[rel="canonical"]')).to_have_count(0)


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.full
def test_database_backed_empty_catalog_keeps_the_design_system_empty_composition(
    page: Page,
    live_server,
    viewport: dict[str, int],
    suffix: str,
) -> None:
    Cohort.objects.create(
        title="Synthetic hidden course",
        slug="synthetic-hidden-course",
        description="A deterministic hidden course.",
        visible=False,
    )
    page.set_viewport_size(viewport)

    catalog = page.goto(f"{live_server.url}/courses", wait_until="networkidle")

    assert catalog is not None and catalog.status == 200
    expect(page.locator("main .courses-hero")).to_have_count(1)
    expect(page.locator("main #courses")).to_have_count(1)
    expect(page.get_by_text("No active courses right now.", exact=True)).to_be_visible()
    expect(page.locator("[data-course-row]")).to_have_count(0)
    expect(page.get_by_text("Data Engineering Zoomcamp 2026", exact=True)).to_have_count(0)
    _assert_local_page_assets(page, live_server.url)
    _assert_no_horizontal_overflow(page)
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / f"course-catalog-hidden-{suffix}.png", full_page=True)
    _capture_design_dark_mode(page, SCREENSHOTS / f"course-catalog-hidden-dark-{suffix}.png")


@pytest.mark.parametrize(("viewport", "suffix"), VIEWPORTS)
@pytest.mark.core
def test_shared_module_cohort_displays_projects_section_desktop_and_mobile(
    page: Page,
    live_server,
    viewport: dict[str, int],
    suffix: str,
) -> None:
    now = timezone.now()
    family = Course.objects.create(
        slug="ml-zoomcamp-pw",
        title="Machine Learning Zoomcamp",
    )
    cohort = Cohort.objects.create(
        course=family,
        slug="ml-zoomcamp-pw-2026",
        year=2026,
        title="Machine Learning Zoomcamp 2026",
        description="Build machine learning projects.",
        curriculum_format=CurriculumFormat.SHARED,
    )
    hw = Homework.objects.create(
        course=cohort,
        slug="homework-1",
        title="Homework 1",
        description="First homework.",
        due_date=now + timedelta(days=3),
        state=HomeworkState.OPEN.value,
    )
    curriculum = SharedCurriculum.objects.create(course=family)
    shared_module = SharedModule.objects.create(
        curriculum=curriculum,
        position=10,
        slug="intro",
        title="Introduction to Machine Learning",
    )
    CohortSharedModule.objects.create(
        cohort=cohort,
        shared_module=shared_module,
        position=10,
        terminal_homework=hw,
    )
    Project.objects.create(
        course=cohort,
        slug="midterm",
        title="Midterm Project",
        state=ProjectState.PEER_REVIEWING.value,
        submission_due_date=now - timedelta(days=5),
        peer_review_due_date=now + timedelta(days=4),
    )
    Project.objects.create(
        course=cohort,
        slug="capstone1",
        title="Capstone 1",
        state=ProjectState.CLOSED.value,
        submission_due_date=now + timedelta(days=28),
        peer_review_due_date=now + timedelta(days=35),
    )
    Project.objects.create(
        course=cohort,
        slug="capstone2",
        title="Capstone 2",
        state=ProjectState.COLLECTING_SUBMISSIONS.value,
        submission_due_date=now + timedelta(days=42),
        peer_review_due_date=now + timedelta(days=49),
    )

    page.set_viewport_size(viewport)
    cohort_path = reverse("cohort", args=[family.slug, cohort.identifier])
    response = page.goto(f"{live_server.url}{cohort_path}", wait_until="networkidle")

    assert response is not None and response.status == 200
    expect(page.locator("#curriculum-flow-heading")).to_be_visible()
    projects_section = page.locator('section[aria-labelledby="projects-heading"]')
    expect(projects_section).to_be_visible()
    expect(page.locator("#projects-heading")).to_have_text("Projects")

    midterm_link = projects_section.get_by_role("link", name="Midterm Project")
    expect(midterm_link).to_be_visible()
    expect(midterm_link).to_have_attribute(
        "href",
        reverse("cohort_projects_eval", args=[family.slug, cohort.identifier, "midterm"]),
    )
    expect(projects_section.get_by_text("Capstone 1", exact=True)).to_be_visible()
    capstone2_link = projects_section.get_by_role("link", name="Capstone 2")
    expect(capstone2_link).to_be_visible()
    expect(capstone2_link).to_have_attribute(
        "href",
        reverse("cohort_project", args=[family.slug, cohort.identifier, "capstone2"]),
    )
    _assert_no_horizontal_overflow(page)
    out_dir = Path(".tmp/screenshots/mlz-projects-section")
    out_dir.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=out_dir / f"shared-cohort-projects-{suffix}.png", full_page=True)
