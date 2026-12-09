import json
from typing import cast
from urllib.parse import unquote, urlencode, urlsplit

from django import forms
from django.core.paginator import Page, Paginator
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_http_methods

from core.breadcrumbs import trail
from core.middleware import apply_private_no_store
from core.shared_public_cache import shared_public_value
from courses.models.cohort import Cohort, Course
from courses.models.project import Project
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.views.project_gallery_groups import paginate_submissions, site_project_submissions
from courses.views.project_submission_listing import (
    project_submission_rows,
    project_submissions_page,
    projects_list_context,
)
from courses.views.project_submission_viewer import project_viewer_state
from courses.views.project_submission_votes import project_vote_response

SITE_PROJECT_SUBMISSIONS_PAGE_SIZE = 25
#: Vote counts and new submissions move with writes that may not bump the
#: page-cache generation promptly, so a shared gallery page lives one minute.
GALLERY_SHARED_TTL_SECONDS = 60
GALLERY_SORTS = frozenset({"cohort", "recent", "votes"})


class ProjectGalleryFilters(forms.Form):
    course = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": "field-input"}))
    cohort = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": "field-input"}))
    project = forms.ChoiceField(
        label="Assignment",
        required=False,
        widget=forms.Select(attrs={"class": "field-input"}),
    )
    sort = forms.ChoiceField(
        label="Sort by",
        required=False,
        initial="cohort",
        choices=(
            ("cohort", "Newest cohorts"),
            ("recent", "Recently submitted"),
            ("votes", "Most voted"),
        ),
        widget=forms.Select(attrs={"class": "field-input"}),
    )


def _repository_identity(raw_url: str) -> tuple[str, str]:
    """Return a safe, readable label and destination for a submitted URL."""

    try:
        parsed = urlsplit(raw_url)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or "\\" in raw_url
            or any(character.isspace() or ord(character) < 32 for character in raw_url)
        ):
            return "", ""
    except ValueError:
        return "", ""
    path = unquote(parsed.path).strip("/")
    return f"{parsed.hostname}/{path}".rstrip("/"), raw_url


def github_owner_name(raw_url: str) -> tuple[str, str] | None:
    """Return the ``(owner, name)`` of a GitHub repository URL, case kept.

    Only the first two path segments name the repository: a ``/tree/<branch>``
    or ``/blob/...`` suffix is a location inside it, never part of its name.
    """

    try:
        parsed = urlsplit(raw_url)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
        "github.com",
        "www.github.com",
    }:
        return None
    parts = [part for part in unquote(parsed.path).strip("/").split("/") if part]
    if len(parts) < 2:
        return None
    # A clone URL ("…/name.git") names the same repository as its page URL.
    name = parts[1].removesuffix(".git").removesuffix(".GIT")
    if not name:
        return None
    return parts[0], name


def _github_repo_slug(raw_url: str) -> str:
    """Return the lowercased 'owner/name' slug of a GitHub repository URL."""

    identity = github_owner_name(raw_url)
    return f"{identity[0]}/{identity[1]}".lower() if identity else ""


def optional_all_projects_url() -> str | None:
    """Return the public gallery URL when the active URLConf exposes it."""

    try:
        return reverse("all_projects")
    except NoReverseMatch:
        return None


def _scope_objects(course_slug, cohort_identifier, project_slug):
    family = cohort = project = None
    if course_slug and cohort_identifier is None and project_slug:
        cohort = get_object_or_404(
            Cohort,
            slug=course_slug,
            visible=True,
            course__visible=True,
        )
        family = cohort.course
    else:
        if course_slug:
            family = get_object_or_404(Course, slug=course_slug, visible=True)
        if cohort_identifier:
            cohort = get_object_or_404(
                Cohort,
                course=family,
                identifier=str(cohort_identifier),
                visible=True,
            )
    if project_slug:
        project = get_object_or_404(Project, course=cohort, slug=project_slug)
    return family, cohort, project


def _project_scope_objects(course_slug, cohort_identifier, project_slug):
    family, cohort, project = _scope_objects(course_slug, cohort_identifier, project_slug)
    if project is not None and cohort is not None:
        project.course = cohort
    return family, cohort, project


