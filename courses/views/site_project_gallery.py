import json
from datetime import UTC, datetime, timedelta
from sys import intern
from typing import cast
from urllib.parse import unquote, urlencode, urlsplit

from community_base.coursework.project_criteria import max_points
from django import forms
from django.core.paginator import Page, Paginator
from django.db.models import F, FilteredRelation, Q
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_http_methods

from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.breadcrumbs import trail
from core.middleware import apply_private_no_store
from core.page_cache import (
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    PAGE_DEPENDENCIES_ATTR,
    PAGE_TTL_CAP_ATTR,
)
from core.shared_public_cache import prefetch_shared_public_many, shared_public_value
from courses.models.cohort import Cohort, Course
from courses.models.project import (
    UNAVAILABLE_REPO_STATUSES,
    Project,
    ProjectState,
    ProjectSubmission,
    RepoStatus,
    criteria_for_project,
    project_yaml_criteria,
)
from courses.models.project_repo_enrichment import ProjectRepoEnrichment
from courses.services import project_gallery_facets
from courses.services.project_facets import CHIP_KEYS, scope_for_family
from courses.services.project_gallery_links import folder_url, github_location, project_key
from courses.versioned_cache import PROJECT_LIST_ROWS_CACHE
from courses.views.project_gallery_groups import site_project_submissions
from courses.views.project_submission_listing import (
    project_submission_row_tuples,
    project_submissions_page,
    projects_list_context,
)
from courses.views.project_submission_viewer import project_viewer_state
from courses.views.project_submission_votes import project_vote_response

SITE_PROJECT_SUBMISSIONS_PAGE_SIZE = 25
#: Vote counts and new submissions move with writes that may not bump the
#: page-cache generation promptly, so a shared gallery page lives one minute.
GALLERY_SHARED_TTL_SECONDS = 60
#: A picked course's whole row index and the site's course list serve every
#: selection under them, so one build per hour (and per generation) serves a
#: crawler's walk through every cohort, project, sort and page of a course.
#: Rows are hydrated fresh per page; only membership and order may lag (an
#: anonymous reader's stored page already may, for a day).
GALLERY_INDEX_TTL_SECONDS = 3600
#: The ordered primary-key list of one filter set: short, so a new project shows within a minute.
GALLERY_PKS_TTL_SECONDS = 60
#: The course index, its meta and selections are keyed on the course families
#: alone: an article sync, a settings edit or a release no longer re-keys the
#: 0.8 MB index (intake d981bebb); the TTL bounds enrichment staleness.
_COURSE_ROWS_GENERATION = (COURSE_CATALOGUE_FAMILY, COURSES_FAMILY)
#: The gallery's filters, in the order the form and every generated URL use.
GALLERY_FILTER_KEYS = ("course", "cohort", "project", "repos")
#: Facet keys a gallery card reads: its chips.
CARD_FACET_KEYS = CHIP_KEYS
#: Query keys an older gallery URL used, and the filter each one became.
LEGACY_FILTER_KEYS = {"year": "cohort", "assignment": "project"}


