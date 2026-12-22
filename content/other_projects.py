"""Public directory of other projects from the DataTalks.Club team."""

from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_safe

from content import catalogue
from core.runtime_config import get_str_setting


@require_safe
def directory(request: HttpRequest) -> HttpResponse:
    pages = catalogue.records(catalogue.OTHER_PROJECTS_KIND)
    if not pages:
        raise Http404("The projects directory is unavailable.")
    origin = get_str_setting("site.origin.canonical").rstrip("/")
    return render(
        request,
        "core/other_projects.html",
        {"projects": pages[0]["projects"], "canonical_url": f"{origin}{reverse('other-projects')}"},
    )