def _choice_rows(submissions):
    # One row per distinct (course, cohort, assignment) facet; a plain
    # DISTINCT, not a per-group COUNT(DISTINCT ...) nobody reads.
    return list(
        submissions.order_by()
        .values(
            "project__course__course__slug",
            "project__course__course__title",
            "project__course__identifier",
            "project__slug",
            "project__title",
        )
        .distinct()
    )


def _filter_choices(
    rows,
    *,
    selected_course="",
    selected_cohort="",
    family=None,
    cohort=None,
    project=None,
):
    """Compute the Course/Cohort/Assignment option lists, each narrowed by
    what was already picked -- selecting a course should not still offer
    every other course's cohorts, and selecting a cohort (or a course with
    only one) should not still offer every other cohort's assignments.
    ``selected_course``/``selected_cohort`` come from the submitted filter
    values (or the route's own scope, for the family/cohort-scoped pages),
    the same request round trip this filter bar already uses for every
    other filter -- there is no separate client-side cascade to keep in
    sync.
    """

    courses = {
        (row["project__course__course__slug"], row["project__course__course__title"])
        for row in rows
    }
    cohort_rows = (
        [row for row in rows if row["project__course__course__slug"] == selected_course]
        if selected_course
        else []
    )
    # The Course select beside it already names the course, so a cohort is
    # just its identifier ("2026"), never "Data Engineering Zoomcamp · 2026".
    cohorts = {
        (row["project__course__identifier"], row["project__course__identifier"])
        for row in cohort_rows
    }
    project_rows = (
        [row for row in cohort_rows if row["project__course__identifier"] == selected_cohort]
        if selected_cohort
        else []
    )
    projects = {
        (
            row["project__slug"],
            row["project__title"],
        )
        for row in project_rows
    }
    if family:
        courses.add((family.slug, family.title))
    if cohort:
        cohorts.add((cohort.identifier, cohort.identifier))
    if project:
        projects.add((project.slug, project.title))
    return (
        sorted(courses, key=lambda item: (item[1].casefold(), item[0])),
        sorted(cohorts, key=lambda item: item[1].casefold(), reverse=True),
        sorted(projects, key=lambda item: item[1].casefold()),
    )


def _gallery_filters(request, rows, family=None, cohort=None, project=None):
    data = request.GET.copy()
    data.pop("page", None)
    if family:
        data["course"] = family.slug
    if cohort:
        data["cohort"] = cohort.identifier
    if project:
        data["project"] = project.slug
    if "sort" not in data:
        data["sort"] = "cohort"

    filters = ProjectGalleryFilters(data)
    courses, cohorts, projects = _filter_choices(
        rows,
        selected_course=data.get("course", ""),
        selected_cohort=data.get("cohort", ""),
        family=family,
        cohort=cohort,
        project=project,
    )
    cast(forms.ChoiceField, filters.fields["course"]).choices = [("", "All courses"), *courses]
    cast(forms.ChoiceField, filters.fields["cohort"]).choices = [("", "All cohorts"), *cohorts]
    cast(forms.ChoiceField, filters.fields["project"]).choices = [
        ("", "All assignments"),
        *projects,
    ]
    # The dependency is strict, including without JavaScript: Course unlocks
    # Cohort, and a valid Cohort unlocks Assignment.
    if not data.get("course"):
        cast(forms.ChoiceField, filters.fields["cohort"]).widget.attrs.update(
            {"disabled": True, "aria-describedby": "id_cohort-help"}
        )
    if not data.get("cohort"):
        cast(forms.ChoiceField, filters.fields["project"]).widget.attrs.update(
            {"disabled": True, "aria-describedby": "id_project-help"}
        )
    duplicate_fields = [
        name
        for name in ("course", "cohort", "project", "sort")
        if len(request.GET.getlist(name)) > 1
    ]
    if duplicate_fields:
        filters.is_valid()
        for name in duplicate_fields:
            filters.add_error(name, "Choose one value.")
    return filters, courses