class ProjectGalleryFilters(forms.Form):
    course = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": "field-input"}))
    cohort = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": "field-input"}))
    project = forms.ChoiceField(required=False, widget=forms.Select(attrs={"class": "field-input"}))
    # Off by default: a removed repository is still part of its cohort's
    # history (title, author, result), so the gallery lists it -- muted,
    # unlinked and after every available one -- unless ?repos=available hides it.
    repos = forms.ChoiceField(
        label="Repositories",
        required=False,
        choices=(("", "Show all"), ("available", "Hide unavailable")),
        widget=forms.HiddenInput,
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
    if course_slug and project_slug:
        lookup: dict[str, object] = {
            "slug": project_slug,
            "course__visible": True,
            "course__course__visible": True,
        }
        if cohort_identifier is None:
            lookup["course__slug"] = course_slug
        else:
            lookup["course__course__slug"] = course_slug
            lookup["course__identifier"] = str(cohort_identifier)
        project = get_object_or_404(Project.objects.select_related("course__course"), **lookup)
        cohort = project.course
        family = cohort.course
        return family, cohort, project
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


def project_option_label(title: str) -> str:
    """A project's option text under the "Project" label: "Attempt 1", not
    "Project Attempt 1". A title that is only "Project" stays as it is."""

    rest = title[len("project ") :].strip() if title.casefold().startswith("project ") else ""
    # Only a word follows: "Project 1" stays "Project 1", never a bare "1".
    return rest[:1].upper() + rest[1:] if rest[:1].isalpha() else title


def _filter_choices(
    rows,
    *,
    selected_course="",
    selected_cohort="",
    family=None,
    cohort=None,
    project=None,
    picked_cohorts=(),
):
    """Compute the Course/Cohort/Project option lists, each narrowed by
    what was already picked -- selecting a course should not still offer
    every other course's cohorts, and selecting a cohort (or a course with
    only one) should not still offer every other cohort's projects.
    ``selected_course``/``selected_cohort`` come from the submitted filter
    values (or the scope of a project's own submission list),
    the same request round trip this filter bar already uses for every
    other filter -- there is no separate client-side cascade to keep in
    sync. ``picked_cohorts`` are the picked course's visible cohorts: one
    with no public submission yet is still a choice, and lists nothing.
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
    # A cohort of the picked course is a choice before its first public
    # submission too (owner, 2026-12-11): filtering to it lists nothing.
    cohorts.update((identifier, identifier) for identifier in picked_cohorts)
    project_rows = (
        [row for row in cohort_rows if row["project__course__identifier"] == selected_cohort]
        if selected_cohort
        else []
    )
    projects = {
        (row["project__slug"], project_option_label(row["project__title"])) for row in project_rows
    }
    if family:
        courses.add((family.slug, family.title))
    if cohort:
        cohorts.add((cohort.identifier, cohort.identifier))
    if project:
        projects.add((project.slug, project_option_label(project.title)))
    return (
        sorted(courses, key=lambda item: (item[1].casefold(), item[0])),
        sorted(cohorts, key=lambda item: item[1].casefold(), reverse=True),
        sorted(projects, key=lambda item: item[1].casefold()),
    )


def _gallery_filters(
    request, rows, family=None, cohort=None, project=None, picked_family=None, picked_cohorts=()
):
    """The filter form: ``course``, ``cohort``, ``project`` and ``sort``.

    ``family``/``cohort``/``project`` are the fixed scope of a project's own
    submission list; on the gallery every filter is a plain GET parameter.
    """

    data = request.GET.copy()
    data.pop("page", None)
    if family:
        data["course"] = family.slug
    if cohort:
        data["cohort"] = cohort.identifier
    if project:
        data["project"] = project.slug
    # A cohort only means something inside a course, a project only inside
    # a cohort: a stale lower filter is dropped, never refused.
    if not data.get("course"):
        data.pop("cohort", None)
    if not data.get("cohort"):
        data.pop("project", None)

    filters = ProjectGalleryFilters(data)
    courses, cohorts, projects = _filter_choices(
        rows,
        selected_course=data.get("course", ""),
        selected_cohort=data.get("cohort", ""),
        # A picked course with no listed work is still a valid choice.
        family=family or picked_family,
        cohort=cohort,
        project=project,
        # So is one of its cohorts: the visible ones its index already knows.
        picked_cohorts=picked_cohorts,
    )
    if data.get("cohort") and data["cohort"] not in {value for value, _ in cohorts}:
        # An unknown cohort names nothing: drop it (and the project scoped
        # to it) silently instead of refusing it (owner, 2026-12-11).
        data.pop("cohort", None)
        data.pop("project", None)
        filters = ProjectGalleryFilters(data)
        courses, cohorts, projects = _filter_choices(
            rows,
            selected_course=data.get("course", ""),
            selected_cohort="",
            family=family or picked_family,
            cohort=cohort,
            project=project,
            picked_cohorts=picked_cohorts,
        )
    cast(forms.ChoiceField, filters.fields["course"]).choices = [("", "All courses"), *courses]
    cast(forms.ChoiceField, filters.fields["cohort"]).choices = [("", "All cohorts"), *cohorts]
    cast(forms.ChoiceField, filters.fields["project"]).choices = [("", "All projects"), *projects]
    # The dependency is strict, including without JavaScript: Course unlocks
    # Cohort, and a valid Cohort unlocks Project.
    if not data.get("course"):
        cast(forms.ChoiceField, filters.fields["cohort"]).widget.attrs.update({"disabled": True})
    if not data.get("cohort"):
        cast(forms.ChoiceField, filters.fields["project"]).widget.attrs.update({"disabled": True})
    duplicate_fields = [name for name in GALLERY_FILTER_KEYS if len(request.GET.getlist(name)) > 1]
    if duplicate_fields:
        filters.is_valid()
        for name in duplicate_fields:
            filters.add_error(name, "Choose one value.")
    return filters, courses


#: Filters a shared gallery page may carry (``core.cache_policy.QUERY_ALLOWLISTS``).
_SHARED_FILTER_KEYS = GALLERY_FILTER_KEYS


def _keep_unbounded_filters_private(request, filters) -> None:
    """Make a filtered page private unless every filter it carries was accepted as-is.

    The galleries' filters are page-cache keys (intake 949f18e6).  An unknown
    project or sort renders an empty, invalid form and a stale filter is
    dropped silently -- both are 200s whose value is arbitrary text, so storing
    them would let any visitor mint new cache entries.  Only a valid form whose
    cleaned value equals every supplied value (a real course, cohort, project
    or sort) may be shared.
    """

    supplied = {key: request.GET.getlist(key) for key in _SHARED_FILTER_KEYS if key in request.GET}
    if not supplied:
        return
    if not filters.is_valid() or any(
        values != [str(filters.cleaned_data.get(key) or "")] for key, values in supplied.items()
    ):
        request.private_response_required = True


def _facet_selection(request, scope: str) -> dict[str, str]:
    """The facet filters a gallery request carries, validated for ``scope``.

    One value per facet; an unknown, duplicated or out-of-scope value is
    ignored and makes the response private (it is never a shared cache key).
    """

    selected: dict[str, str] = {}
    for param in project_gallery_facets.FACET_PARAMS:
        values = request.GET.getlist(param)
        if not values:
            continue
        if len(values) == 1 and project_gallery_facets.valid_value(param, values[0], scope):
            selected[param] = values[0]
        else:
            request.private_response_required = True
    return selected


def _facet_filters(submissions, filters, scope, selected, *, family) -> list[dict]:
    """The facet selects for the scope's projects (shared across viewers)."""

    def build() -> list[dict]:
        keys = {
            key
            for link in _apply_filters(submissions, filters)
            .order_by()
            .values_list("github_link", flat=True)
            .distinct()
            if (key := project_key(link))
        }
        return [
            {"param": item.param, "label": item.label, "choices": item.choices}
            for item in project_gallery_facets.facet_filters(keys, scope)
        ]

    shown = shared_public_value(
        "project-gallery-facet-options",
        build,
        parts=(family.pk if family is not None else "", scope, _gallery_selectors(filters)),
        ttl=GALLERY_INDEX_TTL_SECONDS,
        # Keyed by the selection, like the ordered pks and the page below:
        # one more key in the selection's explicit batch, never a manifest
        # entry a crawler's walk would churn.
        prefetch=False,
    )
    return [{**item, "selected": selected.get(item["param"], "")} for item in shown]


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
    if values.get("repos") == "available":
        submissions = submissions.filter(repo_gone=False)
    return submissions.order_by(*submissions.query.order_by, "pk")


def _options_max_score(option_lists) -> int | None:
    """The most points a rubric gives: every criterion at its best option."""

    total = 0
    for options in option_lists:
        scores = [
            option.get("score")
            for option in (options if isinstance(options, list) else [])
            if isinstance(option, dict)
        ]
        total += max((score for score in scores if isinstance(score, int)), default=0)
    return total or None


def _criteria_max_score(project: Project) -> int | None:
    return _options_max_score(criteria_for_project(project).values_list("options", flat=True))


def _assignment_max_score(project: Project) -> int | None:
    """One assignment's rubric maximum, computed directly (no cache)."""

    yaml_criteria = project_yaml_criteria(project)
    if yaml_criteria:
        return sum(max_points(criterion) for criterion in yaml_criteria) or None
    return _criteria_max_score(project)


def _build_assignment_max_scores() -> dict[int, int | None]:
    """The rubric maximum of every assignment, in a handful of queries.

    The same precedence ``project_max_score`` uses per assignment (criteria
    set or inline YAML first, else the ordered ReviewCriteria rubric), but
    batched: one project read (with its criteria set and cohort), one
    rubric-assignment read and one legacy-criteria read for all of them.
    """

    from courses.models.project import Project, ProjectCriteriaAssignment, ReviewCriteria

    projects = list(Project.objects.select_related("criteria_set", "course"))
    scored: dict[int, int | None] = {}
    plain: list[Project] = []
    for assignment in projects:
        yaml_criteria = project_yaml_criteria(assignment)
        if yaml_criteria:
            scored[assignment.pk] = (
                sum(max_points(criterion) for criterion in yaml_criteria) or None
            )
        else:
            plain.append(assignment)
    if plain:
        pks = [assignment.pk for assignment in plain]
        with_rubric = set(
            ProjectCriteriaAssignment.objects.filter(project_id__in=pks).values_list(
                "project_id", flat=True
            )
        )
        if with_rubric:
            grouped: dict[int, list] = {}
            rows = (
                ReviewCriteria.objects.filter(project_assignments__project_id__in=with_rubric)
                .order_by(
                    "project_assignments__project_id",
                    "project_assignments__position",
                    "project_assignments__id",
                )
                .values_list("project_assignments__project_id", "options")
            )
            for project_id, options in rows:
                grouped.setdefault(project_id, []).append(options)
            for project_id, option_lists in grouped.items():
                scored[project_id] = _options_max_score(option_lists)
        legacy = [
            assignment
            for assignment in plain
            if assignment.pk not in with_rubric
            and getattr(assignment.course, "curriculum_format", "legacy") == "legacy"
        ]
        if legacy:
            by_course: dict[int, list[int]] = {}
            for assignment in legacy:
                by_course.setdefault(assignment.course_id, []).append(assignment.pk)
            options_by_course: dict[int, list] = {}
            rows = (
                ReviewCriteria.objects.filter(course_id__in=sorted(by_course))
                .order_by("course_id", "id")
                .values_list("course_id", "options")
            )
            for course_id, options in rows:
                options_by_course.setdefault(course_id, []).append(options)
            for assignment in legacy:
                scored[assignment.pk] = _options_max_score(
                    options_by_course.get(assignment.course_id, [])
                )
        for assignment in plain:
            scored.setdefault(assignment.pk, None)
    return scored


def assignment_max_scores(prefetch: bool = True) -> dict[int, int | None]:
    """Every assignment's rubric maximum, as one small shared value.

    A gallery page used to read one ``project-max-score`` value per
    assignment on it -- up to 25 sequential shared reads on every page-cache
    miss. This is the same map in one value, so a build reads it once (and a
    warm request prefetches it with the page's other values). ``prefetch``
    mirrors ``shared_public_value``: the site gallery reads it with ``False``
    so it rides the selection's explicit batch instead of churning the
    path's manifest; every other reader keeps the manifest default.
    """

    return shared_public_value(
        "project-max-scores",
        _build_assignment_max_scores,
        parts=(),
        ttl=GALLERY_INDEX_TTL_SECONDS,
        prefetch=prefetch,
        own_generation=_COURSE_ROWS_GENERATION,
    )


def project_max_score(project: Project) -> int | None:
    """The most ``project_score`` points the project's rubric can give, or None.

    The same rubric scoring uses: the criteria set (or inline YAML criteria),
    else the project's ReviewCriteria, each criterion at its best option.
    """

    if project is None or project.pk is None:
        return None
    return assignment_max_scores().get(project.pk)


def _score_label(submission, max_scores: dict[int, int | None]) -> str:
    """``"21 / 24"``: the submission's final project score (the one pass/fail
    uses), never a single reviewer's. Empty before scoring has run and for a
    zero score, which means nothing was scored."""

    assignment = submission.assignment
    if not assignment.results_final or submission.project_score <= 0:
        return ""
    if assignment.pk not in max_scores:
        max_scores[assignment.pk] = _assignment_max_score(assignment)
    maximum = max_scores[assignment.pk]
    if maximum:
        return f"{submission.project_score} / {maximum}"
    return f"{submission.project_score} pts"


def repo_unavailable(submission, enrichment: ProjectRepoEnrichment | None) -> bool:
    """Whether a row's repository is gone, as ``repo_gone`` decides in SQL.

    The availability checker's verdict (``repo_status``) wins; before its
    first verdict the enrichment's ``is_unavailable`` flag decides.
    """

    status = getattr(submission, "repo_status", RepoStatus.UNKNOWN)
    if status in UNAVAILABLE_REPO_STATUSES:
        return True
    if status == RepoStatus.AVAILABLE:
        return False
    return bool(enrichment is not None and enrichment.is_unavailable)


def decorate_gallery_rows(
    submissions, family=None, cohort=None, project=None, *, prefetch_max_scores: bool = True
):
    slugs: dict[str, ProjectRepoEnrichment | None] = {}
    # One shared read for every row's score label, not one per assignment:
    # a page of mixed assignments used to make a sequential shared read each.
    # Unscored selections (nothing completed or nothing scored yet) skip the
    # read entirely, as the per-assignment lookup they replace did.
    wants_labels = any(
        submission.project_score > 0
        and (project if project is not None else submission.project).results_final
        for submission in submissions
    )
    # The site gallery primes this value in the selection's explicit batch
    # (``_prefetch_gallery_selection``); an assignment's own list and the
    # family page's gallery band keep the manifest default.
    max_scores: dict[int, int | None] = (
        dict(assignment_max_scores(prefetch=prefetch_max_scores)) if wants_labels else {}
    )
    for submission in submissions:
        submission.cohort = cohort or submission.project.course
        submission.family = family or submission.cohort.course
        submission.assignment = project or submission.project
        submission.score_label = _score_label(submission, max_scores)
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
        # A folder inside a bigger repository (``/tree/<ref>/<path>``) is the
        # project: its enrichment is keyed by ``owner/name/<path>``, never by
        # the repository around it (often the learner's course notes).
        location = github_location(submission.github_link)
        submission.project_location = location
        submission.project_key = location.project_key if location else ""
        if slug:
            slugs.setdefault(slug, None)
        if submission.project_key:
            slugs.setdefault(submission.project_key, None)
    # One read for every card's enrichment, facet chips and live-demo link,
    # whatever the page holds: the card facets come in on a LEFT JOIN, one
    # result row per (enrichment, facet), so the page stays at two statements
    # with its rows (intake d981bebb).
    facet_rows: dict[int, list[tuple[str, str]]] = {}
    if slugs:
        for found_enrichment in (
            ProjectRepoEnrichment.objects.filter(repo_lower__in=slugs)
            .annotate(
                card_facet=FilteredRelation(
                    "facet_rows", condition=Q(facet_rows__key__in=CARD_FACET_KEYS)
                )
            )
            .annotate(card_key=F("card_facet__key"), card_value=F("card_facet__value"))
            .order_by("pk", "card_facet__id")
        ):
            known = slugs.get(found_enrichment.repo_lower)
            if known is None:
                known = slugs[found_enrichment.repo_lower] = found_enrichment
            rows = facet_rows.setdefault(known.pk, [])
            if found_enrichment.card_key is not None:
                rows.append((found_enrichment.card_key, found_enrichment.card_value))
    for submission in submissions:
        repo_enrichment = slugs.get(submission.repo_slug)
        location = submission.project_location
        in_folder = location is not None and bool(location.path)
        # The repository row describes a whole-repository submission only.
        enrichment = slugs.get(submission.project_key) if in_folder else repo_enrichment
        submission.repo_enrichment = enrichment
        rows = facet_rows.get(enrichment.pk, []) if enrichment is not None else []
        chip_items = project_gallery_facets.card_chip_items(rows)
        submission.facet_chip_items = chip_items
        submission.facet_chips = [label for _key, _value, label in chip_items]
        # Availability is per repository (owner/name), whatever folder was submitted.
        submission.repo_unavailable = repo_unavailable(submission, repo_enrichment)
        if submission.repo_unavailable:
            # Deleted, private or otherwise gone: no link to a GitHub 404.
            submission.repository_url = ""
        elif repo_enrichment is not None and repo_enrichment.effective_url:
            # The repository was renamed after submission; link its current
            # location -- preserving any submitted branch or folder inside it --
            # while the card keeps the slug the cohort knows.
            if location is None:
                submission.repository_url = repo_enrichment.effective_url
            elif _github_repo_slug(repo_enrichment.effective_url) != location.repo_key:
                submission.repository_url = folder_url(location, repo_enrichment.effective_url)
            elif not location.ref and not location.path:
                submission.repository_url = repo_enrichment.effective_url


def _one_query_value(request, name: str) -> str:
    values = request.GET.getlist(name)
    if len(values) > 1:
        raise Http404
    return values[0] if values else ""


def gallery_path(
    family: Course | None = None, cohort: Cohort | None = None, project: Project | None = None
) -> str:
    """The gallery URL for a scope: ``/courses/projects``, filtered by query.

    There is one project gallery on the site (owner, 2026-12-09: no separate
    per-course links or views); a course, cohort or project is a plain GET
    filter on it (``/courses/projects?course=de-zoomcamp&cohort=2026``).
    """

    query: dict[str, str] = {}
    if cohort is not None:
        query = {"course": cohort.course.slug, "cohort": cohort.identifier}
        if project is not None:
            query["project"] = project.slug
    elif family is not None:
        query = {"course": family.slug}
    return _with_query(reverse("all_projects"), query)


def _with_query(path: str, query: dict[str, str]) -> str:
    return f"{path}?{urlencode(query)}" if query else path


def _forwarded_query(request, **fixed: str) -> dict[str, str]:
    """The gallery query an old URL carries over: the filters (old key names
    renamed), ``sort`` and ``page``, in the gallery's own order; ``fixed``
    values win. Unknown keys are dropped; a duplicated key is a 404."""

    found: dict[str, str] = {}
    for old, new in LEGACY_FILTER_KEYS.items():
        if value := _one_query_value(request, old):
            found[new] = value
    for key in (*GALLERY_FILTER_KEYS, "page"):
        if value := _one_query_value(request, key):
            found[key] = value
    found.update(fixed)
    return {key: found[key] for key in (*GALLERY_FILTER_KEYS, "page") if key in found}


def _check_scope_query(request) -> None:
    """Validate the ``?course=`` filter of the gallery.

    A course that does not exist or is hidden is a 404 rather than a guess.
    A cohort is never refused here: with no course it names nothing and is
    ignored, and an unknown one of a known course is dropped silently by the
    filter bar instead of failing validation (owner, 2026-12-11).
    """

    supplied_course = _one_query_value(request, "course")
    # A duplicated key is still malformed, even for a cohort.
    _one_query_value(request, "cohort")
    if supplied_course and _course_index(supplied_course) is None:
        raise Http404


class _CourseIndex:
    """Everything a picked course's gallery selections need, without its rows' columns.

    ``rows`` are ``(pk, cohort, project, passed, repo_gone, submitted_us,
    votes, score, project_key)`` in the gallery's default order; ``choices``
    are the course's ``_choice_rows``; ``facets`` the scope's facet rows by
    project key.  About 40 bytes a row pickled.
    """

    __slots__ = ("choices", "cohorts", "facets", "family", "rows")

    def __init__(self, family, cohorts, rows, choices, facets) -> None:
        self.family = family
        self.cohorts = cohorts
        self.rows = rows
        self.choices = choices
        self.facets = facets

    def __getstate__(self):
        return (self.family, self.cohorts, self.rows, self.choices, self.facets)

    def __setstate__(self, state) -> None:
        self.family, self.cohorts, self.rows, self.choices, self.facets = state


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)


