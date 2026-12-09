"""Every public view is page-cacheable or a reviewed anonymous bypass (intake 9da950e8).

Over half of anonymous origin traffic once skipped the page cache because
public views were added without joining it.  A view the route registry calls
shareable (``core.cache_policy``) and the URLconf serves must now be in
``core.page_cache.CACHEABLE_VIEWS`` or name its reason in
``ANONYMOUS_BYPASS_ALLOWED``.
"""

from __future__ import annotations

from django.test import SimpleTestCase

from core.cache_policy import (
    EDITORIAL_DETAIL,
    PUBLIC_CATALOG_DETAIL,
    PUBLIC_HUB_FEED,
    ROUTE_CACHE_CLASSES,
)
from core.page_cache import ANONYMOUS_BYPASS_ALLOWED, CACHEABLE_VIEWS
from core.tests.test_cache_policy import _resolver_view_paths

SHAREABLE_CLASSES = frozenset({EDITORIAL_DETAIL, PUBLIC_CATALOG_DETAIL, PUBLIC_HUB_FEED})


def unreviewed_public_views(registry: dict[str, str], served: set[str]) -> list[str]:
    """Shareable, served views that are neither cacheable nor an allowed bypass."""

    shareable = {view for view, cache_class in registry.items() if cache_class in SHAREABLE_CLASSES}
    return sorted((shareable & served) - CACHEABLE_VIEWS - set(ANONYMOUS_BYPASS_ALLOWED))


def served_views() -> set[str]:
    # Other test modules register fixture views in the registry; they are no
    # page of this site.
    return {view for view in _resolver_view_paths() if ".tests." not in view}


class AnonymousBypassAllowlistTests(SimpleTestCase):
    maxDiff = None

    def test_every_shareable_view_is_cacheable_or_an_allowed_bypass(self) -> None:
        self.assertEqual(
            unreviewed_public_views(ROUTE_CACHE_CLASSES, served_views()),
            [],
            "A public view renders cold for every anonymous visitor. Add it to "
            "core.page_cache.CACHEABLE_VIEWS, or to ANONYMOUS_BYPASS_ALLOWED with the reason.",
        )

    def test_allowed_bypasses_are_real_views_with_reasons_and_not_cacheable(self) -> None:
        self.assertEqual(sorted(set(ANONYMOUS_BYPASS_ALLOWED) - set(ROUTE_CACHE_CLASSES)), [])
        self.assertEqual(sorted(set(ANONYMOUS_BYPASS_ALLOWED) & CACHEABLE_VIEWS), [])
        for view, reason in ANONYMOUS_BYPASS_ALLOWED.items():
            with self.subTest(view=view):
                self.assertGreater(len(reason.strip()), 10)

    def test_the_check_catches_a_new_public_view(self) -> None:
        new_view = "example.views.new_public_page"
        registry = {**ROUTE_CACHE_CLASSES, new_view: EDITORIAL_DETAIL}
        self.assertEqual(unreviewed_public_views(registry, served_views() | {new_view}), [new_view])