def _apply_filters(submissions, filters):
    if not filters.is_valid():
        return submissions.none()
    values = filters.cleaned_data
    if values["course"]:
        submissions = submissions.filter(project__course__course__slug=values["course"])
    if values["cohort"]:
        submissions = submissions.filter(project__course__identifier=values["cohort"])
    if values["project"]:
        submissions = submissions.filter(project__slug=values["project"])
    if values["sort"] == "recent":
        return submissions.order_by("repo_gone", "-submitted_at", "-pk")
    if values["sort"] == "votes":
        return submissions.order_by("repo_gone", "-vote_count", "-submitted_at", "-pk")
    return submissions.order_by(*submissions.query.order_by, "pk")


def decorate_gallery_rows(submissions, family=None, cohort=None, project=None):
    slugs: dict[str, ProjectRepoEnrichment | None] = {}
    for submission in submissions:
        submission.cohort = cohort or submission.project.course
        submission.family = family or submission.cohort.course
        submission.assignment = project or submission.project
        submission.repository_label, submission.repository_url = _repository_identity(
            submission.github_link
        )
        # A row names the repository by its ``owner/name`` slug -- never the
        # host, and never a ``/tree/<branch>/<dir>`` path inside it.
        identity = github_owner_name(submission.github_link)
        if identity is not None:
            submission.repository_label = f"{identity[0]}/{identity[1]}"
        else:
            submission.repository_label = submission.repository_label.removeprefix("github.com/")
        submission.repository_owner_name = f"{identity[0]}/{identity[1]}" if identity else ""
        # The bare repository name, for a card whose byline names the owner.
        submission.repository_name = identity[1] if identity else submission.repository_label
        # A slug has no spaces to wrap at; a zero-width break after each
        # separator lets a long one wrap at "/" or "_" rather than mid-word.
        submission.repository_label = submission.repository_label.replace("/", "/\u200b").replace(
            "_", "_\u200b"
        )
        slug = _github_repo_slug(submission.github_link)
        submission.repo_slug = slug
        if slug:
            slugs.setdefault(slug, None)
    if slugs:
        for found_enrichment in ProjectRepoEnrichment.objects.filter(repo_lower__in=slugs):
            slugs[found_enrichment.repo_lower] = found_enrichment
    for submission in submissions:
        enrichment = slugs.get(submission.repo_slug)
        submission.repo_enrichment = enrichment
        if enrichment is not None and not enrichment.is_unavailable and enrichment.effective_url:
            # The repository was renamed after submission; link its current
            # location while the card keeps the slug the cohort knows.
            submission.repository_url = enrichment.effective_url


def _one_query_value(request, name: str) -> str:
    values = request.GET.getlist(name)
    if len(values) > 1:
        raise Http404
    return values[0] if values else ""


def gallery_path(family: Course | None = None, cohort: Cohort | None = None) -> str:
    """The canonical gallery path for a scope: site, one course, or one cohort.

    The hierarchy is the path (``/courses/projects``,
    ``/courses/<course>/projects``, ``/courses/<course>/<cohort>/projects``);
    everything else a reader picks (assignment, sort, page) is a query.
    """

    if cohort is not None:
        return reverse("cohort_projects", args=[cohort.course.slug, cohort.identifier])
    if family is not None:
        return reverse("family_projects", args=[family.slug])
    return reverse("all_projects")


def _gallery_query(
    request, cohort: Cohort | None, *, strict_project: bool = True
) -> dict[str, str]:
    """The validated non-hierarchy state a gallery URL carries.

    A duplicate or malformed value is a 404 rather than a guess; an unknown
    parameter (the retired ``hide_unavailable`` among them) is dropped. On a
    scope redirect (``strict_project=False``) an assignment the target cohort
    does not have is dropped: it is a stale value from the previous scope.
    """

    query: dict[str, str] = {}
    project_slug = _one_query_value(request, "project")
    if project_slug:
        project = (
            Project.objects.filter(course=cohort, slug=project_slug).first() if cohort else None
        )
        if project is not None:
            query["project"] = project.slug
        elif strict_project:
            raise Http404
    sort = _one_query_value(request, "sort")
    if sort:
        if sort not in GALLERY_SORTS:
            raise Http404
        if sort != "cohort":
            query["sort"] = sort
    page = _one_query_value(request, "page")
    if page:
        if not page.isascii() or not page.isdigit() or int(page) < 1:
            raise Http404
        if int(page) > 1:
            query["page"] = str(int(page))
    return query