def _course_rows_index(course_slug: str, memo: dict | None = None) -> _CourseIndex | None:
    """The picked course's full gallery index, shared for an hour (``None``: no such course).

    About 0.8 MB pickled for the largest course, so a page never reads it
    directly: ``_course_index`` (a few KB) answers the scope and the selects,
    and ``_index_selection`` reads this one only to build a selection nobody
    read in the last hour.  ``memo`` keeps one request from building it twice
    when the shared cache is off.

    One build (four statements) serves every cohort, project, sort, facet and
    page of the course: the misses of a crawler's walk used to build a
    selection's facets, scope, ordered pk list and facet options each, about
    ten statements a page, because every value was keyed by the selection and
    lived one minute (intake d981bebb).  A page now reads its own 25 rows and
    their enrichment.
    """

    def build() -> _CourseIndex | None:
        family = Course.objects.filter(slug=course_slug, visible=True).first()
        if family is None:
            return None
        cohorts = frozenset(
            Cohort.objects.filter(course=family, visible=True).values_list("identifier", flat=True)
        )
        submissions = site_project_submissions().filter(project__course__course__slug=course_slug)
        rows = []
        choices: dict[tuple[str, str], dict] = {}
        for (
            pk,
            cohort_identifier,
            project_slug,
            project_title,
            passed,
            repo_gone,
            submitted_at,
            votes,
            score,
            link,
        ) in submissions.order_by(*submissions.query.order_by, "pk").values_list(
            "pk",
            "project__course__identifier",
            "project__slug",
            "project__title",
            "passed",
            "repo_gone",
            "submitted_at",
            "vote_count",
            "display_score",
            "github_link",
        ):
            # Interned: pickle writes a repeated string once, then references it.
            cohort_identifier, project_slug = intern(cohort_identifier), intern(project_slug)
            rows.append(
                (
                    pk,
                    cohort_identifier,
                    project_slug,
                    passed,
                    bool(repo_gone),
                    (submitted_at - _EPOCH) // _MICROSECOND,
                    votes,
                    score,
                    project_key(link) or "",
                )
            )
            choices.setdefault(
                (cohort_identifier, project_slug),
                {
                    "project__course__course__slug": family.slug,
                    "project__course__course__title": family.title,
                    "project__course__identifier": cohort_identifier,
                    "project__slug": project_slug,
                    "project__title": project_title,
                },
            )
        facets = project_gallery_facets.scope_facet_rows(
            {row[8] for row in rows if row[8]}, scope_for_family(course_slug)
        )
        return _CourseIndex(family, cohorts, tuple(rows), list(choices.values()), facets)

    if memo is not None and course_slug in memo:
        return memo[course_slug]  # type: ignore[no-any-return]
    index = shared_public_value(
        "project-gallery-course-index",
        build,
        parts=(course_slug,),
        ttl=GALLERY_INDEX_TTL_SECONDS,
        prefetch=False,
        own_generation=_COURSE_ROWS_GENERATION,
    )
    if memo is not None:
        memo[course_slug] = index
    return index


