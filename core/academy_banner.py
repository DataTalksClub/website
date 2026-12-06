"""Which requests carry the quiet inline Academy AI Engineering 2027 link.

The top announcement strip (previously ``templates/core/_academy_banner.html``)
was removed everywhere so the site does not center on the Academy.  Only the
fourteen pages added in the 2026-12-06 internal-link expansion (plus the
slashless ``/docs/general`` alias) carry an ordinary inline sentence with a
link to ``/academy/ai-engineering/`` and the ``utm_content`` value below.

Paths the link must never touch are refused before the allowlist is read, so
an entry added to the mapping by mistake cannot switch it on there: the Academy
itself, the account and Studio surfaces, and the admin and API trees.
"""

from __future__ import annotations

# A request path is refused when it equals one of these or continues with a slash.
ACADEMY_BANNER_EXCLUDED = ("/academy", "/accounts", "/studio", "/admin", "/api")

ACADEMY_INLINE_LINK_PATHS: dict[str, str] = {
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


def academy_inline_utm_content(path: str) -> str | None:
    """Return the ``utm_content`` for the inline Academy link on ``path``, or ``None``."""

    if any(path == prefix or path.startswith(f"{prefix}/") for prefix in ACADEMY_BANNER_EXCLUDED):
        return None
    return ACADEMY_INLINE_LINK_PATHS.get(path)
