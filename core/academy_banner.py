"""Which requests carry the Academy AI Engineering 2027 announcement bar.

The bar itself is ``templates/core/_academy_banner.html``, drawn in the
site-announcement slot of the shared shell.  This module is the whole decision
about where it appears: an explicit allowlist of exact paths, each mapped to
the ``utm_content`` value a click from that page is reported under.

The paths are the ranking pages of the Marketing brief of 2026-11-28
(``academy-banner-ranking-pages-2026-11-28.md``, the primary and the secondary
table).  An exact match is deliberate.  A prefix or a site-wide switch would
put the bar on people pages, Slack, legal pages and the Academy itself, and a
page that is not on the list must not pick it up by accident.  To add a page,
add its path and its ``utm_content`` here and to the table in the test.

Paths the bar must never touch are refused before the allowlist is read, so an
entry added to the mapping by mistake cannot switch it on there: the Academy
(the bar's own destination, where it would point a page at itself), the
account and Studio surfaces, and the admin and API trees.
"""

from __future__ import annotations

# A request path is refused when it equals one of these or continues with a slash.
ACADEMY_BANNER_EXCLUDED = ("/academy", "/accounts", "/studio", "/admin", "/api")

ACADEMY_BANNER_PATHS: dict[str, str] = {
    # Primary list, by search clicks.
    "/": "home",
    "/blog/data-engineering-zoomcamp.html": "data-engineering-zoomcamp",
    "/blog/free-data-engineering-courses.html": "free-data-engineering-courses",
    "/blog/machine-learning-zoomcamp.html": "machine-learning-zoomcamp",
    "/docs/courses/data-engineering-zoomcamp/": "docs-data-engineering-zoomcamp",
    "/blog/mlops-zoomcamp.html": "mlops-zoomcamp",
    "/blog/llm-zoomcamp.html": "llm-zoomcamp",
    "/blog/free-machine-learning-courses.html": "free-machine-learning-courses",
    "/blog/guide-to-free-online-courses-at-datatalks-club.html": "guide-to-free-online-courses",
    "/blog/ai-dev-tools-zoomcamp.html": "ai-dev-tools-zoomcamp",
    # Secondary list.
    "/books/llm-engineer-s-handbook.html": "llm-engineer-s-handbook",
    "/blog/open-source-free-ai-agent-evaluation-tools.html": (
        "open-source-free-ai-agent-evaluation-tools"
    ),
    "/docs/courses/mlops-zoomcamp/": "docs-mlops-zoomcamp",
    "/docs/courses/llm-zoomcamp/": "docs-llm-zoomcamp",
    "/docs/courses/ai-dev-tools-zoomcamp/": "docs-ai-dev-tools-zoomcamp",
    "/wiki/analytics-engineering-roadmap": "analytics-engineering-roadmap",
    "/docs/courses/ml-zoomcamp/": "docs-ml-zoomcamp",
    "/wiki/llm-rag-production-roadmap": "llm-rag-production-roadmap",
    "/wiki/data-engineer-roadmap": "data-engineer-roadmap",
    # Internal-link expansion of 2026-12-06 (academy-internal-links-gaps-2026-12-06.md):
    # the top podcast episodes, five books, one blog post, and the hub pages.  Pages that
    # are served both with and without the trailing slash are listed under both paths.
    "/podcast/s07/e05-machine-learning-system-design-interview": (
        "podcast-s07-e05-machine-learning-system-design-interview"
    ),
    "/podcast/s20/e02-kaggle-grandmaster-to-production-ml-and-education": (
        "podcast-s20-e02-kaggle-grandmaster-to-production-ml-and-education"
    ),
    "/podcast/s04/e01-from-software-engineer-to-machine-learning": (
        "podcast-s04-e01-from-software-engineer-to-machine-learning"
    ),
    "/podcast/s04/e04-building-mlops-startup": "podcast-s04-e04-building-mlops-startup",
    "/books/a-visual-introduction-to-deep-learning.html": "a-visual-introduction-to-deep-learning",
    "/books/grokking-machine-learning.html": "grokking-machine-learning",
    "/books/interpretable-machine-learning-with-python.html": (
        "interpretable-machine-learning-with-python"
    ),
    "/books/grokking-deep-reinforcement-learning.html": "grokking-deep-reinforcement-learning",
    "/books/ai-and-machine-learning-for-coders.html": "ai-and-machine-learning-for-coders",
    "/blog/8-newsletters-for-data-science-ai-and-ml-enthusiasts.html": (
        "8-newsletters-for-data-science-ai-and-ml-enthusiasts"
    ),
    "/events": "events",
    "/wiki": "wiki",
    "/podcast": "podcast",
    "/docs/general/": "docs-general",
    "/docs/general": "docs-general",
}

# Pages that explain the free Zoomcamps carry a different one-line bar: it points to the
# Zoomcamps-versus-Academy guide instead of the AI Engineering program.  Same slot, same
# rules (exact paths, excluded trees win), a plain internal link without UTM.
ACADEMY_GUIDE_NOTE_PATHS: dict[str, str] = {
    "/faq/data-engineering-zoomcamp.html": "faq-data-engineering-zoomcamp",
    "/docs/courses/zoomcamp-logistics/": "docs-zoomcamp-logistics",
    "/docs/courses/zoomcamp-logistics": "docs-zoomcamp-logistics",
    "/docs/courses/zoomcamp-logistics/certification/": "docs-zoomcamp-logistics-certification",
    "/docs/courses/zoomcamp-logistics/certification": "docs-zoomcamp-logistics-certification",
    "/docs/courses/zoomcamp-logistics/asking-questions/": (
        "docs-zoomcamp-logistics-asking-questions"
    ),
    "/docs/courses/zoomcamp-logistics/asking-questions": (
        "docs-zoomcamp-logistics-asking-questions"
    ),
}


def academy_banner_utm_content(path: str) -> str | None:
    """Return the ``utm_content`` for the bar on ``path``, or ``None`` to leave it off."""

    if any(path == prefix or path.startswith(f"{prefix}/") for prefix in ACADEMY_BANNER_EXCLUDED):
        return None
    return ACADEMY_BANNER_PATHS.get(path)


def academy_guide_note_slug(path: str) -> str | None:
    """Return the page slug for the Zoomcamps-versus-Academy note on ``path``, or ``None``."""

    if any(path == prefix or path.startswith(f"{prefix}/") for prefix in ACADEMY_BANNER_EXCLUDED):
        return None
    return ACADEMY_GUIDE_NOTE_PATHS.get(path)