def _scope_redirect(
    request, family: Course | None = None, cohort: Cohort | None = None
) -> HttpResponse | None:
    """301 a ``?course=``/``?cohort=`` URL to the canonical path of that scope.

    The old flat gallery spelled the hierarchy as a query, and a filter form
    submitted without JavaScript still does. The query names the scope the
    reader asked for: a course other than the route's own starts from that
    course with no cohort, unless the query names one of its cohorts. A
    cohort the new course does not have is dropped with its assignment (a
    stale value from the previous course select); one that does not exist
    under the route's own course is a 404.
    """

    if not {"course", "cohort"}.intersection(request.GET):
        return None
    supplied_course = _one_query_value(request, "course")
    supplied_cohort = _one_query_value(request, "cohort")
    target_family = family
    course_changed = False
    if "course" in request.GET:
        if supplied_course:
            if family is None or supplied_course != family.slug:
                target_family = get_object_or_404(Course, slug=supplied_course, visible=True)
                course_changed = family is not None
        else:
            target_family = None
            course_changed = family is not None
    target_cohort = None if course_changed or target_family is None else cohort
    if "cohort" in request.GET:
        target_cohort = None
        if supplied_cohort and target_family is not None:
            target_cohort = Cohort.objects.filter(
                course=target_family, identifier=supplied_cohort, visible=True
            ).first()
            if target_cohort is None and not course_changed:
                raise Http404
    query = _gallery_query(request, target_cohort, strict_project=False)
    return HttpResponsePermanentRedirect(
        _with_query(gallery_path(target_family, target_cohort), query)
    )


@require_http_methods(["GET", "HEAD"])
def site_project_gallery_view(request) -> HttpResponse:
    """``/courses/projects``: every learner project, across every course."""

    return _scope_redirect(request) or _shared_cache_policy(request, _render_gallery(request))


@require_http_methods(["GET", "HEAD"])
def family_projects_view(request, course_slug: str) -> HttpResponse:
    """``/courses/<course>/projects``: one course's learner projects.

    The same path once meant one cohort, looked up by its cohort slug
    (``/courses/de-zoomcamp-2024/projects``); such a path 301s to that
    cohort's canonical gallery. Family and cohort slugs never coincide.
    """

    family = Course.objects.filter(slug=course_slug, visible=True).first()
    if family is None:
        cohort = get_object_or_404(Cohort, slug=course_slug, visible=True, course__visible=True)
        return _scope_redirect(request, cohort.course, cohort) or HttpResponsePermanentRedirect(
            _with_query(gallery_path(cohort=cohort), _gallery_query(request, cohort))
        )
    return _scope_redirect(request, family) or _shared_cache_policy(
        request, _render_gallery(request, family)
    )


@require_http_methods(["GET", "HEAD"])
def cohort_projects_view(request, course_slug: str, cohort_identifier: str) -> HttpResponse:
    """``/courses/<course>/<cohort>/projects``: one cohort's learner projects."""

    family, cohort, _project = _scope_objects(course_slug, cohort_identifier, None)
    return _scope_redirect(request, family, cohort) or _shared_cache_policy(
        request, _render_gallery(request, family, cohort)
    )


@require_http_methods(["GET", "HEAD"])
def family_projects_all_redirect(request, course_slug: str) -> HttpResponse:
    """``/courses/<course>/projects/all``, the old family gallery path."""

    family, _cohort, _project = _scope_objects(course_slug, None, None)
    return _scope_redirect(request, family) or HttpResponsePermanentRedirect(
        _with_query(gallery_path(family), _gallery_query(request, None))
    )


def _with_query(path: str, query: dict[str, str]) -> str:
    return f"{path}?{urlencode(query)}" if query else path


def project_gallery_view(
    request,
    course_slug: str | None = None,
    cohort_identifier: str | int | None = None,
    project_slug: str | None = None,
):
    """One assignment's submission list (``…/project/<slug>/list``), with votes."""

    if request.method == "POST":
        family, cohort, project = _scope_objects(course_slug, cohort_identifier, project_slug)
    else:
        # Public rows; a 404 raises out of the builder and is never stored.
        family, cohort, project = shared_public_value(
            "project-list-scope",
            lambda: _project_scope_objects(course_slug, cohort_identifier, project_slug),
            parts=(course_slug or "", cohort_identifier or "", project_slug or ""),
        )
    if request.method == "POST":
        if project is None:
            raise ValueError("Only an assignment-scoped gallery accepts votes")
        return project_vote_response(request, cohort, project)
    return _render_gallery(request, family, cohort, project)


