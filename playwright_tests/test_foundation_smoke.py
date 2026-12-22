import re
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, ViewportSize, expect

from content import catalogue, wiki_reader
from content.docs_reader import docs_assets
from content.podcast_content import podcast_seasons
from events.queries import published_event_records
from playwright_tests.navigation_support import primary_navigation_link

pytestmark = [pytest.mark.smoke, pytest.mark.django_db(transaction=True)]

SCREENSHOTS = Path(".tmp/screenshots/issue-105")
PODCAST_SCREENSHOTS = Path(".tmp/screenshots/issue-132")
EVENT_DESCRIPTION_SCREENSHOTS = Path(".tmp/screenshots/issue-131")
FEATURED_EVENT_TITLE = "AI Dev Tools Zoomcamp 2026 Course Launch"
# The reviewed events fixture credits that event to the `synthetic-rich-profile`
# person record under a display name of its own, and the profile page is headed
# by the person record's title, so the credit and the heading are two strings.
FEATURED_SPEAKER_PATH = "/people/synthetic-rich-profile.html"
FEATURED_SPEAKER_NAME = "Synthetic O'Speaker"
FEATURED_SPEAKER_TITLE = "Synthetic Rich Profile"
HOME_HEADING = "Free courses and a community for learning data and AI"
CLIMB_HEADING = "Three stages of a course"
PODCAST_HEADING = "Podcast"
# "Events" is the navigation label and the page title; the index leads with this headline.
EVENTS_HEADING = "Events"


def _podcast_episode() -> dict:
    """One published episode, read from the catalogue rather than named."""

    return catalogue.podcasts()[0]


def _featured_event() -> dict:
    """Resolve the DB-backed featured event row once test data exists."""

    return next(
        event for event in published_event_records() if event["title"] == FEATURED_EVENT_TITLE
    )


def _featured_event_path() -> str:
    """Resolve the DB-backed numeric event URL once test data exists."""

    return _featured_event()["public_path"]


def _shot(page: Page, name: str, *, full_page: bool = False) -> None:
    SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=SCREENSHOTS / name, full_page=full_page)


def _podcast_shot(page: Page, name: str) -> None:
    preferences = page.get_by_role("dialog", name="Optional analytics")
    if preferences.is_visible():
        preferences.get_by_role("button", name="Keep analytics off").click()
    PODCAST_SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=PODCAST_SCREENSHOTS / name, full_page=True)


