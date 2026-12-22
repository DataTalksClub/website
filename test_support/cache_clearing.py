"""Clear every process-local read cache between Django tests.

``manage.py test`` runs Django ``TestCase``s, not pytest, so the pytest
autouse fixture in ``conftest.py`` (which clears TTL caches and the media
store) never runs. Commit 8208964f added short-TTL stamp guards to the docs,
catalogue, wiki and event readers: without per-test clearing, a test that
writes rows directly (``update()`` without ``save()``, ``delete()``,
disabling a source) leaves its stamp and its stamp-keyed ``lru_cache``
entries behind, and the next test reads stale state under a colliding stamp.

This module clears both layers: all ``MonotonicTTLCache``s via the registry,
the media-store builder, and every stamp-keyed ``lru_cache`` in the read
models. It is called before and after each Django test via the runner's
``TransactionTestCase`` patch, and is also safe to call from individual
``_clear_*`` helpers.
"""

from __future__ import annotations


def clear_all_read_caches() -> None:
    """Drop TTL, media-store and stamp-keyed read-model caches."""

    from core.ttl_cache import clear_all_ttl_caches

    clear_all_ttl_caches()

    # Media store builder (cached per configuration).
    try:
        from content.media_store import _build_media_store, clear_original_cache

        _build_media_store.cache_clear()
        clear_original_cache()
    except Exception:
        pass

    # Docs read model.
    try:
        from content.docs_reader import _DOCS_STAMP_CACHE, _docs_state, _docs_tree

        _DOCS_STAMP_CACHE.clear()
        _docs_state.cache_clear()
        _docs_tree.cache_clear()
    except Exception:
        pass

    # Wiki read model.
    try:
        from content import wiki_reader

        wiki_reader._WIKI_STAMP_CACHE.clear()  # type: ignore[attr-defined]
        for name in ("_wiki_state", "_wiki_tree"):
            func = getattr(wiki_reader, name, None)
            if func is not None:
                try:
                    func.cache_clear()
                except Exception:
                    pass
    except Exception:
        pass

    # Catalogue read model: all stamp-keyed lru caches plus stamp caches.
    try:
        from content import catalogue

        for name in dir(catalogue):
            func = getattr(catalogue, name, None)
            clearer = getattr(func, "cache_clear", None)
            if callable(clearer):
                try:
                    clearer()  # type: ignore[no-untyped-call]
                except Exception:
                    pass
        for cache_name in ("_SYNCED_STAMPS_CACHE", "_EVENT_CREDIT_STAMP_CACHE"):
            cache = getattr(catalogue, cache_name, None)
            if cache is not None:
                try:
                    cache.clear()
                except Exception:
                    pass
    except Exception:
        pass

    # Wiki hub index (process-global, not lru_cache).
    try:
        import content.wiki_hub as wiki_hub_module

        wiki_hub_module._cached = None
    except Exception:
        pass

    # Event published-records read model.
    try:
        from events import queries as event_queries

        for cache_name in ("_PUBLISHED_RECORDS_STAMP_CACHE",):
            cache = getattr(event_queries, cache_name, None)
            if cache is not None:
                try:
                    cache.clear()
                except Exception:
                    pass
        for name in dir(event_queries):
            func = getattr(event_queries, name, None)
            clearer = getattr(func, "cache_clear", None)
            if callable(clearer):
                try:
                    clearer()  # type: ignore[no-untyped-call]
                except Exception:
                    pass
        # Explicitly named caches with custom clear.
        try:
            event_queries.published_event_records.cache_clear()  # type: ignore[attr-defined]
        except Exception:
            pass
    except Exception:
        pass

    # Request memo is per-request (ContextVar), but clear defensively: a test
    # that calls readers outside a request leaves no memo, and inside a
    # request the middleware binds a fresh dict per request.
    try:
        from core.request_cache import _request_memo

        _request_memo.set(None)
    except Exception:
        pass

    # Management API rate counters and verified-credential markers live in a
    # process-local LocMemCache under test (Redis in production); a counter
    # left by one test would refuse the next test's calls.
    try:
        from management_auth.rate_counters import clear_all as clear_management_rate

        clear_management_rate()
    except Exception:
        pass

    # Process-local LocMemCache wrappers outside CACHES.
    try:
        from core.context_processors import _GALLERY_CHROME

        _GALLERY_CHROME.clear()
    except Exception:
        pass
    try:
        from courses.views.site_project_gallery import _GALLERY_LOCAL_VALUES

        _GALLERY_LOCAL_VALUES.clear()
    except Exception:
        pass
