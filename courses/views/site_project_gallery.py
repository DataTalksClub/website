import json
from typing import cast
from urllib.parse import unquote, urlencode, urlsplit

from django import forms
from django.core.paginator import Page, Paginator
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_http_methods

from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.breadcrumbs import trail
from core.middleware import apply_private_no_store
from core.shared_public_cache import shared_public_value
from courses.models.cohort import Cohort, Course
from courses.models.project import Project
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.views.project_gallery_groups import site_project_submissions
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
    year = forms.ChoiceField(
        label="Cohort", required=False, widget=forms.Select(attrs={"class": "field-input"})
    )
    assignment = forms.ChoiceField(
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
    """The filter form: ``course`` (site page), ``year``, ``assignment``, ``sort``.

    ``cohort``/``project`` are the fixed scope of an assignment's own list
    page; on a gallery every filter is a plain GET parameter.
    """

    data = request.GET.copy()
    data.pop("page", None)
    if family:
        data["course"] = family.slug
    if cohort:
        data["year"] = cohort.identifier
    if project:
        data["assignment"] = project.slug
    # A year only means something inside a course, an assignment only inside
    # a year: a stale lower filter is dropped, never refused.
    if not data.get("course"):
        data.pop("year", None)
    if not data.get("year"):
        data.pop("assignment", None)
    if "sort" not in data:
        data["sort"] = "cohort"

    filters = ProjectGalleryFilters(data)
    courses, cohorts, projects = _filter_choices(
        rows,
        selected_course=data.get("course", ""),
        selected_cohort=data.get("year", ""),
        family=family,
        cohort=cohort,
        project=project,
    )
    cast(forms.ChoiceField, filters.fields["course"]).choices = [("", "All courses"), *courses]
    cast(forms.ChoiceField, filters.fields["year"]).choices = [("", "All cohorts"), *cohorts]
    cast(forms.ChoiceField, filters.fields["assignment"]).choices = [
        ("", "All assignments"),
        *projects,
    ]
    # The dependency is strict, including without JavaScript: Course unlocks
    # Cohort, and a valid Cohort unlocks Assignment.
    if not data.get("course"):
        cast(forms.ChoiceField, filters.fields["year"]).widget.attrs.update(
            {"disabled": True, "aria-describedby": "id_year-help"}
        )
    if not data.get("year"):
        cast(forms.ChoiceField, filters.fields["assignment"]).widget.attrs.update(
            {"disabled": True, "aria-describedby": "id_assignment-help"}
        )
    duplicate_fields = [
        name
        for name in ("course", "year", "assignment", "sort")
        if len(request.GET.getlist(name)) > 1
    ]
    if duplicate_fields:
        filters.is_valid()
        for name in duplicate_fields:
            filters.add_error(name, "Choose one value.")
    return filters, courses


#: Filters a shared gallery page may carry (``core.cache_policy.QUERY_ALLOWLISTS``).
_SHARED_FILTER_KEYS = ("year", "assignment", "sort")


def _keep_unbounded_filters_private(request, filters) -> None:
    """Make a filtered page private unless every filter it carries was accepted as-is.

    The galleries' filters are page-cache keys (intake 949f18e6).  An unknown
    assignment or sort renders an empty, invalid form and a stale filter is
    dropped silently -- both are 200s whose value is arbitrary text, so storing
    them would let any visitor mint new cache entries.  Only a valid form whose
    cleaned value equals every supplied value (a real cohort, assignment or
    sort) may be shared.
    """

    supplied = {key: request.GET.getlist(key) for key in _SHARED_FILTER_KEYS if key in request.GET}
    if not supplied:
        return
    if not filters.is_valid() or any(
        values != [str(filters.cleaned_data.get(key) or "")] for key, values in supplied.items()
    ):
        request.private_response_required = True


def _apply_filters(submissions, filters):
    if not filters.is_valid():
        return submissions.none()
    values = filters.cleaned_data
    if values["course"]:
        submissions = submissions.filter(project__course__course__slug=values["course"])
    if values["year"]:
        submissions = submissions.filter(project__course__identifier=values["year"])
    if values["assignment"]:
        submissions = submissions.filter(project__slug=values["assignment"])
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


def gallery_path(
    family: Course | None = None, cohort: Cohort | None = None, project: Project | None = None
) -> str:
    """The gallery URL for a scope: the site gallery, or one course's gallery.

    There is one gallery per course (``/courses/<course>/projects``); a cohort
    or an assignment is a plain GET filter on it
    (``/courses/de-zoomcamp/projects?year=2026&assignment=project3``).
    """

    if cohort is not None:
        query = {"year": cohort.identifier}
        if project is not None:
            query["assignment"] = project.slug
        return _with_query(reverse("family_projects", args=[cohort.course.slug]), query)
    if family is not None:
        return reverse("family_projects", args=[family.slug])
    return reverse("all_projects")


def _check_scope_query(request, family: Course | None = None) -> None:
    """Validate the ``?course=``/``?year=`` filters a gallery page carries.

    Filtering never changes the page: the filters are plain GET parameters
    on the path the reader is on. A course or cohort that does not exist, is
    hidden, or contradicts the page's own course is a 404 rather than a
    guess; a year with no course on the site-wide page names nothing and is
    ignored.
    """

    supplied_course = _one_query_value(request, "course")
    supplied_year = _one_query_value(request, "year")
    if family is None:
        if supplied_course:
            family = get_object_or_404(Course, slug=supplied_course, visible=True)
    elif supplied_course and supplied_course != family.slug:
        raise Http404
    if supplied_year and family is not None:
        if not Cohort.objects.filter(
            course=family, identifier=supplied_year, visible=True
        ).exists():
            raise Http404


@require_http_methods(["GET", "HEAD"])
def site_project_gallery_view(request) -> HttpResponse:
    """``/courses/projects``: every learner project, across every course."""

    _check_scope_query(request)
    return _shared_cache_policy(request, _render_gallery(request))


@require_http_methods(["GET", "HEAD"])
def family_projects_view(request, course_slug: str) -> HttpResponse:
    """``/courses/<course>/projects``: one course's learner projects.

    The same path once meant one cohort, looked up by its cohort slug
    (``/courses/de-zoomcamp-2024/projects``); such a path 301s to the
    course's gallery filtered to that cohort. Family and cohort slugs never
    coincide.
    """

    family = Course.objects.filter(slug=course_slug, visible=True).first()
    if family is None:
        cohort = get_object_or_404(Cohort, slug=course_slug, visible=True, course__visible=True)
        return HttpResponsePermanentRedirect(gallery_path(cohort=cohort))
    _check_scope_query(request, family)
    return _shared_cache_policy(request, _render_gallery(request, family))


@require_http_methods(["GET", "HEAD"])
def family_projects_all_redirect(request, course_slug: str) -> HttpResponse:
    """``/courses/<course>/projects/all``, the old family gallery path."""

    family, _cohort, _project = _scope_objects(course_slug, None, None)
    query = {
        key: value
        for key in ("year", "assignment", "sort")
        if (value := _one_query_value(request, key))
    }
    return HttpResponsePermanentRedirect(_with_query(gallery_path(family), query))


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

    The scope is the path (the site, one course, or one assignment's list
    page); ``?course=``/``?year=``/``?assignment=``/``?sort=`` narrow it in
    place (``_check_scope_query`` has already validated them).
    """

    all_public_submissions = site_project_submissions()
    eligible_submissions = all_public_submissions.filter(passed=True)
    # The course whose cohorts and assignments the selects offer: the page's
    # own, or the one picked on the site page (``_check_scope_query`` has
    # already refused an unknown or hidden one).
    selected_course = family.slug if family is not None else _one_query_value(request, "course")

    def build_facet_rows() -> list[dict]:
        # The site gallery lists passed work only, so its course list comes
        # from passed rows. A picked year lists passed and not-passed rows, so
        # the selected course offers every cohort and assignment it has public
        # submissions for -- never another course's failed-only facets.
        rows = _choice_rows(eligible_submissions) if family is None else []
        if selected_course:
            rows.extend(
                _choice_rows(
                    all_public_submissions.filter(project__course__course__slug=selected_course)
                )
            )
        return rows

    # The facets are the same for every viewer: shared across workers and
    # viewers (signed-in requests bypass the anonymous page cache).
    facet_rows = list(
        shared_public_value(
            "project-gallery-facets",
            build_facet_rows,
            parts=("site" if family is None else "course", selected_course or ""),
            ttl=GALLERY_SHARED_TTL_SECONDS,
        )
    )
    filters, courses = _gallery_filters(request, facet_rows, family, cohort, project)
    _keep_unbounded_filters_private(request, filters)
    year_picked = bool(filters.is_valid() and filters.cleaned_data.get("year"))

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
        # One cohort (a picked year) lists its passed and
        # not-passed rows, with their status. Wider discovery is passed-only.
        submissions_page = _shared_gallery_page(
            request,
            all_public_submissions if year_picked else eligible_submissions,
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
    # A page link carries what the reader picked on this page.
    query = ""
    if filters.is_valid() and project is None:
        picked = {"year", "assignment", "sort"}
        if family is None:
            picked.add("course")
        query = urlencode(
            {
                key: value
                for key, value in filters.cleaned_data.items()
                if key in picked and value and not (key == "sort" and value == "cohort")
            }
        )
    scope_path = gallery_path(family)
    context.update(
        {
            "course_family": family,
            "course": cohort,
            "project": project,
            "gallery_filters": filters,
            "gallery_total": submissions_page.paginator.count,
            "gallery_course_count": len(courses),
            "gallery_has_filters": bool(family or project or query or filters.errors),
            "gallery_empty_is_filtered": bool(
                filters.errors or {"course", "year", "assignment", "sort"}.intersection(request.GET)
            ),
            "gallery_url": optional_all_projects_url() or request.path,
            # Filters are GET parameters on the course's (or the site's) one
            # gallery path; the form never navigates anywhere else.
            "gallery_scope_url": scope_path,
            # The page's own course is its path, not a filter.
            "gallery_scope_fields": ["course"] if family else [],
            # A filtered variant is noindex and canonical to the unfiltered page.
            "gallery_is_indexable": project is None and not request.GET,
            "pagination_querystring": f"&{query}" if query else "",
            "is_project_gallery": project is not None,
        }
    )
    if project is None:
        context["canonical_url"] = f"https://datatalks.club{scope_path}"
        context["breadcrumb_json_ld"] = _breadcrumb_json_ld(family, None, scope_path)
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
            prefetch=False,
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


def _gallery_selectors(filters) -> tuple:
    if filters.is_valid():
        return tuple(sorted((key, str(value)) for key, value in filters.cleaned_data.items()))
    return ("invalid",)


def _ordered_gallery_pks(submissions, filters, *, family, cohort, selectors) -> list[int]:
    """Every gallery row's primary key in display order, shared for one minute per filter set.

    Sorting the whole gallery (about 5,400 passed rows site-wide, each with a
    correlated ``repo_gone`` check) and counting it used to run on every page
    of a walk through ``?page=N``; the ordered list is about 30 KB, so one
    build serves every page of the same selection, and the count is its length.
    Read on its own (``prefetch=False``): one path carries many filter sets.
    """

    return shared_public_value(
        "project-gallery-pks",
        lambda: list(_apply_filters(submissions, filters).values_list("pk", flat=True)),
        parts=(
            family.pk if family is not None else "",
            cohort.pk if cohort is not None else "",
            selectors,
        ),
        ttl=GALLERY_SHARED_TTL_SECONDS,
        prefetch=False,
    )


def _shared_gallery_page(request, submissions, filters, raw_page, *, family, cohort) -> Page:
    """One public gallery page (rows decorated, total count) shared across viewers.

    Nothing here depends on the viewer: the scope comes from the path, the
    filters and page from the query, and the rows are public submissions.  The
    key holds only those public selectors; the cached value holds the page
    number, the total and the decorated rows, and the ``Page`` is rebuilt per
    request around them.

    The page is cut from the shared ordered primary keys (no ``COUNT``, no
    sort) and hydrated with one ``in_bulk``.  An anonymous request that the
    page cache is about to store builds the page directly: the stored HTML is
    what the next reader gets, so a second ~120 KB copy of the rows would only
    be written, never read (intake d981bebb).
    """

    selectors = _gallery_selectors(filters)

    def build() -> tuple[int, int, list]:
        pks = _ordered_gallery_pks(
            submissions, filters, family=family, cohort=cohort, selectors=selectors
        )
        page = Paginator(pks, SITE_PROJECT_SUBMISSIONS_PAGE_SIZE).get_page(raw_page)
        page_ids = list(page.object_list)
        found = submissions.order_by().filter(pk__in=page_ids).in_bulk() if page_ids else {}
        rows = [found[pk] for pk in page_ids if pk in found]
        decorate_gallery_rows(rows, family, cohort)
        return page.number, len(pks), rows

    if request.META.get(PAGE_CACHE_ENVIRON_KEY) == "miss":
        number, total, rows = build()
    else:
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
            prefetch=False,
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