class _CourseMeta:
    """What every page of a picked course reads: its family, cohorts and select choices."""

    __slots__ = ("choices", "cohorts", "family")

    def __init__(self, family, cohorts, choices) -> None:
        self.family = family
        self.cohorts = cohorts
        self.choices = choices

    def __getstate__(self):
        return (self.family, self.cohorts, self.choices)

    def __setstate__(self, state) -> None:
        self.family, self.cohorts, self.choices = state


def _course_index(course_slug: str, memo: dict | None = None) -> _CourseMeta | None:
    """The picked course's scope and select choices, shared for an hour (``None``: none)."""

    def build() -> _CourseMeta | None:
        index = _course_rows_index(course_slug, memo)
        return None if index is None else _CourseMeta(index.family, index.cohorts, index.choices)

    return shared_public_value(
        "project-gallery-course-meta",
        build,
        parts=(course_slug,),
        ttl=GALLERY_INDEX_TTL_SECONDS,
        prefetch=False,
        own_generation=_COURSE_ROWS_GENERATION,
    )


def _index_selection(
    course_slug: str, filters, facets: dict[str, str], scope: str, memo: dict | None = None
):
    """``(ordered pks, facet options)`` of a valid selection, shared for an hour.

    The selection's result is a few KB, so every page of a walk reads that
    instead of unpickling the course's 0.8 MB index and filtering its rows
    again (about 190 ms of a page, intake d981bebb).
    """

    def build():
        index = _course_rows_index(course_slug, memo)
        assert index is not None  # The caller already resolved the course.
        return _select_from_index(index, filters, facets, scope)

    return shared_public_value(
        "project-gallery-selection",
        build,
        parts=(course_slug, _gallery_selectors(filters), tuple(sorted(facets.items()))),
        ttl=GALLERY_INDEX_TTL_SECONDS,
        prefetch=False,
        own_generation=_COURSE_ROWS_GENERATION,
    )