def _event_description_shot(page: Page, name: str) -> None:
    EVENT_DESCRIPTION_SCREENSHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=EVENT_DESCRIPTION_SCREENSHOTS / name, full_page=True)


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [({"width": 1280, "height": 800}, "desktop"), ({"width": 390, "height": 844}, "mobile")],
)
def test_public_home_and_hubs(
    page: Page,
    live_server,
    homepage_course_catalog: None,
    viewport: ViewportSize,
    suffix: str,
) -> None:
    page.set_viewport_size(viewport)
    origin = live_server.url
    response = page.goto(origin)
    assert response is not None and response.status == 200
    expect(page).to_have_title("DataTalks.Club — free courses for data and AI engineers")
    expect(page.get_by_role("heading", name=HOME_HEADING)).to_be_visible()
    expect(page.get_by_role("heading", name=CLIMB_HEADING, exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Events", exact=True)).to_be_visible()
    # The heading reads "From the podcast" once the shown episode is over 30 days old.
    expect(
        page.get_by_role("heading", name=re.compile(r"^(Latest podcast episode|From the podcast)$"))
    ).to_be_visible()
    expect(page.get_by_role("heading", name="Latest article", exact=True)).to_be_visible()
    expect(page.get_by_role("heading", name="Wiki", exact=True)).to_be_visible()
    featured_course = page.locator("[data-featured-course]")
    expect(featured_course).to_have_count(1)
    expect(featured_course.get_by_role("heading", name="AI Dev Tools Zoomcamp")).to_be_visible()
    expect(featured_course.get_by_text("Starts August 31, 2026")).to_be_visible()
    # The panel's syllabus call to action opens the family page, the same
    # ``/courses/<family>`` page the catalogue cards link to, at its
    # "Program and schedule" section.
    expect(featured_course.get_by_role("link", name="View the syllabus")).to_have_attribute(
        "href",
        "/courses/ai-dev-tools-zoomcamp#course-program",
    )
    expect(page.get_by_role("link", name="all courses")).to_have_count(1)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    expect(page.get_by_role("link", name="People", exact=True)).to_have_count(0)
    _shot(page, f"home-{suffix}.png", full_page=True)

    for label, path, heading in (
        ("Events", "/events", EVENTS_HEADING),
        ("Courses", "/courses", "Free data and AI courses"),
        ("Blog", "/blog", "Latest articles"),
        ("Podcast", "/podcast", PODCAST_HEADING),
        ("Wiki", "/wiki", "Wiki"),
        ("Books", "/books", "Book of the Week"),
    ):
        page.goto(origin)
        primary_navigation_link(page, label).click()
        expect(page).to_have_url(f"{origin}{path}")
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        if label == "Courses":
            # The hub reads the same cohorts as the homepage band asserted above, so
            # the catalogue this test owns has to be listed here rather than the
            # designed empty state. Editions collapse into six family cards; only
            # the featured homepage panel names the newest cohort edition.
            expect(page.get_by_text("No active courses right now.", exact=True)).to_have_count(0)
            expect(page.locator("main .catalog-card")).to_have_count(6)
            _shot(page, f"{label.casefold()}-hub-{suffix}.png", full_page=True)
        else:
            _shot(page, f"{label.casefold()}-hub-{suffix}.png")

        if label == "Wiki":
            # The hub is search-first: the search field leads, and the bands
            # below it stack one under the next at every width.
            search = page.get_by_label("Search the wiki")
            expect(search).to_be_visible()
            offsets = [
                locator.evaluate("node => node.getBoundingClientRect().top")
                for locator in (
                    search,
                    page.locator("#featured-heading"),
                    page.locator("#az-heading"),
                )
            ]
            assert offsets == sorted(offsets), offsets
            assert len(set(offsets)) == 3, offsets


@pytest.mark.parametrize(
    "viewport",
    [{"width": 1280, "height": 800}, {"width": 390, "height": 844}],
)
def test_docs_and_faq_root_trailing_slash_browser_contract(
    page: Page,
    live_server,
    viewport: ViewportSize,
) -> None:
    page.set_viewport_size(viewport)
    origin = live_server.url
    query = "utm_source=oncall%2Btest&x=a%2Fb&blank="

    for final_path, alias_path, heading, self_links in (
        # The hub's own path appears once: the masthead link (the compact footer no
        # longer repeats the sections); FAQ deliberately left the primary navigation.
        ("/docs", "/docs/", "DataTalks.Club Docs", 1),
        ("/faq", "/faq/", "Frequently Asked Questions", 0),
    ):
        alias = page.request.get(f"{origin}{alias_path}?{query}", max_redirects=0)
        assert alias.status == 301
        assert alias.headers["location"] == f"{final_path}?{query}"
        head = page.request.head(f"{origin}{alias_path}?{query}", max_redirects=0)
        assert head.status == 301
        assert head.headers["location"] == f"{final_path}?{query}"

        response = page.goto(f"{origin}{final_path}?{query}", wait_until="networkidle")
        assert response is not None and response.status == 200
        assert "location" not in response.headers
        expect(page).to_have_url(f"{origin}{final_path}?{query}")
        expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
        expect(page.locator('link[rel="canonical"]')).to_have_attribute(
            "href", f"https://datatalks.club{final_path}"
        )
        expect(page.locator('meta[property="og:url"]')).to_have_attribute(
            "content", f"https://datatalks.club{final_path}"
        )
        expect(page.locator(f'a[href="{final_path}"]')).to_have_count(self_links)
        expect(page.locator(f'a[href="{alias_path}"]')).to_have_count(0)

        redirected = page.goto(f"{origin}{alias_path}?{query}", wait_until="networkidle")
        assert redirected is not None and redirected.status == 200
        expect(page).to_have_url(f"{origin}{final_path}?{query}")

    docs_detail = page.goto(
        f"{origin}/docs/courses/ai-dev-tools-zoomcamp/getting-started",
        wait_until="networkidle",
    )
    assert docs_detail is not None and docs_detail.status == 200
    assert page.locator('a[href="/docs"]').count() >= 1
    docs_asset_path = docs_assets()[0]["public_path"]
    docs_asset = page.request.get(f"{origin}{docs_asset_path}")
    assert docs_asset.status == 200

    faq_home = page.goto(f"{origin}/courses/ai-dev-tools-zoomcamp/faq", wait_until="networkidle")
    assert faq_home is not None and faq_home.status == 200
    assert page.locator('a[href="/faq"]').count() >= 1
    faq_search = page.goto(
        f"{origin}/courses/ai-dev-tools-zoomcamp/faq?q=modules", wait_until="networkidle"
    )
    assert faq_search is not None and faq_search.status == 200
    faq_module = page.goto(
        f"{origin}/courses/ai-dev-tools-zoomcamp/faq/synthetic-section-5",
        wait_until="networkidle",
    )
    assert faq_module is not None and faq_module.status == 200
    assert page.locator('a[href="/faq"]').count() >= 1
    retired = page.goto(f"{origin}/faq/ai-dev-tools-zoomcamp.html", wait_until="networkidle")
    assert retired is not None and retired.status == 200
    expect(page).to_have_url(f"{origin}/courses/ai-dev-tools-zoomcamp/faq")
    faq_courses = page.request.get(f"{origin}/faq/json/courses.json")
    assert faq_courses.status == 200
    faq_course = page.request.get(f"{origin}/faq/json/ai-dev-tools-zoomcamp.json")
    assert faq_course.status == 200


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [({"width": 1280, "height": 800}, "desktop"), ({"width": 390, "height": 844}, "mobile")],
)
def test_internal_event_to_person_flow(
    page: Page,
    live_server,
    stable_public_event_clock,
    viewport: ViewportSize,
    suffix: str,
) -> None:
    page.set_viewport_size(viewport)
    origin = live_server.url
    featured_event_path = _featured_event_path()
    page.goto(f"{origin}/events")
    page.get_by_role("link", name=FEATURED_EVENT_TITLE, exact=True).click()
    expect(page).to_have_url(f"{origin}{featured_event_path}")
    expect(page.locator('link[rel="canonical"]')).to_have_attribute(
        "href",
        f"https://datatalks.club{featured_event_path}",
    )
    expect(page.locator("section.event-read")).to_have_count(1)
    # The description belongs to the event row, so read it from there instead of
    # restating the sentence one corpus happened to publish.
    expect(page.get_by_text(_featured_event()["description_text"], exact=False)).to_be_visible()
    expect(page.get_by_role("heading", name="Event links", exact=True)).to_have_count(0)
    expect(page.locator('a[href*="luma.com"], a[href*="lu.ma"]')).to_have_count(0)
    expect(page.locator(f'a[href="{featured_event_path}/register"]')).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _event_description_shot(page, f"described-no-external-links-{suffix}.png")

    page.get_by_role("link", name=FEATURED_SPEAKER_NAME, exact=True).first.click()
    expect(page).to_have_url(f"{origin}{FEATURED_SPEAKER_PATH}")
    expect(page.get_by_role("heading", name=FEATURED_SPEAKER_TITLE, exact=True)).to_be_visible()
    expect(page.locator('link[rel="canonical"]')).to_have_attribute(
        "href",
        f"https://datatalks.club{FEATURED_SPEAKER_PATH}",
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, f"person-detail-{suffix}.png", full_page=True)


@pytest.mark.parametrize(
    ("viewport", "suffix"),
    [({"width": 1280, "height": 800}, "desktop"), ({"width": 390, "height": 844}, "mobile")],
)
def test_podcast_latest_middle_and_oldest_seasons(
    page: Page,
    live_server,
    viewport: ViewportSize,
    suffix: str,
) -> None:
    page.set_viewport_size(viewport)
    origin = live_server.url
    failed_requests: list[str] = []
    page.on(
        "requestfailed",
        lambda request: (
            None
            if getattr(page, "_dtc_screenshot_depth", 0) > 0
            and request.failure == "net::ERR_ABORTED"
            and request.resource_type == "image"
            else failed_requests.append(request.url)
        ),
    )

    # The hub lists seasons newest first, so the latest season is the one the
    # unqualified hub shows.  Read the three from the catalogue rather than
    # naming the numbers one corpus happened to publish.
    numbers = sorted({season.number for season in podcast_seasons()})
    assert len(numbers) >= 3, numbers
    latest, middle, oldest = numbers[-1], numbers[len(numbers) // 2], numbers[0]
    assert len({latest, middle, oldest}) == 3, numbers
    scenarios = (
        (latest, "/podcast"),
        (middle, f"/podcast/s{middle:02d}"),
        (oldest, f"/podcast/s{oldest:02d}"),
    )
    for season, path in scenarios:
        response = page.goto(f"{origin}{path}")
        assert response is not None and response.status == 200
        expect(page.get_by_role("heading", name=PODCAST_HEADING, exact=True)).to_be_visible()
        expect(page.locator("main h2")).to_have_count(1)
        expect(page.get_by_role("heading", name=re.compile(rf"^Season {season}\b"))).to_be_visible()
        current_season = page.get_by_role("navigation", name="Podcast seasons").locator(
            '[aria-current="page"]'
        )
        expect(current_season).to_have_text(str(season))
        expect(current_season).to_have_attribute("aria-label", f"Season {season}")
        expect(page.locator('link[rel="canonical"]')).to_have_attribute(
            "href",
            f"https://datatalks.club{path}",
        )
        expect(page.locator("[data-podcast-season]")).to_have_count(1)
        # The open season's pill is the current marker, not a link to go elsewhere.
        expect(page.locator(f'a[aria-label="Season {latest}"]:not([aria-current])')).to_have_count(
            0 if season == latest else 1
        )
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _podcast_shot(page, f"podcast-season-{season}-{suffix}.png")

    assert failed_requests == []


def test_all_public_hub_aliases_redirect_once_with_query(page: Page, live_server) -> None:
    origin = live_server.url
    # An episode's short /podcast/sNN/eNN form redirects to its canonical.
    podcast_target = _podcast_episode()["public_path"]
    podcast_short = podcast_target.split("-", 1)[0]
    # An article and a book, read from the catalogue rather than named: the
    # alias shape under test is the extensionless and trailing-slash detail
    # form, which is a property of the route table, not of one record.
    article_target = catalogue.articles()[0]["public_path"]
    article_alias = article_target.removesuffix(".html")
    book_target = catalogue.books()[0]["public_path"]
    book_alias = book_target.removesuffix(".html")
    event_target = next(iter(published_event_records()))["public_path"]
    episode_target = next(
        record["public_path"]
        for record in catalogue.podcasts()
        if not record["public_path"].endswith(".html")
    )
    wiki_target = wiki_reader.wiki_pages()[0]["public_path"]
    aliases = {
        "/articles": "/blog",
        "/articles/": "/blog",
        "/articles.html": "/blog",
        "/blog/": "/blog",
        "/podcast.html": "/podcast",
        "/podcast/": "/podcast",
        "/books.html": "/books",
        "/books/": "/books",
        "/people/": "/people",
        "/people.html": "/people",
        "/events.html": "/events",
        "/events/": "/events",
        "/courses.html": "/courses",
        "/courses/": "/courses",
        "/slack/guidelines": "/docs/general/guidelines",
        "/slack/guidelines/": "/docs/general/guidelines",
        "/slack/guidelines.html": "/docs/general/guidelines",
        "/tools": "/wiki",
        "/tools/": "/wiki",
        "/tools/modelstore.html": "/wiki",
        "/tools/obsei.html": "/wiki",
        "/conferences/2021-feb.html": "/events/past",
        "/conferences/2021-summer-marathon.html": "/events/past",
        "/support": "/slack",
        "/support/": "/slack",
        "/wiki/": "/wiki",
        article_alias: article_target,
        f"{article_alias}/": article_target,
        podcast_short: podcast_target,
        f"{podcast_short}/": podcast_target,
        book_alias: book_target,
        f"{book_alias}/": book_target,
        FEATURED_SPEAKER_PATH.removesuffix(".html"): FEATURED_SPEAKER_PATH,
        f"{FEATURED_SPEAKER_PATH.removesuffix('.html')}/": FEATURED_SPEAKER_PATH,
        # Trailing-slash spellings of extensionless detail canonicals (links with a
        # CDN-added slash exist in the wild) reach the canonical in one hop.
        f"{event_target}/": event_target,
        f"{episode_target}/": episode_target,
        f"{wiki_target}/": wiki_target,
        "/slack/": "/slack",
        "/about/": "/about",
        "/sponsors/": "/sponsors",
    }
    # A season the catalogue actually publishes, so the podcast alias redirect is
    # what is under test rather than a 404 on the query it carries.
    published_season = sorted(season.number for season in podcast_seasons())[1]
    for source, target in aliases.items():
        if source in {"/podcast.html", "/podcast/"}:
            query = f"season={published_season}"
        elif source in {"/events.html", "/events/"}:
            query = "filter=past"
        else:
            query = "source=browser"
        response = page.request.get(
            f"{origin}{source}?{query}",
            max_redirects=0,
        )
        expected_target = (
            "/events/past" if source == "/events.html" and query == "filter=past" else target
        )
        expected_query = (
            "" if source == "/events.html" and expected_target == "/events/past" else query
        )
        assert response.status == 301
        expected_location = (
            f"{expected_target}?{expected_query}" if expected_query else expected_target
        )
        assert response.headers["location"] == expected_location
        navigation = page.goto(f"{origin}{source}?{query}")
        assert navigation is not None and navigation.status == 200
        if expected_target == "/wiki":
            # The Wiki hub has no query state, so it drops the alias's query in
            # a second permanent hop to the clean hub.
            expect(page).to_have_url(f"{origin}/wiki")
            continue
        if source == "/events/" and query == "filter=past":
            # /events/ redirects to /events?filter=past, which forwards the
            # retired ?filter=past query to /events/past in a second hop.
            expect(page).to_have_url(f"{origin}/events/past")
            continue
        expected_url = (
            f"{origin}{expected_target}?{expected_query}"
            if expected_query
            else f"{origin}{expected_target}"
        )
        expect(page).to_have_url(expected_url)
        assert navigation.request.redirected_from is not None
        assert navigation.request.redirected_from.redirected_from is None


def test_public_pages_remain_meaningful_without_javascript(
    browser: Browser,
    live_server,
) -> None:
    context = browser.new_context(
        java_script_enabled=False,
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        for path, heading in (
            ("/", HOME_HEADING),
            ("/events", EVENTS_HEADING),
            (_featured_event_path(), FEATURED_EVENT_TITLE),
            (FEATURED_SPEAKER_PATH, FEATURED_SPEAKER_TITLE),
            ("/wiki/search", "Search"),
            ("/wiki", "Wiki"),
            ("/wiki?page=2", "Wiki"),
        ):
            response = page.goto(f"{live_server.url}{path}")
            assert response is not None and response.status == 200
            expect(page.get_by_role("heading", name=heading, exact=True)).to_be_visible()
            overflow = page.evaluate(
                """() => ({
                  innerWidth: window.innerWidth,
                  scrollWidth: document.documentElement.scrollWidth,
                  sources: [...document.querySelectorAll('body *')]
                    .filter((node) => {
                      const rect = node.getBoundingClientRect();
                      return rect.left < 0 || rect.right > window.innerWidth;
                    })
                    .slice(0, 5)
                    .map((node) => {
                      const rect = node.getBoundingClientRect();
                      return `${node.tagName.toLowerCase()}#${node.id}.${node.className}`
                        + ` [${Math.round(rect.left)},${Math.round(rect.right)}]`;
                    }),
                })"""
            )
            assert overflow["scrollWidth"] <= overflow["innerWidth"], overflow
    finally:
        context.close()


def test_oldest_latest_details_and_media_fallback(page: Page, live_server) -> None:
    origin = live_server.url
    podcast_path = _podcast_episode()["public_path"]
    for path in (
        catalogue.articles()[0]["public_path"],
        podcast_path,
        # The first book carries no preview image, so its detail page is also the
        # media fallback this test is named for.
        catalogue.books()[0]["public_path"],
        wiki_reader.wiki_pages()[0]["public_path"],
    ):
        response = page.goto(f"{origin}{path}")
        assert response is not None and response.status == 200
        expect(page.locator("h1")).to_be_visible()
        expect(page.locator('link[rel="canonical"]')).to_have_attribute(
            "href", f"https://datatalks.club{path}"
        )
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.evaluate("window.scrollTo(0, 0)")
        if path.startswith("/blog/"):
            _shot(page, "article-detail-desktop.png")
        if path.startswith("/wiki/"):
            _shot(page, "wiki-detail-desktop.png")


def test_wiki_search_graph_and_removed_mount(page: Page, live_server) -> None:
    origin = live_server.url
    # Search for a title the catalogue really publishes, so the ranked results
    # are about the data rather than about one hardcoded term.
    term = next(
        word.casefold()
        for record in wiki_reader.wiki_pages()
        for word in str(record["title"]).split()
        if word.isalpha() and len(word) >= 4
    )
    page.goto(f"{origin}/wiki")
    page.get_by_label("Search the wiki").fill(term)
    page.get_by_role("button", name="Search", exact=True).click()
    expect(page).to_have_url(f"{origin}/wiki/search?q={term}")
    expect(page.locator("#results-heading")).to_contain_text(f"for “{term}”")
    expect(page.locator("#results-heading")).not_to_contain_text("0 topics")
    page.locator("main article a").first.click()
    expect(page.locator("h1")).to_be_visible()

    page.goto(f"{origin}/wiki/graph")
    expect(page.get_by_role("heading", name="Wiki", exact=True)).to_be_visible()
    expect(page.locator("main a").first).to_be_visible()

    response = page.goto(f"{origin}/podwiki")
    assert response is not None and response.status == 200
    expect(page).to_have_url(f"{origin}/wiki")
    expect(page.get_by_label("Search the Wiki")).to_be_visible()


def test_mobile_keyboard_navigation_and_no_results(page: Page, live_server) -> None:
    origin = live_server.url
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(origin)
    menu = page.get_by_role("button", name="Menu")
    menu.focus()
    page.keyboard.press("Enter")
    expect(menu).to_have_attribute("aria-expanded", "true")
    page.keyboard.press("Escape")
    expect(menu).to_have_attribute("aria-expanded", "false")
    expect(menu).to_be_focused()

    page.goto(f"{origin}/wiki?q=no-such-public-topic")
    expect(page.get_by_text("No wiki topic matches that.")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    _shot(page, "wiki-search-empty-mobile.png")


def test_wiki_catalogue_page_two_is_usable_without_javascript(
    browser: Browser,
    live_server,
) -> None:
    context = browser.new_context(
        java_script_enabled=False,
        viewport={"width": 390, "height": 844},
        reduced_motion="reduce",
    )
    page = context.new_page()
    try:
        # The retired catalogue's ?page=2 lands on the clean hub, where every
        # topic is reachable without JavaScript: a plain search form and the
        # folded A-Z list.
        response = page.goto(f"{live_server.url}/wiki?page=2")
        assert response is not None and response.status == 200
        expect(page).to_have_url(f"{live_server.url}/wiki")
        expect(page.get_by_role("heading", name="Wiki", exact=True)).to_be_visible()
        expect(page.get_by_label("Search the wiki")).to_be_visible()
        expect(page.get_by_role("button", name="Search")).to_be_visible()
        expect(page.locator("details.wiki-az > summary")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    finally:
        context.close()


def test_anonymous_staff_member_reaches_safe_sign_in_flow(page: Page, live_server) -> None:
    response = page.goto(f"{live_server.url}/studio/")
    assert response is not None and response.status == 200
    expect(page).to_have_url(f"{live_server.url}/accounts/login/?next=%2Fstudio%2F")
    expect(page.get_by_role("heading", name="Sign In", exact=True)).to_be_visible()