def _render_gallery(
    request,
    family: Course | None = None,
    cohort: Cohort | None = None,
    project: Project | None = None,
):
    """Render a gallery scope through the one filterable gallery template.

    The scope comes from the path alone; ``_scope_redirect`` has already sent
    any ``?course=``/``?cohort=`` request to its canonical path.
    """

    all_public_submissions = site_project_submissions()
    eligible_submissions = all_public_submissions.filter(passed=True)

    def build_facet_rows() -> list[dict]:
        rows = _choice_rows(eligible_submissions)
        if cohort is not None:
            # A cohort gallery replaces the old cohort listing and therefore stays
            # valid for a cohort whose only public submissions are not passed. Add
            # only that exact scope; never disclose unrelated failed-only facets.
            rows.extend(
                _choice_rows(
                    all_public_submissions.filter(
                        project__course__course__slug=cohort.course.slug,
                        project__course__identifier=cohort.identifier,
                    )
                )
            )
        return rows

    # The facets are the same for every viewer: shared across workers and
    # viewers (signed-in requests bypass the anonymous page cache).
    facet_rows = list(
        shared_public_value(
            "project-gallery-facets",
            build_facet_rows,
            parts=(cohort.pk if cohort is not None else "",),
            ttl=GALLERY_SHARED_TTL_SECONDS,
        )
    )
    filters, courses = _gallery_filters(request, facet_rows, family, cohort, project)

    context = {}
    public_rows_decorated = False
    if project:
        viewer_state = project_viewer_state(project, cohort, request.user)
        public_rows = None
        if not request.user.is_authenticated:
            # An anonymous reader has no votes, reviews or own submission, so
            # the whole row list is public: one worker builds it (the vote and
            # review counts are the expensive part) for every anonymous miss.
            # A signed-in reader keeps fresh rows, so a vote they just cast
            # shows in its count at once.
            public_rows = _shared_project_rows(family, cohort, project)
            public_rows_decorated = True
        submissions_page = project_submissions_page(
            request, project, viewer_state, submissions_list=public_rows
        )
        context.update(projects_list_context(cohort, project, submissions_page, viewer_state))
    else:
        # A cohort gallery keeps the old cohort listing's passed and
        # not-passed rows. Wider discovery remains passed-only.
        submissions_page = _shared_gallery_page(
            all_public_submissions if cohort is not None else eligible_submissions,
            filters,
            request.GET.get("page"),
            family=family,
            cohort=cohort,
        )
        paginator = submissions_page.paginator
        requested_pages = request.GET.getlist("page")
        if requested_pages and requested_pages != [str(submissions_page.number)]:
            # A malformed, duplicated or out-of-range page renders the nearest
            # real page; that variant must never become a shared cache entry.
            request.private_response_required = True
        context.update(
            {
                "submissions": submissions_page.object_list,
                "submissions_page": submissions_page,
                "page_range": paginator.get_elided_page_range(
                    submissions_page.number, on_each_side=1, on_ends=1
                ),
            }
        )

    if project is not None and not public_rows_decorated:
        # The non-assignment page and the anonymous assignment rows arrive
        # decorated from the shared cache.
        decorate_gallery_rows(submissions_page.object_list, family, cohort, project)
    # The path carries the scope, so a page link carries only what the reader
    # picked inside it: the assignment and the sort.
    query = ""
    if filters.is_valid() and project is None:
        query = urlencode(
            {
                key: value
                for key, value in filters.cleaned_data.items()
                if key in {"project", "sort"}
                and value
                and not (key == "sort" and value == "cohort")
            }
        )
    scope_path = gallery_path(family, cohort)
    context.update(
        {
            "course_family": family,
            "course": cohort,
            "project": project,
            "gallery_filters": filters,
            "gallery_total": submissions_page.paginator.count,
            "gallery_course_count": len(courses),
            "gallery_has_filters": bool(family or cohort or project or query or filters.errors),
            "gallery_empty_is_filtered": bool(
                filters.errors or {"project", "sort"}.intersection(request.GET)
            ),
            "gallery_url": optional_all_projects_url() or request.path,
            "gallery_scope_url": scope_path,
            "gallery_is_indexable": project is None and cohort is None and not request.GET,
            "pagination_querystring": f"&{query}" if query else "",
            "is_project_gallery": project is not None,
        }
    )
    if project is None:
        context["canonical_url"] = f"https://datatalks.club{scope_path}"
        context["breadcrumb_json_ld"] = _breadcrumb_json_ld(family, cohort, scope_path)
    return render(request, "projects/site_gallery.html", context)