def _select_from_index(index: _CourseIndex, filters, facets: dict[str, str], scope: str):
    """``(ordered pks, facet options)`` of a valid selection, from the course index.

    The same rows, order and options ``_apply_filters``/``_facet_filters``
    compute in SQL: a picked cohort lists passed and not-passed rows, a wider
    selection passed rows only; ``repos=available`` drops gone repositories;
    the facet options count the selection's projects before the facets narrow it.
    """

    values = filters.cleaned_data
    cohort, project = values["cohort"], values["project"]
    available_only = values.get("repos") == "available"
    selected = [
        row
        for row in index.rows
        if (row[3] or cohort)
        and (not cohort or row[1] == cohort)
        and (not project or row[2] == project)
        and not (available_only and row[4])
    ]
    keys = {row[8] for row in selected if row[8]}
    options = project_gallery_facets.facet_filters_from_rows(
        [facet for key in keys for facet in index.facets.get(key, ())], len(keys), scope
    )
    if facets:
        matching = project_gallery_facets.keys_matching_rows(facets, index.facets)
        selected = [row for row in selected if row[8] in matching]
    shown = [
        {
            "param": item.param,
            "label": item.label,
            "choices": item.choices,
            "selected": facets.get(item.param, ""),
        }
        for item in options
    ]
    return [row[0] for row in selected], shown


def _site_choice_rows(eligible_submissions) -> list[dict]:
    """The site's passed (course, cohort, project) facets: the Course select's options."""

    return list(
        shared_public_value(
            "project-gallery-facets",
            lambda: _choice_rows(eligible_submissions),
            parts=("site", ""),
            ttl=GALLERY_INDEX_TTL_SECONDS,
        )
    )


@require_http_methods(["GET", "HEAD"])
def site_project_gallery_view(request) -> HttpResponse:
    """``/courses/projects``: every learner project, filtered by query.

    An old filter spelling (``?year=``, ``?assignment=``) 301s once to the
    current one (``?cohort=``, ``?project=``).
    """

    if any(key in request.GET for key in LEGACY_FILTER_KEYS):
        return HttpResponsePermanentRedirect(
            _with_query(reverse("all_projects"), _forwarded_query(request))
        )
    _check_scope_query(request)
    return _shared_cache_policy(request, _render_gallery(request))


