"""Public browser-local developer tool views under ``/tools/``."""

from __future__ import annotations

from django.http import HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

PARQUET_VIEWER_CANONICAL_URL = "https://datatalks.club/tools/parquet-viewer/"
DE_ZOOMCAMP_UTM_URL = (
    "/courses/de-zoomcamp?utm_source=datatalks&utm_medium=tool&utm_campaign=parquet-viewer"
)


@require_safe
def parquet_viewer(request: HttpRequest) -> HttpResponse:
    """Browser-local Parquet file viewer at ``/tools/parquet-viewer/``.

    All Parquet reading happens client-side via ``File.slice()`` in the
    visitor's browser; no upload endpoint exists and no file name, schema or
    content ever reaches the server.
    """

    return render(
        request,
        "core/parquet_viewer.html",
        {
            "canonical_url": PARQUET_VIEWER_CANONICAL_URL,
            "de_zoomcamp_cta_url": DE_ZOOMCAMP_UTM_URL,
            "de_zoomcamp_url": "/courses/de-zoomcamp",
            "newsletter_url": "/newsletter",
            "data_lake_wiki_url": "/wiki/data-lake",
            "lakehouse_wiki_url": "/wiki/data-warehouse-vs-data-lakehouse",
            "hide_academy_cta": True,
            "hide_tour_cta": True,
        },
    )
