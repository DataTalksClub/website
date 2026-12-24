"""Canonical browser routes and their trailing-slash aliases."""

from collections.abc import Callable, Iterable
from functools import wraps
from typing import Any

from django.http import HttpRequest, HttpResponse, HttpResponsePermanentRedirect
from django.urls import URLPattern, path
from django.utils.encoding import escape_uri_path
from django.utils.http import escape_leading_slashes


def without_trailing_slash(request: HttpRequest) -> HttpResponsePermanentRedirect:
    """Preserve the raw query, including repeated keys and their encoding."""
    query = request.META.get("QUERY_STRING", "")
    target = escape_leading_slashes(escape_uri_path(request.path.removesuffix("/")))
    response = HttpResponsePermanentRedirect(f"{target}?{query}" if query else target)
    # Private pages can carry tokens in the path or query. The redirect must
    # never go into a shared cache, even when the destination is public.
    response["Cache-Control"] = "private, no-store, max-age=0"
    return response


def page_routes(
    route: str,
    view: Callable[..., HttpResponse],
    *,
    name: str = "",
    kwargs: dict[str, Any] | None = None,
) -> tuple[URLPattern, URLPattern]:
    """Reverse to the bare URL and keep old form actions on the same handler."""

    @wraps(view)
    def slash_alias(request: HttpRequest, *args, **kwargs) -> HttpResponse:
        if request.method in {"GET", "HEAD"}:
            return without_trailing_slash(request)
        return view(request, *args, **kwargs)

    # Django reverses the last declaration first. Both names remain identical
    # for route-based middleware when a saved form posts to the old spelling.
    return (
        path(f"{route}/", slash_alias, kwargs or {}, name=name),
        path(route, view, kwargs or {}, name=name),
    )


def slashless_routes(prefix: str, urlpatterns: Iterable[URLPattern]) -> list[URLPattern]:
    """Mount a flat URL list at ``prefix`` with bare canonical spellings.

    Used for the Studio family, whose routes come from several modules (some in
    ``community_base``) that declare trailing slashes. Every slashed route
    becomes a ``page_routes`` pair; a route already bare is mounted as it is.
    """

    mounted: list[URLPattern] = []
    for pattern in urlpatterns:
        route = f"{prefix}{pattern.pattern}"
        if not route.endswith("/"):
            bare = path(route, pattern.callback, pattern.default_args, name=pattern.name or "")
            mounted.append(bare)
            continue
        mounted.extend(
            page_routes(
                route.removesuffix("/"),
                pattern.callback,
                name=pattern.name or "",
                kwargs=pattern.default_args,
            )
        )
    return mounted