@require_http_methods(["GET", "HEAD"])
def family_projects_redirect(request, course_slug: str) -> HttpResponse:
    """``/courses/<course>/projects``: a 301 to ``/courses/projects?course=<course>``.

    The query (filters, ``sort``, ``page``) is kept. The same path once named
    one cohort by its edition slug (``/courses/de-zoomcamp-2024/projects``);
    that 301s to the gallery filtered to the cohort. Family and cohort slugs
    never coincide.
    """

    family = Course.objects.filter(slug=course_slug, visible=True).first()
    if family is not None:
        fixed = {"course": family.slug}
    else:
        cohort = get_object_or_404(Cohort, slug=course_slug, visible=True, course__visible=True)
        fixed = {"course": cohort.course.slug, "cohort": cohort.identifier}
    query = _forwarded_query(request, **fixed)
    if family is not None and query.get("cohort"):
        if not Cohort.objects.filter(
            course=family, identifier=query["cohort"], visible=True
        ).exists():
            raise Http404
    return HttpResponsePermanentRedirect(_with_query(reverse("all_projects"), query))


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
    if cohort is not None:
        request._resolved_cohort = cohort  # type: ignore[attr-defined]
    # A nearest-page variant is never stored (``_shared_cache_policy``).
    return _shared_cache_policy(request, _render_gallery(request, family, cohort, project))