def _shared_project_rows(family, cohort, project) -> list:
    """An assignment's public submission rows, decorated, shared across viewers."""

    def build() -> list:
        rows = project_submission_rows(project)
        decorate_gallery_rows(rows, family, cohort, project)
        return rows

    return list(
        shared_public_value(
            "project-list-rows",
            build,
            parts=(project.pk,),
            ttl=GALLERY_SHARED_TTL_SECONDS,
        )
    )


class _CountOnly:
    """Stands in for the paginated queryset of a page rebuilt from the cache."""

    def __init__(self, count: int) -> None:
        self._count = count

    def count(self) -> int:
        return self._count

    def __len__(self) -> int:
        return self._count


def _shared_gallery_page(submissions, filters, raw_page, *, family, cohort) -> Page:
    """One public gallery page (rows decorated, total count) shared across viewers.

    Nothing here depends on the viewer: the scope comes from the path, the
    filters and page from the query, and the rows are public submissions.  The
    key holds only those public selectors; the cached value holds the page
    number, the total and the decorated rows, and the ``Page`` is rebuilt per
    request around them.
    """

    selectors: tuple = ("invalid",)
    if filters.is_valid():
        selectors = tuple(sorted((key, str(value)) for key, value in filters.cleaned_data.items()))

    def build() -> tuple[int, int, list]:
        page = paginate_submissions(
            _apply_filters(submissions, filters), raw_page, SITE_PROJECT_SUBMISSIONS_PAGE_SIZE
        )
        rows = list(page.object_list)
        decorate_gallery_rows(rows, family, cohort)
        return page.number, page.paginator.count, rows

    number, total, rows = shared_public_value(
        "project-gallery-page",
        build,
        parts=(
            family.pk if family is not None else "",
            cohort.pk if cohort is not None else "",
            selectors,
            "" if raw_page is None else str(raw_page),
        ),
        ttl=GALLERY_SHARED_TTL_SECONDS,
    )
    paginator: Paginator = Paginator(
        cast(list, _CountOnly(total)), SITE_PROJECT_SUBMISSIONS_PAGE_SIZE
    )
    return Page(rows, number, paginator)


def _breadcrumb_json_ld(family: Course | None, cohort: Cohort | None, scope_path: str) -> str:
    """The gallery's ``BreadcrumbList``: the drawn trail, ending with the page."""

    levels = [("Courses", reverse("course_list"))]
    if family is not None:
        levels.append((family.title, reverse("course_family", args=[family.slug])))
    if cohort is not None:
        levels.append(
            (cohort.identifier, reverse("cohort", args=[cohort.course.slug, cohort.identifier]))
        )
    levels.append(("Projects", scope_path))
    document = {
        "@context": "https://schema.org",
        "@type": "BreadcrumbList",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": position,
                "name": name,
                "item": f"https://datatalks.club{path}",
            }
            for position, (name, path) in enumerate(trail(*levels).published_items(), start=1)
        ],
    }
    return json.dumps(document, ensure_ascii=False).replace("<", "\\u003c")


def _shared_cache_policy(request, response: HttpResponse) -> HttpResponse:
    """The browser policy for a gallery page the anonymous cache may share.

    A malformed, duplicated or out-of-range page renders the nearest real page;
    that variant must never become a shared cache entry. Otherwise spec 02's
    catalogue policy applies; ResponsePolicyMiddleware still makes every
    filtered or credentialed response private on the way out.
    """

    if getattr(request, "private_response_required", False):
        apply_private_no_store(response)
    elif not response.has_header("Cache-Control"):
        response["Cache-Control"] = "max-age=0, must-revalidate"
    return response
