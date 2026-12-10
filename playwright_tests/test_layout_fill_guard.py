"""No section leaves a large part of its own box empty, and nothing scrolls sideways.

Owner rule (2026-12-09): a panel, card or section column is filled by its
content.  A text column that stops at a measure inside a wider track ("Learn
by building" on /courses: the copy ended at 42ch and left the right third of
the panel empty), a full-width card around one button, or a left-aligned
block in a much wider column are defects -- the owner should not have to
point them out one screenshot at a time.  An element that shows a horizontal
scrollbar because its content does not fit (a table whose last column is
cut off) is a defect too; code blocks and snap carousels scroll by design.

The probe (`layout_fill_probe.js`) measures, inside <main>, every drawn box
(background, border or shadow), the content column of every full-bleed band,
and the words track of every picture + words split, against the union of
the text runs, images and child boxes inside it.  The primitives that keep a
page passing are in _docs/design/design-system.md ("Filling the box").

What fails, at 1440 and 1920:

* the words track of a picture + words split ending more than a fifth short
  of its track (`.media-split`, the featured slab -- a split inside a card
  narrower than a panel is a small card and is not failed);
* a drawn panel at least 640px wide (a feature panel, a slab, a framed
  section -- not a small card, whose length follows its record) leaving more
  than 35% of its width empty on one side;
* any element other than a code block or snap carousel scrolling sideways;
* the Academy stripe above the footer on a different column from the page;
* any empty page below the site footer (the consent banner's reserved room
  belongs to the footer).

A band's content column is measured by the audit probe but not failed here:
on the sparse reference data a section with one record is legitimately
short.  Accepted by design: a page header's title and lede on the column's
left edge, and the reading column narrower than the card-list column beside
it (test_shell_width_guard.py checks those two measures).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from playwright.sync_api import Page, ViewportSize

pytestmark = [pytest.mark.core, pytest.mark.django_db(transaction=True)]

PROBE = (Path(__file__).with_name("layout_fill_probe.js")).read_text(encoding="utf-8")
HIDE_CONSENT = "body dialog, body [class*=consent]{display:none!important}"
# Empty share of a box's width, and the floor in px below which a gap is air.
SHARE = 0.35
MIN_PX = 200
PANEL_MIN_WIDTH = 640
# The page header band: title and lede on the column's left edge by design,
# beside the header drawing when there is one.
HEADER_BANDS = ("content-page-header", "collection-hero")
COHORT = r"^/courses/[^/]+/\d{4}/?$"
# A course family page; /courses/projects and /courses/register are not families.
FAMILY = r"^/courses/(?!projects/?$|register/)[^/]+/?$"

PAGES = (
    "/",
    "/courses",
    "/about",
    "/events",
    "/blog",
    "/podcast",
    "/wiki",
    "/slack",
    "/sponsors",
    "/newsletter",
)
# A detail page of each main template, found from its index.
DETAILS = {
    "/courses": (FAMILY,),
    "/events/past": (r"^/events/\d+/[^/]+$",),
    "/blog": (r"^/blog/[^/]+\.html$",),
    "/podcast": (r"^/podcast/s\d+/e\d+-",),
    "/docs": (r"^/docs/.+/.+/$",),
}
VIEWPORTS: tuple[ViewportSize, ...] = (
    {"width": 1440, "height": 900},
    {"width": 1920, "height": 1080},
)


# Nothing sits under the site footer: the room kept for the undecided consent
# banner is the footer's own padding, not a bare band below it (2026-12-10).
FOOTER_GAP = """() => { const f = document.querySelector("body > .site-footer");
  if (!f) return 0;
  const bottom = f.getBoundingClientRect().bottom + scrollY;
  return Math.round(document.documentElement.scrollHeight - bottom); }"""


def _open(page: Page, url: str) -> int:
    response = page.goto(url, wait_until="load")
    page.add_style_tag(content=HIDE_CONSENT)
    return response.status if response is not None else 0


def _detail_paths(page: Page, base: str) -> list[str]:
    found: list[str] = []
    for index, patterns in DETAILS.items():
        _open(page, base + index)
        hrefs = page.eval_on_selector_all(
            "main a[href]", "els => els.map(e => e.getAttribute('href') || '')"
        )
        for pattern in patterns:
            match = next((href for href in hrefs if re.match(pattern, href)), None)
            if match is not None:
                found.append(match)
    return found


def _cohort_path(page: Page, base: str, paths: list[str]) -> str:
    """A cohort page, found from the first course family page."""

    family = next((path for path in paths if re.match(FAMILY, path)), None)
    assert family is not None, paths
    _open(page, base + family)
    hrefs = page.eval_on_selector_all(
        "main a[href]", "els => els.map(e => e.getAttribute('href') || '')"
    )
    cohort = next((href for href in hrefs if re.match(COHORT, href)), None)
    assert cohort is not None, f"{family} links no cohort page"
    return cohort


def _accepted(finding: dict[str, object]) -> bool:
    if finding["kind"] == "scroller":
        return False
    if finding["kind"] != "empty_side":
        return True
    if any(band in str(finding["path"]) for band in HEADER_BANDS):
        return True
    if finding["source"] == "split":
        # A picture + words card narrower than a panel (an event archive
        # card on the home page) is a small card whose words follow its
        # record; the featured slab and .media-split are panel-wide.
        return int(str(finding.get("panel_width", PANEL_MIN_WIDTH))) < PANEL_MIN_WIDTH
    return finding["source"] != "panel" or int(str(finding["box_width"])) < PANEL_MIN_WIDTH


@pytest.fixture
def site(live_server, homepage_course_catalog):
    # The course catalogue fixture gives /courses its family cards, and the
    # family pages their cohort links, so the course templates are measured.
    return live_server


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=lambda v: str(v["width"]))
def test_no_section_leaves_its_box_half_empty(page: Page, site, viewport: ViewportSize) -> None:
    page.set_viewport_size(viewport)
    base = site.url
    paths = [*PAGES, *_detail_paths(page, base)]
    cohort = _cohort_path(page, base, paths)
    paths.append(cohort)

    failures: list[str] = []
    for path in paths:
        status = _open(page, base + path)
        if status != 200:
            failures.append(f"{path}: HTTP {status}")
            continue
        result = page.evaluate(PROBE, {"share": SHARE, "minPx": MIN_PX})
        below = page.evaluate(FOOTER_GAP)
        if below > 1:
            failures.append(f"{path}: {below}px of empty page below the site footer")
        for finding in result["findings"]:
            if _accepted(finding):
                continue
            if finding["kind"] == "scroller":
                failures.append(
                    f"{path}: {finding['path']} scrolls sideways "
                    f"({finding['scroll_width']}px of content in {finding['client_width']}px)"
                )
            else:
                failures.append(
                    f"{path}: {finding['path']} leaves {finding['empty_px']}px "
                    f"({int(float(str(finding['empty_share'])) * 100)}%) of its "
                    f"{finding['box_width']}px box empty on the {finding['side']}"
                )
    assert not failures, "\n".join(failures)


STRIPE = "[data-academy-cta] .academy-cta"
PAGE_COLUMN = ".content-page-content > .content-shell"
EDGES = """sel => { const e = document.querySelector(sel); if (!e) return null;
  const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
  return {left: Math.round(r.left + parseFloat(s.paddingLeft)),
          right: Math.round(r.right - parseFloat(s.paddingRight))}; }"""


@pytest.mark.parametrize("viewport", VIEWPORTS, ids=lambda v: str(v["width"]))
def test_the_academy_stripe_holds_the_page_column(page: Page, site, viewport: ViewportSize) -> None:
    """The stripe above the footer sits on the column of the page above it."""

    page.set_viewport_size(viewport)
    base = site.url
    cohort = _cohort_path(page, base, [path for path in _detail_paths(page, base)])
    assert _open(page, base + cohort) == 200
    stripe = page.evaluate(EDGES, STRIPE)
    column = page.evaluate(EDGES, PAGE_COLUMN)
    assert stripe is not None and column is not None, (stripe, column)
    assert stripe == column, f"{cohort}: stripe {stripe}, page column {column}"
