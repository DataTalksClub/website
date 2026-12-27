"""The database-owned consulting landing page."""

from datetime import date

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_safe

from content import catalogue
from core.schema_ids import ALEXEY_PATH, SITE_ORIGIN


@require_safe
def consulting(request: HttpRequest) -> HttpResponse:
    page = catalogue.consulting_page()
    if page is None:
        raise Http404("The consulting page is unavailable.")

    return render(
        request,
        "core/consulting.html",
        {
            "page": page,
            "canonical_url": f"{SITE_ORIGIN}{page['public_path']}",
            "last_updated": date.fromisoformat(page["last_updated"]),
            "people_url": ALEXEY_PATH,
            "personal_url": "https://alexeygrigorev.com/services/consulting.html",
            "linkedin_url": "https://www.linkedin.com/in/agrigorev",
        },
    )
