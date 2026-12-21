"""The wiki roadmap enhances ordinary content and keeps progress per path."""

import pytest
from community_base.content_sync.models import ContentSource
from community_base.knowledge_base.models import SECTION_WIKI
from community_base.knowledge_base.sync import upsert_page
from playwright.sync_api import Browser, Page, expect

from content.projection_helpers import _body_blocks
from content.tests.test_wiki_roadmaps import ROADMAP

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def paths():
    source, _created = ContentSource.objects.get_or_create(
        slug="dtc-podwiki",
        defaults={"repo_name": "DataTalksClub/podwiki", "webhook_secret": "local-test-fixture"},
    )
    paths = []
    for slug in ("data-engineer-roadmap", "ai-engineering-roadmap"):
        path = f"/wiki/{slug}"
        upsert_page(
            source,
            section=SECTION_WIKI,
            slug=slug,
            source_path=f"_wiki/{slug}.md",
            checksum="a" * 64,
            commit_sha="",
            title=slug.replace("-", " ").title(),
            summary="Learn from the course.",
            public_path=path,
            record={"blocks": _body_blocks(ROADMAP, preserve_links=True)},
        )
        paths.append(path)
    return paths


def test_readable_with_javascript_disabled(browser: Browser, live_server, paths):
    with browser.new_context(java_script_enabled=False) as context:
        page = context.new_page()
        for path in paths:
            response = page.goto(f"{live_server.url}{path}/")
            assert response is not None and response.ok and response.url.endswith(path)
            expect(page.get_by_role("heading", name="Prerequisites")).to_be_visible()
            expect(page.get_by_role("heading", name="Final project")).to_be_visible()
            expect(page.get_by_text("Ship a pipeline.")).to_be_visible()
            expect(page.get_by_role("link", name="Setup guide")).to_be_visible()
            expect(
                page.get_by_role("link", name="Register for Data Engineering Zoomcamp")
            ).to_be_visible()
            expect(
                page.get_by_text("Your progress is stored only in this browser.")
            ).to_be_visible()
            expect(page.get_by_role("progressbar")).to_have_count(0)


def test_progress_is_local_per_path_and_can_be_reset(page: Page, live_server, paths):
    page.goto(f"{live_server.url}{paths[0]}")
    page.get_by_role("button", name="Keep analytics off").click()
    count = page.locator("[data-roadmap-count]")
    check = page.get_by_role("checkbox", name="Mark Final project done")
    background = page.get_by_label("Your background")

    expect(count).to_have_text("0 of 2 done")
    page.evaluate("window.dtcTrackRoadmapEvent = () => false")
    check.check()
    check.uncheck()
    page.evaluate("""() => {
        window.roadmapEvents = [];
        window.dtcTrackRoadmapEvent = (name) => {
            window.roadmapEvents.push(name);
            return true;
        };
    }""")
    check.check()
    assert page.evaluate("window.roadmapEvents") == [
        "roadmap_node_marked",
        "roadmap_progress_started",
        "roadmap_project_done",
    ]
    expect(count).to_have_text("1 of 2 done")
    page.reload()
    expect(check).to_be_checked()
    expect(page.get_by_role("link", name="Continue", exact=True)).to_have_attribute(
        "href", "#prerequisites"
    )
    background.select_option("experienced")
    expect(page.locator("[data-roadmap-prerequisite] [data-roadmap-skipped]")).to_be_visible()
    expect(count).to_have_text("1 of 1 done")
    expect(page.get_by_role("progressbar")).to_have_js_property("value", 1)
    check.uncheck()
    expect(count).to_have_text("0 of 1 done")
    page.reload()
    expect(page.get_by_role("link", name="Continue", exact=True)).to_have_attribute(
        "href", "#final-project"
    )
    check.check()

    page.goto(f"{live_server.url}{paths[1]}")
    expect(count).to_have_text("0 of 2 done")
    page.goto(f"{live_server.url}{paths[0]}")
    expect(count).to_have_text("1 of 1 done")
    page.get_by_role("button", name="Reset progress").click()
    expect(count).to_have_text("0 of 2 done")
    expect(background).to_be_focused()
    page.reload()
    expect(count).to_have_text("0 of 2 done")