def _render_gallery(
    request,
    family: Course | None = None,
    cohort: Cohort | None = None,
    project: Project | None = None,
):
    """Render a gallery scope through the one filterable gallery template.

    The scope is the path: the site gallery, or one project's submission
    list; ``?course=``/``?cohort=``/``?project=``/``?sort=`` narrow the
    gallery in place (``_check_scope_query`` has already validated them).
    """

    all_public_submissions = site_project_submissions()
    eligible_submissions = all_public_submissions.filter(passed=True)
    # The course whose cohorts and assignments the selects offer: the page's
    # own, or the one picked on the site page (an unknown or hidden course
    # already 404s; an unknown cohort is dropped silently by the filter bar).
    selected_course = family.slug if family is not None else _one_query_value(request, "course")

    if project is None and family is None and selected_course:
        # The picked course's index and meta in one round trip instead of one
        # ``GET`` each; the selection, keys and page prefetch later, once the
        # filters and facets are known (``_prefetch_gallery_selection``).
        try:
            prefetch_shared_public_many(
                [
                    (
                        "project-gallery-course-index",
                        (selected_course,),
                        "",
                        _gallery_selectors,
                        None,
                        _COURSE_ROWS_GENERATION,
                    ),
                    (
                        "project-gallery-course-meta",
                        (selected_course,),
                        "",
                        _gallery_selectors,
                        None,
                        _COURSE_ROWS_GENERATION,
                    ),
                ]
            )
        except Exception:  # A cache outage must never fail the gallery.
            pass

    # The facets are the same for every viewer: shared across workers and
    # viewers (signed-in requests bypass the anonymous page cache).  The site
    # gallery lists passed work only, so its course list comes from passed
    # rows. A picked course offers every cohort and assignment it has public
    # submissions for (its index), never another course's failed-only facets.
    index_memo: dict = {}
    index = (
        _course_index(selected_course, index_memo) if family is None and selected_course else None
    )
    if family is None:
        facet_rows = _site_choice_rows(eligible_submissions)
        if index is not None:
            facet_rows = [*facet_rows, *index.choices]
        elif selected_course:
            facet_rows = [
                *facet_rows,
                *_choice_rows(
                    all_public_submissions.filter(project__course__course__slug=selected_course)
                ),
            ]
    else:
        facet_rows = list(
            shared_public_value(
                "project-gallery-facets",
                lambda: _choice_rows(
                    all_public_submissions.filter(project__course__course__slug=selected_course)
                ),
                parts=("course", selected_course or ""),
                ttl=GALLERY_INDEX_TTL_SECONDS,
            )
        )
    picked_family = index.family if index is not None else None
    filters, courses = _gallery_filters(
        request,
        facet_rows,
        family,
        cohort,
        project,
        picked_family=picked_family,
        picked_cohorts=index.cohorts if index is not None else (),
    )
    _keep_unbounded_filters_private(request, filters)
    cohort_picked = bool(filters.is_valid() and filters.cleaned_data.get("cohort"))

    context = {}
    if project:
        viewer_state = project_viewer_state(project, cohort, request.user)
        public_row_tuples = None
        if not request.user.is_authenticated:
            # An anonymous reader has no votes, reviews or own submission, so
            # the ordered submission value tuples are public: one worker builds
            # them without ORM hydration, kept until a vote, submission or
            # review of this project (intake 8885c3d4), and only the requested
            # page's 25 rows are wrapped and decorated.  The page joins the
            # anonymous page cache on the same version.  A signed-in reader
            # keeps fresh rows, so a vote they just cast shows in its count at
            # once.
            public_row_tuples, dependency = _shared_project_row_tuples(project)
            setattr(request, PAGE_DEPENDENCIES_ATTR, dependency)
            if project.state != ProjectState.COMPLETED.value:
                setattr(request, PAGE_TTL_CAP_ATTR, PROJECT_LIST_ROWS_TTL_SECONDS)
        submissions_page = project_submissions_page(
            request, project, viewer_state, public_row_tuples=public_row_tuples
        )
        requested_pages = request.GET.getlist("page")
        if requested_pages and requested_pages != [str(submissions_page.number)]:
            # A malformed, duplicated or out-of-range page renders the nearest
            # real page; that variant must never become a shared cache entry.
            request.private_response_required = True
        context.update(projects_list_context(cohort, project, submissions_page, viewer_state))
    else:
        # One picked cohort lists its passed and not-passed rows, with their
        # status. Wider discovery is passed-only.
        scoped = all_public_submissions if cohort_picked else eligible_submissions
        facet_scope = scope_for_family(selected_course) if selected_course else ""
        facets = _facet_selection(request, facet_scope)
        if project is None and filters.is_valid():
            # One round trip for this selection's unprefetchable values instead
            # of one ``GET`` each: the ordered selection (or primary keys) and
            # the page below vary by the query string, so they stay off the
            # page's prefetch manifest (``prefetch=False``) and were read one
            # by one on every miss -- about half the gallery miss's Redis
            # round trips on 12 Dec 2026.
            _prefetch_gallery_selection(
                selected_course=selected_course,
                index_present=index is not None,
                family=family,
                cohort=cohort,
                filters=filters,
                facets=facets,
                facet_scope=facet_scope,
                raw_page=request.GET.get("page"),
            )
        indexed_pks = None
        if index is not None and filters.is_valid():
            indexed_pks, context["gallery_facet_filters"] = _index_selection(
                selected_course, filters, facets, facet_scope, index_memo
            )
        else:
            context["gallery_facet_filters"] = _facet_filters(
                scoped, filters, facet_scope, facets, family=family
            )
        context["gallery_facets"] = facets
        submissions_page = _shared_gallery_page(
            request,
            scoped,
            filters,
            request.GET.get("page"),
            family=family,
            cohort=cohort,
            facets=facets,
            pks=indexed_pks,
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

    if project is not None:
        # Only the requested page's rows (25), never the whole assignment; the
        # non-assignment page's rows arrive decorated from the shared cache.
        decorate_gallery_rows(submissions_page.object_list, family, cohort, project)
    picked_values = filters.cleaned_data if filters.is_valid() else {}
    scope_path = reverse("all_projects")
    # A page link carries what the reader picked on this page.
    base_query: dict[str, str] = {}
    active_facets_map = context.get("gallery_facets", {})
    if filters.is_valid() and project is None:
        picked = set(GALLERY_FILTER_KEYS)
        base_query = {
            key: value for key, value in filters.cleaned_data.items() if key in picked and value
        }
    full_query = {**base_query, **active_facets_map}
    query = urlencode(full_query) if project is None else ""

    # Active facet filter chips for the filter bar (each dismissible in one click).
    active_facet_chips: list[dict[str, str]] = []
    if project is None:
        for param, value in active_facets_map.items():
            without = {**base_query, **{k: v for k, v in active_facets_map.items() if k != param}}
            active_facet_chips.append(
                {
                    "param": param,
                    "value": value,
                    "label": project_gallery_facets.active_filter_label(param, value),
                    "remove_url": _with_query(scope_path, without),
                }
            )

    # Clickable facet pills on each row: toggle the facet while preserving active
    # filters; course-specific facets also scope to the row's course when none is picked.
    # The link depends only on the chip and the row's course, not the row
    # itself, so identical chips share one built link per request instead of
    # re-encoding the same query once per row carrying it.
    link_cache: dict[tuple, dict[str, object]] = {}
    for row in submissions_page.object_list:
        links: list[dict[str, object]] = []
        row_family = getattr(row, "family", None)
        row_family_slug = row_family.slug if row_family is not None else ""
        row_scope = scope_for_family(row_family_slug) if row_family_slug else ""
        for key, value, label in getattr(row, "facet_chip_items", ()):
            is_universal = project_gallery_facets.valid_value(key, value, "")
            effective_course = base_query.get("course") or (
                row_family_slug if not is_universal else ""
            )
            effective_scope = scope_for_family(effective_course) if effective_course else ""
            cache_key = (key, value, effective_course, row_scope, active_facets_map.get(key))
            cached = link_cache.get(cache_key)
            if cached is None:
                if not project_gallery_facets.valid_value(key, value, effective_scope):
                    cached = {"label": label, "url": "", "active": False}
                else:
                    is_active = active_facets_map.get(key) == value
                    next_query = {**full_query}
                    if effective_course and "course" not in next_query:
                        next_query["course"] = effective_course
                    if is_active:
                        next_query.pop(key, None)
                    else:
                        next_query[key] = value
                    # Keep course-specific facets only if they stay valid for the target scope.
                    cleaned_query = {
                        k: v
                        for k, v in next_query.items()
                        if k in GALLERY_FILTER_KEYS
                        or project_gallery_facets.valid_value(k, v, effective_scope or row_scope)
                    }
                    cached = {
                        "label": label,
                        "url": _with_query(scope_path, cleaned_query),
                        "active": is_active,
                    }
                link_cache[cache_key] = cached
            links.append(cached)
        row.facet_links = links

    context.update(
        {
            "course_family": family,
            "course": cohort,
            "project": project,
            "gallery_filters": filters,
            "gallery_active_facets": active_facet_chips,
            "gallery_total": submissions_page.paginator.count,
            "gallery_course_count": len(courses),
            "gallery_has_filters": bool(family or project or query or filters.errors),
            "gallery_hide_unavailable": picked_values.get("repos") == "available",
            # Keep the gallery table columns consistent regardless of active
            # filters; only an assignment's own submission list drops them.
            "gallery_show_course": project is None,
            "gallery_show_cohort": project is None,
            "gallery_show_course_count": not (family or picked_values.get("course")),
            "gallery_empty_is_filtered": bool(
                filters.errors
                or set(GALLERY_FILTER_KEYS).intersection(request.GET)
                or active_facets_map
            ),
            "gallery_url": optional_all_projects_url() or request.path,
            # Filters are GET parameters on the one gallery path; the form
            # never navigates anywhere else.
            "gallery_scope_url": scope_path,
            # A filtered variant is noindex and canonical to the unfiltered page.
            "gallery_is_indexable": project is None and not request.GET,
            "pagination_querystring": f"&{query}" if query else "",
            "is_project_gallery": project is not None,
        }
    )
    if project is None:
        context["canonical_url"] = f"https://datatalks.club{scope_path}"
        context["breadcrumb_json_ld"] = _breadcrumb_json_ld(None, None, scope_path)
    return render(request, "projects/site_gallery.html", context)


#: How long an assignment's anonymous rows (and its stored list pages) are kept
#: without a write; a completed project's rows only change with a vote.
PROJECT_LIST_ROWS_TTL_SECONDS = 3600
COMPLETED_PROJECT_LIST_ROWS_TTL_SECONDS = 24 * 3600


def _shared_project_row_tuples(project) -> tuple[list[tuple], dict]:
    """An assignment's ordered public submission tuples and their page dependency.

    Shared across viewers and workers per project version
    (``courses.versioned_cache``): a vote, submission, review or project write
    replaces it, so a stored anonymous page shows it on its next request.
    """

    ttl = (
        COMPLETED_PROJECT_LIST_ROWS_TTL_SECONDS
        if project.state == ProjectState.COMPLETED.value
        else PROJECT_LIST_ROWS_TTL_SECONDS
    )
    rows, dependency = PROJECT_LIST_ROWS_CACHE.get_or_compute_for(
        project.pk,
        (project.pk, project.state, "tuples"),
        lambda: project_submission_row_tuples(project),
        ttl_seconds=ttl,
    )
    return list(rows), dependency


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


def _prefetch_gallery_selection(
    *,
    selected_course: str,
    index_present: bool,
    family,
    cohort,
    filters,
    facets: dict[str, str],
    facet_scope: str,
    raw_page,
) -> None:
    """Fetch this selection's shared values in one round trip (no-op on failure).

    Every spec mirrors a ``shared_public_value(..., prefetch=False)`` read the
    render below makes (``_course_index``, ``_index_selection``,
    ``_facet_filters``, ``assignment_max_scores``, ``_ordered_gallery_pks``,
    ``_shared_gallery_page``): same names, parts and generations, with a
    same-file builder so the scope digest matches.  A key the render never
    reads costs only its absence from one ``get_many``.
    """

    selectors = _gallery_selectors(filters)
    sorted_facets = tuple(sorted(facets.items()))
    family_part = family.pk if family is not None else ""
    cohort_part = cohort.pk if cohort is not None else ""
    page_part = "" if raw_page is None else str(raw_page)
    specs: list[tuple] = []
    # The course index and meta prefetched earlier, beside their reads.
    if index_present and selected_course:
        specs.append(
            (
                "project-gallery-selection",
                (selected_course, selectors, sorted_facets),
                "",
                _gallery_selectors,
                None,
                _COURSE_ROWS_GENERATION,
            )
        )
    else:
        specs.append(
            (
                "project-gallery-pks",
                (family_part, cohort_part, selectors, sorted_facets),
                "",
                _gallery_selectors,
                None,
                None,
            )
        )
        # The facet options vary by the query too, so they ride the same
        # batch instead of joining (and churning) the path's manifest.
        specs.append(
            (
                "project-gallery-facet-options",
                (family_part, facet_scope, selectors),
                "",
                _gallery_selectors,
                None,
                None,
            )
        )
    # The score labels read one small map, not one value per assignment.
    specs.append(
        (
            "project-max-scores",
            (),
            "",
            _gallery_selectors,
            None,
            _COURSE_ROWS_GENERATION,
        )
    )
    specs.append(
        (
            "project-gallery-page",
            (family_part, cohort_part, selectors, sorted_facets, page_part),
            "",
            _gallery_selectors,
            None,
            None,
        )
    )
    try:
        prefetch_shared_public_many(specs)
    except Exception:  # A cache outage must never fail the gallery.
        pass


def _ordered_gallery_pks(
    submissions, filters, *, family, cohort, selectors, facets: dict[str, str] | None = None
) -> list[int]:
    """Every gallery row's primary key in display order, shared for a minute per filter set.

    Sorting the whole gallery (about 5,400 passed rows site-wide, each with a
    correlated ``repo_gone`` check) and counting it used to run on every page
    of a walk through ``?page=N``; the ordered list is about 30 KB, so one
    build serves every page of the same selection, and the count is its length.
    Read on its own (``prefetch=False``): one path carries many filter sets.
    """

    facets = facets or {}

    def build() -> list[int]:
        ordered = _apply_filters(submissions, filters)
        if not facets:
            return list(ordered.values_list("pk", flat=True))
        # Facets belong to the project key (a folder's own key, never the
        # repository around it), which is computed from the submitted link.
        keys = project_gallery_facets.matching_project_keys(facets)
        return [
            pk for pk, link in ordered.values_list("pk", "github_link") if project_key(link) in keys
        ]

    return shared_public_value(
        "project-gallery-pks",
        build,
        parts=(
            family.pk if family is not None else "",
            cohort.pk if cohort is not None else "",
            selectors,
            tuple(sorted(facets.items())),
        ),
        ttl=GALLERY_PKS_TTL_SECONDS,
        prefetch=False,
    )


#: Submission columns a gallery card never reads: wide text, the learner's
#: own scoring inputs and per-score breakdowns.  Loading them widens every
#: page build's row query, the stored page pickle and every signed-in
#: unpickle of it.  The cards read the link, the outcome, the repository
#: state and the related course, cohort, family and enrollment rows.
_GALLERY_ROW_DEFERRED = (
    "description",
    "faq_contribution",
    "faq_contribution_url",
    "problems_comments",
    "learning_in_public_links",
    "time_spent",
    "commit_id",
    "invalid_repository_flagged",
    "peer_review_score",
    "peer_review_learning_in_public_score",
    "project_faq_score",
    "project_learning_in_public_score",
    "total_score",
    "reviewed_enough_peers",
    "repo_status_checked_at",
    "repo_status_failed_at",
    "submitted_at",
)


def _hydrate_gallery_page(page_ids: list[int]) -> dict[int, ProjectSubmission]:
    """The page's rows by primary key, without the base query's annotations.

    The cards render the link, the outcome and the related rows -- never the
    vote, review or display-score annotations the ordered keys sort by (those
    stay on the base queryset that builds the keys).  Skipping them keeps the
    correlated subqueries and the repository-state expression out of this
    query's plan and its result.
    """

    return (
        ProjectSubmission.objects.filter(pk__in=page_ids)
        .select_related(
            "project",
            "project__course",
            "project__course__course",
            "enrollment",
            "enrollment__student",
            "enrollment__student__learner_profile",
        )
        .defer(*_GALLERY_ROW_DEFERRED)
        .in_bulk()
    )


def _shared_gallery_page(
    request,
    submissions,
    filters,
    raw_page,
    *,
    family,
    cohort,
    facets: dict[str, str] | None = None,
    pks: list[int] | None = None,
) -> Page:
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
        ordered = (
            pks
            if pks is not None
            else _ordered_gallery_pks(
                submissions,
                filters,
                family=family,
                cohort=cohort,
                selectors=selectors,
                facets=facets,
            )
        )
        page = Paginator(ordered, SITE_PROJECT_SUBMISSIONS_PAGE_SIZE).get_page(raw_page)
        page_ids = list(page.object_list)
        found = _hydrate_gallery_page(page_ids) if page_ids else {}
        rows = [found[pk] for pk in page_ids if pk in found]
        # The selection's explicit batch primed the score map above.
        decorate_gallery_rows(rows, family, cohort, prefetch_max_scores=False)
        return page.number, len(ordered), rows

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
                tuple(sorted((facets or {}).items())),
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
