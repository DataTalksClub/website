import functools
import itertools
import json
import logging
import pickle
import sys
import threading
import zlib
from array import array
from collections import OrderedDict
from collections.abc import Callable
from typing import Any, NamedTuple, cast
from urllib.parse import unquote, urlencode, urlsplit

from community_base.coursework.project_criteria import max_points
from django import forms
from django.core.paginator import Page, Paginator
from django.db.models import F, FilteredRelation, Q, QuerySet
from django.http import Http404, HttpResponse, HttpResponsePermanentRedirect
from django.shortcuts import get_object_or_404, render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_http_methods

from core import shared_public_cache, ttl_cache
from core.access_log_context import PAGE_CACHE_ENVIRON_KEY
from core.breadcrumbs import trail
from core.middleware import apply_private_no_store
from core.page_cache import (
    COURSE_CATALOGUE_FAMILY,
    COURSES_FAMILY,
    PAGE_DEPENDENCIES_ATTR,
    PAGE_TTL_CAP_ATTR,
)
from core.request_cache import current_memo
from core.request_phases import note_shared_value
from core.shared_public_cache import prefetch_shared_public_many, shared_public_value
from core.ttl_cache import SharedTTLCache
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

logger = logging.getLogger(__name__)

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
#: Shared value names the selection batch (``_prefetch_gallery_selection``) reads.
_COURSE_INDEX_NAME = "project-gallery-course-index"
_COURSE_FACETS_NAME = "project-gallery-course-facets"
_SITE_COURSES_NAME = "project-gallery-site-courses"
_SITE_FACETS_NAME = "project-gallery-facets"
_SITE_FACETS_PARTS = ("site", "")
_MAX_SCORES_NAME = "project-max-scores"
_PAGE_NAME = "project-gallery-page"
_PKS_NAME = "project-gallery-pks"
_SITE_ROWS_NAME = "project-gallery-site-rows"
_PROJECT_LIST_SCOPE_CACHE: SharedTTLCache[tuple[str, str, str], tuple[Any, Any, Any]] = (
    SharedTTLCache(
        "courses.project_list_scope",
        ttl_seconds=GALLERY_INDEX_TTL_SECONDS,
        invalidated_by_labels=frozenset({"courses.course", "courses.cohort", "courses.project"}),
    )
)
_PROJECT_LIST_FACETS_CACHE: SharedTTLCache[str, list[dict[str, str]]] = SharedTTLCache(
    "courses.project_list_facets",
    ttl_seconds=GALLERY_INDEX_TTL_SECONDS,
    invalidated_by_labels=frozenset({"courses.course", "courses.cohort", "courses.project"}),
)
_PROJECT_LIST_MAX_SCORE_CACHE: SharedTTLCache[int, int | None] = SharedTTLCache(
    "courses.project_list_max_score",
    ttl_seconds=GALLERY_INDEX_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.project",
            "courses.projectcriteriaset",
            "courses.projectcriteriaassignment",
            "courses.reviewcriteria",
        }
    ),
)
_PROJECT_LIST_SCOPE_META_MAX = 512
_PROJECT_LIST_SCOPE_META: OrderedDict[tuple[str, str, str], tuple[int, str, str]] = OrderedDict()
_PROJECT_LIST_SCOPE_META_LOCK = threading.Lock()


def _scope_meta_key(
    course_slug: str | None, cohort_identifier: str | int | None, project_slug: str | None
) -> tuple[str, str, str]:
    return (
        course_slug or "",
        "" if cohort_identifier is None else str(cohort_identifier),
        project_slug or "",
    )


def _remember_project_scope_meta(
    course_slug: str | None,
    cohort_identifier: str | int | None,
    project_slug: str | None,
    project_pk: int,
    project_state: str,
    family_slug: str,
) -> None:
    key = _scope_meta_key(course_slug, cohort_identifier, project_slug)
    value = (project_pk, project_state, family_slug)
    with _PROJECT_LIST_SCOPE_META_LOCK:
        _PROJECT_LIST_SCOPE_META[key] = value
        _PROJECT_LIST_SCOPE_META.move_to_end(key)
        while len(_PROJECT_LIST_SCOPE_META) > _PROJECT_LIST_SCOPE_META_MAX:
            _PROJECT_LIST_SCOPE_META.popitem(last=False)


def _project_scope_meta_hint(
    course_slug: str | None, cohort_identifier: str | int | None, project_slug: str | None
) -> tuple[int, str, str] | None:
    key = _scope_meta_key(course_slug, cohort_identifier, project_slug)
    with _PROJECT_LIST_SCOPE_META_LOCK:
        value = _PROJECT_LIST_SCOPE_META.get(key)
        if value is not None:
            _PROJECT_LIST_SCOPE_META.move_to_end(key)
        return value


def _prefetch_project_list(
    request,
    course_slug: str | None,
    cohort_identifier: str | int | None,
    project_slug: str | None,
) -> None:
    """Fetch an assignment list's shared values and (when hinted) row tuples in one ``get_many``."""

    memo = current_memo()
    if memo is None:
        return
    from courses.versioned_cache import _PREFETCH_VERSIONED_MEMO_KEY

    hint = _project_scope_meta_hint(course_slug, cohort_identifier, project_slug)
    facets_course = (
        course_slug
        if (cohort_identifier is not None and course_slug)
        else (hint[2] if hint is not None else "")
    )
    entries: list[tuple[SharedTTLCache[Any, Any], Any]] = [
        (_PROJECT_LIST_SCOPE_CACHE, _scope_meta_key(course_slug, cohort_identifier, project_slug)),
    ]
    if facets_course:
        entries.append((_PROJECT_LIST_FACETS_CACHE, facets_course))
    if hint is not None and hint[1] == ProjectState.COMPLETED.value:
        entries.append((_PROJECT_LIST_MAX_SCORE_CACHE, hint[0]))

    ordered_keys: list[str] = []
    seen_keys: set[str] = set()
    pairs: list[tuple[str, str]] = []
    already_held = memo.get(ttl_cache._PREFETCH_MEMO_KEY)
    held_pairs = already_held if isinstance(already_held, dict) else {}
    for cache_obj, cache_key in entries:
        gen_key = cache_obj._generation_key()
        entry_key = cache_obj._entry_key(cache_key)
        pair = (gen_key, entry_key)
        if pair in held_pairs:
            continue
        pairs.append(pair)
        for k in pair:
            if k not in seen_keys:
                seen_keys.add(k)
                ordered_keys.append(k)

    versioned_triple: tuple[str, str, str] | None = None
    if not request.user.is_authenticated and hint is not None:
        hint_pk, hint_state, _ = hint
        gen_key = PROJECT_LIST_ROWS_CACHE._generation_key()
        ver_key = PROJECT_LIST_ROWS_CACHE._version_key(hint_pk)
        entry_key = PROJECT_LIST_ROWS_CACHE._entry_key((hint_pk, hint_state, "tuples"))
        already_versioned = memo.get(_PREFETCH_VERSIONED_MEMO_KEY)
        if not (
            isinstance(already_versioned, dict)
            and (gen_key, ver_key, entry_key) in already_versioned
        ):
            versioned_triple = (gen_key, ver_key, entry_key)
            for v_key in versioned_triple:
                if v_key not in seen_keys:
                    seen_keys.add(v_key)
                    ordered_keys.append(v_key)

    if not ordered_keys:
        return
    try:
        found = SharedTTLCache._backend().get_many(ordered_keys)
    except Exception:
        return

    found_dict = found if isinstance(found, dict) else {}
    if pairs:
        held = memo.setdefault(ttl_cache._PREFETCH_MEMO_KEY, {})
        for gen_key, entry_key in pairs:
            held[(gen_key, entry_key)] = {
                name: found_dict[name] for name in (gen_key, entry_key) if name in found_dict
            }
    if versioned_triple is not None:
        held_versioned = memo.setdefault(_PREFETCH_VERSIONED_MEMO_KEY, {})
        held_versioned[versioned_triple] = {
            name: found_dict[name] for name in versioned_triple if name in found_dict
        }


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
    course_pairs=(),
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
    ``course_pairs`` are more ``(slug, title)`` Course options: the site's
    courses beside a picked course's own rows.
    """

    courses = {
        (row["project__course__course__slug"], row["project__course__course__title"])
        for row in rows
    }
    courses.update(course_pairs)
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
    request,
    rows,
    family=None,
    cohort=None,
    project=None,
    picked_family=None,
    picked_cohorts=(),
    course_pairs=(),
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
        course_pairs=course_pairs,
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
            course_pairs=course_pairs,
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

    projects = list(
        Project.objects.select_related("criteria_set", "course").only(
            "id",
            "course_id",
            "evaluation_criteria",
            "criteria_set_id",
            "criteria_set__criteria",
            "course__id",
            "course__curriculum_format",
        )
    )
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

    if not prefetch:
        # Built, not re-read, when the batch missed it (``_GalleryBatch``).
        return _batched_value(
            _MAX_SCORES_NAME,
            _build_assignment_max_scores,
            own_generation=_COURSE_ROWS_GENERATION,
        )
    return shared_public_value(
        _MAX_SCORES_NAME,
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
    submissions,
    family=None,
    cohort=None,
    project=None,
    *,
    prefetch_max_scores: bool = True,
    max_scores: dict[int, int | None] | None = None,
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
    # (``_prefetch_gallery_selection``); an assignment's own list passes its
    # project-scoped score when already prefetched; the family page keeps the
    # manifest default.
    if max_scores is None:
        resolved_max_scores: dict[int, int | None] = (
            dict(assignment_max_scores(prefetch=prefetch_max_scores)) if wants_labels else {}
        )
    else:
        resolved_max_scores = max_scores
    for submission in submissions:
        submission.cohort = cohort or submission.project.course
        submission.family = family or submission.cohort.course
        submission.assignment = project or submission.project
        submission.score_label = _score_label(submission, resolved_max_scores)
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
            .only(
                "id",
                "repo",
                "repo_lower",
                "effective_url",
                "is_unavailable",
                "is_coursework",
                "title",
                "card_summary",
                "confidence",
                "source",
                "topics",
            )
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
    if supplied_course:
        index = _course_index(supplied_course)
        if index is None:
            raise Http404
        request._gallery_course_index = (supplied_course, index)  # type: ignore[attr-defined]


def _pack(columns: tuple) -> bytes:
    """``columns`` pickled and compressed: one opaque blob in the shared value."""

    return zlib.compress(pickle.dumps(columns, pickle.HIGHEST_PROTOCOL), 6)


def _unpack(blob: bytes) -> tuple:
    return cast(tuple, pickle.loads(zlib.decompress(blob)))


def _pack_keys(values: list[int]) -> bytes:
    """An ordered primary-key list as compressed byte planes of its deltas.

    A gallery order clusters keys (one cohort's rows were submitted
    together), so consecutive deltas are small: split into byte planes (every
    low byte, then every high byte) they compress to about 60% of the plain
    compressed array (site rows on the prod copy, 13 Dec 2026: 9.6 KB ->
    5.7 KB), and decode as fast (C-level slicing and ``accumulate``).
    """

    if not values:
        return b""
    deltas = [values[0], *(values[i] - values[i - 1] for i in range(1, len(values)))]
    bound = max(max(deltas), -min(deltas))
    typecode = next(code for code in ("h", "i", "q") if bound < 1 << (8 * array(code).itemsize - 1))
    packed = array(typecode, deltas)
    if sys.byteorder != "little":
        packed.byteswap()
    raw = packed.tobytes()
    size = packed.itemsize
    return typecode.encode() + zlib.compress(b"".join(raw[i::size] for i in range(size)), 6)


def _unpack_keys(blob: bytes) -> list[int]:
    if not blob:
        return []
    typecode = chr(blob[0])
    size = array(typecode).itemsize
    planes = zlib.decompress(blob[1:])
    count = len(planes) // size
    raw = bytearray(len(planes))
    for i in range(size):
        raw[i::size] = planes[i * count : (i + 1) * count]
    deltas = array(typecode)
    deltas.frombytes(bytes(raw))
    if sys.byteorder != "little":
        deltas.byteswap()
    return list(itertools.accumulate(deltas))


def _int_array(values: list[int]) -> array:
    """The narrowest unsigned array that holds ``values`` (primary keys, codes)."""

    largest = max(values, default=0)
    for typecode in ("B", "H", "I"):
        if largest < 1 << (8 * array(typecode).itemsize):
            return array(typecode, values)
    return array("Q", values)


class _CourseName(NamedTuple):
    """A picked course as its select option reads it."""

    slug: str
    title: str


class _CourseIndex:
    """Everything a picked course's unfaceted gallery selections need, packed (intake f1569b00).

    ``family``, ``cohorts`` (its visible cohort identifiers) and ``choices``
    (the course's ``_choice_rows``) answer the scope check and the selects.
    The rows -- every public submission in the gallery's default order -- are
    columns in one compressed blob: primary keys, cohort and assignment codes
    and a passed / repository-gone flag byte.  The rows used to be ``(pk,
    cohort, project, passed, repo_gone, project_key)`` tuples beside a
    project-key to facet rows map: 0.36-0.44 MB that every selection nobody
    had read that hour unpickled (``spc_bytes`` 366-439 KB, 12 Dec 2026).
    Packed it is about 7 KB for the largest course and decodes in well under
    a millisecond, so every selection is cut from it per request and no
    per-selection value is stored at all.  The facet postings, which only a
    faceted selection reads, are a value of their own (``_CourseFacets``).
    """

    __slots__ = ("_table", "choices", "cohorts", "family", "packed")

    def __init__(self, family, cohorts, choices, packed: bytes) -> None:
        self.family = family
        self.cohorts = cohorts
        self.choices = choices
        self.packed = packed
        self._table: tuple | None = None

    def __getstate__(self):
        return (self.family, self.cohorts, self.choices, self.packed)

    def __setstate__(self, state) -> None:
        self.family, self.cohorts, self.choices, self.packed = state
        self._table = None

    def table(self) -> tuple:
        if self._table is None:
            self._table = _unpack(self.packed)
        return self._table


class _CourseFacets:
    """A picked course's facet postings: which of its rows carry which ``(key, value)``.

    Only a faceted selection reads them, so they are a value of their own
    beside the course index -- an unfaceted selection (most of a crawler's
    walk) never fetches them.  Keyed by primary key rather than row position,
    so a copy built a moment apart from the index still answers correctly.
    The blob holds the faceted rows' primary keys (ascending, as deltas from
    the first), each row's facet group, the scope's ``(key, value)`` pairs and,
    per pair, a little-endian bitset of the facet groups carrying it.
    """

    __slots__ = ("_table", "packed")

    def __init__(self, packed: bytes) -> None:
        self.packed = packed
        self._table: tuple | None = None

    def __getstate__(self):
        return self.packed

    def __setstate__(self, state) -> None:
        self.packed = state
        self._table = None

    def table(self) -> tuple:
        if self._table is None:
            self._table = _unpack(self.packed)
        return self._table

    def matching_pks(self, facets: dict[str, str]) -> set[int]:
        """The primary keys of the rows whose project key carries every selected facet."""

        first_pk, deltas, groups, pairs, postings = self.table()
        positions = {pair: position for position, pair in enumerate(pairs)}
        matching: int | None = None
        for param, value in facets.items():
            position = positions.get(project_gallery_facets.facet_row_pair(param, value))
            found = int.from_bytes(postings[position], "little") if position is not None else 0
            matching = found if matching is None else matching & found
            if not matching:
                return set()
        if not matching:
            return set()
        return {
            pk
            for pk, group in zip(
                itertools.accumulate(deltas, initial=first_pk), groups, strict=False
            )
            if matching >> group & 1
        }


def _course_rows(course_slug: str) -> tuple | None:
    """The picked course, its visible cohorts, its select choices and its gallery rows.

    Rows are ``(pk, cohort, project, passed, repo_gone, project_key)`` in the
    gallery's default order; ``None`` when no such visible course exists.
    """

    family = Course.objects.filter(slug=course_slug, visible=True).first()
    if family is None:
        return None
    cohorts = frozenset(
        Cohort.objects.filter(course=family, visible=True).values_list("identifier", flat=True)
    )
    submissions = site_project_submissions(include_counts=False, select_related_rows=False).filter(
        project__course__course__slug=course_slug
    )
    rows = []
    choices: dict[tuple[str, str], dict] = {}
    for (
        pk,
        cohort_identifier,
        project_slug,
        project_title,
        passed,
        repo_gone,
        link,
    ) in submissions.order_by(*submissions.query.order_by, "pk").values_list(
        "pk",
        "project__course__identifier",
        "project__slug",
        "project__title",
        "passed",
        "repo_gone",
        "github_link",
    ):
        rows.append(
            (pk, cohort_identifier, project_slug, passed, bool(repo_gone), project_key(link))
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
    return family, cohorts, list(choices.values()), rows


def _pack_course_rows(rows: list[tuple]) -> bytes:
    """Pack ``(pk, cohort, project, passed, repo_gone, project_key)`` rows as columns."""

    cohort_codes: dict[str, int] = {}
    project_codes: dict[str, int] = {}
    pks: list[int] = []
    cohorts: list[int] = []
    projects: list[int] = []
    flags = bytearray()
    for pk, cohort_identifier, project_slug, passed, repo_gone, _key in rows:
        pks.append(pk)
        cohorts.append(cohort_codes.setdefault(cohort_identifier, len(cohort_codes)))
        projects.append(project_codes.setdefault(project_slug, len(project_codes)))
        flags.append((1 if passed else 0) | (2 if repo_gone else 0))
    return _pack(
        (
            _int_array(pks),
            tuple(cohort_codes),
            _int_array(cohorts),
            tuple(project_codes),
            _int_array(projects),
            bytes(flags),
        )
    )


def _pack_course_facets(rows: list[tuple], facets: dict[str, tuple]) -> bytes:
    """Pack the facet groups of ``rows`` whose project key has facet rows, and their postings."""

    group_codes: dict[str, int] = {}
    postings: dict[tuple[str, str], set[int]] = {}
    faceted: list[tuple[int, int]] = []
    for pk, _cohort, _project, _passed, _gone, key in rows:
        if not key or key not in facets:
            continue
        if key not in group_codes:
            # Group 0 is never used: a bitset's bit 0 stays clear.
            group_codes[key] = len(group_codes) + 1
            for _id, facet_key, facet_value in facets[key]:
                postings.setdefault((facet_key, facet_value), set()).add(group_codes[key])
        faceted.append((pk, group_codes[key]))
    faceted.sort()
    first_pk = faceted[0][0] if faceted else 0
    previous = first_pk
    deltas: list[int] = []
    for pk, _group in faceted[1:]:
        deltas.append(pk - previous)
        previous = pk
    pairs = tuple(sorted(postings))
    return _pack(
        (
            first_pk,
            _int_array(deltas),
            _int_array([group for _pk, group in faceted]),
            pairs,
            # Each pair's facet groups as a little-endian bitset: about half
            # the compressed size of a group-id list, and an ``&`` to match.
            tuple(_bitset(postings[pair]) for pair in pairs),
        )
    )


def _bitset(members: set[int]) -> bytes:
    bits = 0
    for member in members:
        bits |= 1 << member
    return bits.to_bytes((bits.bit_length() + 7) // 8, "little")


def _build_course_values(
    course_slug: str, *, with_facets: bool = True
) -> tuple[_CourseIndex | None, _CourseFacets | None]:
    """The course's index and (unless ``with_facets`` is off) its facets, from one row read."""

    found = _course_rows(course_slug)
    if found is None:
        return None, None
    family, cohorts, choices, rows = found
    # The selects read only the course's slug and title, never the whole row.
    index = _CourseIndex(
        _CourseName(family.slug, family.title), cohorts, choices, _pack_course_rows(rows)
    )
    if not with_facets:
        return index, None
    facets = project_gallery_facets.scope_facet_rows(
        {row[5] for row in rows if row[5]}, scope_for_family(course_slug)
    )
    return index, _CourseFacets(_pack_course_facets(rows, facets))


#: Request-memo key of the selection batch's record (``_GalleryBatch``).
_GALLERY_BATCH_MEMO_KEY = ("courses.views.site_project_gallery", "batch")


class _GalleryBatch:
    """What the selection batch looked up and did not find, and what this request built.

    A value the batch found is served by ``shared_public_value`` from the
    batch.  One it looked up and did not find is built here and never read
    again: ``shared_public_value`` would first ``GET`` the key the batch just
    missed (intake f1569b00: ``get_many, get_many, get, set, set`` for a cold
    course index).  Everything built is stored in one write when the view
    returns (``_store_gallery_batch``), so a miss whose course index, score
    map and course names are all cold is still four round trips: the page
    lookup, the batch, this write and the page store.  Each value is pickled
    when built (``blobs``), before the render can touch it, and the write is
    one ``set_many_pickled`` (one Redis ``EVAL``): Django's ``set_many`` is a
    ``MULTI``/``MSET``/``EXPIRE``.../``EXEC`` pipeline whose replies counted as
    five or six cache operations on prod (intake f1569b00, ``cache_n=8..9``).
    """

    __slots__ = ("absent", "blobs", "built", "keys")

    def __init__(self, keys: dict[tuple, str], absent: set[str]) -> None:
        self.keys = keys
        self.absent = absent
        self.built: dict[str, object] = {}
        self.blobs: dict[str, tuple[bytes, int]] = {}

    def queue(self, key: str, value: object, ttl: int) -> None:
        """Hand ``value`` out for the rest of the request and store it with the one write."""

        self.built[key] = value
        try:
            self.blobs[key] = (pickle.dumps(value, pickle.HIGHEST_PROTOCOL), ttl)
        except Exception:  # Not picklable: served this request, never stored.
            logger.warning("project gallery shared value not picklable key=%s", key, exc_info=True)


def _gallery_batch() -> _GalleryBatch | None:
    memo = current_memo()
    batch = memo.get(_GALLERY_BATCH_MEMO_KEY) if memo is not None else None
    return batch if isinstance(batch, _GalleryBatch) else None


def _batch_value_key(spec: tuple) -> str | None:
    """The key ``prefetch_shared_public_many`` resolves for ``spec`` (``None``: tier down)."""

    name, parts, bucket, builder, families, own_generation = spec
    template = shared_public_cache._key_template(
        name,
        parts,
        bucket,
        builder,
        shared_public_cache.value_families(builder, families),
        own_generation,
    )
    return shared_public_cache._resolve(template)


def _course_value_key(name: str, course_slug: str) -> str | None:
    """The key a course index or facets read resolves to now (``None``: tier down)."""

    return _batch_value_key(_course_value_spec(name, course_slug))


def _course_value_spec(name: str, course_slug: str) -> tuple:
    return (name, (course_slug,), "", _speculative_selection, None, _COURSE_ROWS_GENERATION)


def _unread_key(name: str, parts: tuple) -> str | None:
    """The key of ``name``/``parts`` when this request must build it rather than read it.

    The batch looked it up and did not find it, or this request built it
    already; ``None`` otherwise (read it through ``shared_public_value``).
    """

    batch = _gallery_batch()
    key = batch.keys.get((name, parts)) if batch is not None else None
    if key is None or batch is None or (key not in batch.absent and key not in batch.built):
        return None
    return key


def _audited_gallery_build[T](name: str, builder: Callable[[], T]) -> T:
    note_shared_value(hit=False)
    return shared_public_cache._audited_build(
        name, builder, shared_public_cache.value_families(builder, None)
    )


def _batched_value[T](
    name: str,
    builder: Callable[[], T],
    *,
    parts: tuple = (),
    ttl: int = GALLERY_INDEX_TTL_SECONDS,
    own_generation: tuple[str, ...] | None = None,
) -> T:
    """``shared_public_value(..., prefetch=False)`` for a value the selection batch looked up.

    One the batch did not find is built once per request and joins the
    request's one write (``_store_gallery_batch``), never read again.
    """

    key = _unread_key(name, parts)
    if key is None:
        return shared_public_value(
            name,
            builder,
            parts=parts,
            ttl=ttl,
            prefetch=False,
            own_generation=own_generation,
        )
    batch = cast(_GalleryBatch, _gallery_batch())
    if key not in batch.built:
        batch.queue(key, _audited_gallery_build(name, builder), ttl)
    return cast(T, batch.built[key])


def _store_gallery_batch() -> None:
    """Store every value this request built in place of a batch miss: one round trip."""

    batch = _gallery_batch()
    if batch is None or not batch.blobs:
        return
    items, batch.blobs = batch.blobs, {}
    batch.absent.difference_update(items)
    try:
        backend = shared_public_cache._backend()
        write = getattr(backend, "set_many_pickled", None)
        if callable(write):
            write(items)
            return
        by_ttl: dict[int, dict[str, object]] = {}
        for key, (blob, ttl) in items.items():
            by_ttl.setdefault(ttl, {})[key] = pickle.loads(blob)
        for ttl, values in by_ttl.items():
            backend.set_many(values, ttl)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("project gallery shared values store failed", exc_info=True)


def _course_index(course_slug: str) -> _CourseIndex | None:
    """The picked course's packed gallery index, shared for an hour (``None``: no such course).

    Read with the request's other shared values in one batch
    (``_prefetch_gallery_selection``); it never joins the path's manifest.
    When the batch did not find it, it is built with the course's facets from
    one row read, and both join the request's one write.
    """

    parts = (course_slug,)
    key = _unread_key(_COURSE_INDEX_NAME, parts)
    if key is None:
        return shared_public_value(
            _COURSE_INDEX_NAME,
            lambda: _build_course_values(course_slug, with_facets=False)[0],
            parts=parts,
            ttl=GALLERY_INDEX_TTL_SECONDS,
            prefetch=False,
            own_generation=_COURSE_ROWS_GENERATION,
        )
    batch = cast(_GalleryBatch, _gallery_batch())
    if key not in batch.built:
        index, facets = _audited_gallery_build(
            _COURSE_INDEX_NAME, lambda: _build_course_values(course_slug)
        )
        batch.queue(key, index, GALLERY_INDEX_TTL_SECONDS)
        facets_key = batch.keys.get((_COURSE_FACETS_NAME, parts))
        if index is not None and facets_key is not None and facets_key not in batch.built:
            # Built from the same row read: stored beside the index, so a
            # faceted selection under the course finds it too.
            batch.queue(facets_key, facets, GALLERY_INDEX_TTL_SECONDS)
    return cast(_CourseIndex | None, batch.built[key])


def _course_facets(course_slug: str) -> _CourseFacets | None:
    """The picked course's facet postings, shared for an hour; read only for a facet filter."""

    return _batched_value(
        _COURSE_FACETS_NAME,
        lambda: _build_course_values(course_slug)[1],
        parts=(course_slug,),
        own_generation=_COURSE_ROWS_GENERATION,
    )


def _select_from_index(
    index: _CourseIndex,
    filters,
    facets: dict[str, str],
    scope: str,
    course_facets: Callable[[], _CourseFacets | None] = lambda: None,
) -> list[int]:
    """Ordered primary keys of a valid selection, from the course index.

    The same rows and order ``_apply_filters`` computes in SQL: a picked cohort
    lists passed and not-passed rows, a wider selection passed rows only;
    ``repos=available`` drops gone repositories; a facet keeps the rows whose
    project key carries every selected ``(key, value)`` (``course_facets``,
    read only when a facet is selected).
    """

    del scope
    values = filters.cleaned_data
    cohort, project = values["cohort"], values["project"]
    available_only = values.get("repos") == "available"
    pks, cohort_names, cohort_codes, project_names, project_codes, flags = index.table()
    wanted_cohort = wanted_project = -1
    if cohort:
        if cohort not in cohort_names:
            return []
        wanted_cohort = cohort_names.index(cohort)
    if project:
        if project not in project_names:
            return []
        wanted_project = project_names.index(project)
    matched: set[int] | None = None
    if facets:
        postings = course_facets()
        matched = postings.matching_pks(facets) if postings is not None else set()
        if not matched:
            return []
    # Flag bit 1: passed; bit 2: repository gone.  A picked cohort lists
    # not-passed rows too.
    passed_only = not cohort
    selected: list[int] = []
    for position, pk in enumerate(pks):
        flag = flags[position]
        if passed_only and not flag & 1:
            continue
        if available_only and flag & 2:
            continue
        if wanted_cohort >= 0 and cohort_codes[position] != wanted_cohort:
            continue
        if wanted_project >= 0 and project_codes[position] != wanted_project:
            continue
        if matched is not None and pk not in matched:
            continue
        selected.append(pk)
    return selected


def _site_choice_rows(eligible_submissions: Callable[[], QuerySet]) -> list[dict]:
    """The site's passed (course, cohort, project) facets: the Course select's options.

    A site-wide selection reads it in the selection batch (never the path's
    prefetch manifest, which every query string of the path shares); a
    picked course reads ``_site_course_pairs`` instead.
    """

    return list(
        _batched_value(
            _SITE_FACETS_NAME,
            lambda: _choice_rows(eligible_submissions()),
            parts=_SITE_FACETS_PARTS,
        )
    )


def _site_course_pairs(eligible_submissions: Callable[[], QuerySet]) -> list[tuple[str, str]]:
    """The ``(slug, title)`` of every course with passed work: a picked course's Course select.

    The same courses ``_site_choice_rows`` names, without the cohort and
    assignment rows a picked course takes from its own index: about a tenth
    of the bytes (5.0 KB -> 0.4 KB on the prod copy, 13 Dec 2026).  Read in
    the selection batch (``prefetch=False``), so the page fetches no manifest
    values at all.
    """

    return list(
        _batched_value(
            _SITE_COURSES_NAME,
            lambda: sorted(
                eligible_submissions()
                .order_by()
                .values_list("project__course__course__slug", "project__course__course__title")
                .distinct()
            ),
        )
    )


def _site_rows(eligible_submissions: Callable[[], QuerySet]) -> tuple:
    """Every passed row's primary key in the default order, and its repository-gone flag.

    One value serves every unfaceted site-wide selection (each ``?page=N``,
    with or without ``repos=available``).  Read in the selection batch, and
    only by such a selection: on the path's prefetch manifest every faceted
    miss fetched and unpickled its ~10 KB too (intake f1569b00).  Shared for
    a minute, as the per-selection key list it replaces was, so a new project
    shows within a minute.
    """

    def build() -> tuple[bytes, bytes]:
        pks: list[int] = []
        gone: list[int] = []
        passed = eligible_submissions()
        ordered = passed.order_by(*passed.query.order_by, "pk")
        for position, (pk, repo_gone) in enumerate(ordered.values_list("pk", "repo_gone")):
            pks.append(pk)
            if repo_gone:
                gone.append(position)
        # The default order lists gone repositories last, so their positions
        # are one run: a few bytes, where a flag per row took 5 KB.
        return _pack_keys(pks), _pack_keys(gone)

    pks, gone = _batched_value(_SITE_ROWS_NAME, build, ttl=GALLERY_PKS_TTL_SECONDS)
    return _unpack_keys(pks), _unpack_keys(gone)


def _select_site_rows(eligible_submissions: Callable[[], QuerySet], filters) -> list[int]:
    """``_apply_filters`` over the passed rows, for a selection without a course or facet."""

    pks, gone = _site_rows(eligible_submissions)
    if filters.cleaned_data.get("repos") == "available" and gone:
        dropped = set(gone)
        return [pk for position, pk in enumerate(pks) if position not in dropped]
    return pks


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
    _prefetch_gallery_selection(request)
    try:
        _check_scope_query(request)
        return _shared_cache_policy(request, _render_gallery(request))
    finally:
        # A course 404 stores its ``None`` index too, as a shared read would.
        _store_gallery_batch()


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
        if project is None:
            raise ValueError("Only an assignment-scoped gallery accepts votes")
        return project_vote_response(request, cohort, project)

    _prefetch_project_list(request, course_slug, cohort_identifier, project_slug)
    # Public rows; a 404 raises out of the builder and is never stored.
    family, cohort, project = _PROJECT_LIST_SCOPE_CACHE.get_or_compute(
        _scope_meta_key(course_slug, cohort_identifier, project_slug),
        lambda: _project_scope_objects(course_slug, cohort_identifier, project_slug),
    )
    if project is not None and family is not None:
        _remember_project_scope_meta(
            course_slug,
            cohort_identifier,
            project_slug,
            project.pk,
            project.state,
            family.slug,
        )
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

    # Built on first use: a picked course's page is cut from its packed
    # index and never runs (or needs) these annotated querysets.
    all_public_submissions = functools.cache(
        lambda: site_project_submissions(include_counts=False, select_related_rows=False)
    )

    def eligible_submissions():
        return all_public_submissions().filter(passed=True)

    choice_submissions = functools.cache(
        lambda: site_project_submissions(
            include_counts=False, include_repo_state=False, select_related_rows=False
        )
    )
    # The course whose cohorts and assignments the selects offer: the page's
    # own, or the one picked on the site page (an unknown or hidden course
    # already 404s; an unknown cohort is dropped silently by the filter bar).
    selected_course = family.slug if family is not None else _one_query_value(request, "course")

    # The facets are the same for every viewer: shared across workers and
    # viewers (signed-in requests bypass the anonymous page cache).  The site
    # gallery lists passed work only, so its course list comes from passed
    # rows. A picked course offers every cohort and assignment it has public
    # submissions for (its index), never another course's failed-only facets.
    cached_index = getattr(request, "_gallery_course_index", None)
    if family is None and selected_course:
        if cached_index is not None and cached_index[0] == selected_course:
            index = cached_index[1]
        else:
            index = _course_index(selected_course)
    else:
        index = None
    course_pairs: list[tuple[str, str]] = []
    if family is None and index is not None:
        # A picked course's own rows are its index's choices; of every other
        # course the Course select needs only the slug and title, a value a
        # fraction of the site's full option rows (read in the selection batch).
        facet_rows = list(index.choices)
        course_pairs = _site_course_pairs(lambda: choice_submissions().filter(passed=True))
    elif family is None and not selected_course:
        # No course picked: the Cohort and Project selects stay empty, so the
        # Course select's (slug, title) pairs are all the page needs -- the
        # same 0.3 KB value a picked course reads, not the site's 5 KB rows.
        facet_rows = []
        course_pairs = _site_course_pairs(lambda: choice_submissions().filter(passed=True))
    elif family is None:
        facet_rows = [
            *_site_choice_rows(lambda: choice_submissions().filter(passed=True)),
            *_choice_rows(
                choice_submissions().filter(project__course__course__slug=selected_course)
            ),
        ]
    else:
        facet_rows = list(
            _PROJECT_LIST_FACETS_CACHE.get_or_compute(
                selected_course or "",
                lambda: _choice_rows(
                    choice_submissions().filter(project__course__course__slug=selected_course)
                ),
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
        course_pairs=course_pairs,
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
        selected_pks = None
        if filters.is_valid() and family is None and cohort is None:
            if index is not None:
                # Every selection under a picked course is cut from its
                # packed index (read in the request's one selection batch).
                selected_pks = _select_from_index(
                    index,
                    filters,
                    facets,
                    facet_scope,
                    lambda: _course_facets(selected_course),
                )
            elif not selected_course and not facets:
                selected_pks = _select_site_rows(eligible_submissions, filters)
        context["gallery_facet_filters"] = []
        context["gallery_facets"] = facets
        submissions_page = _shared_gallery_page(
            request,
            scoped,
            filters,
            request.GET.get("page"),
            family=family,
            cohort=cohort,
            facets=facets,
            pks=selected_pks,
            batched=family is None,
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
        project_max: dict[int, int | None] | None = None
        if project.results_final and any(
            submission.project_score > 0 for submission in submissions_page.object_list
        ):
            project_max = {
                project.pk: _PROJECT_LIST_MAX_SCORE_CACHE.get_or_compute(
                    project.pk,
                    lambda: _assignment_max_score(project),
                )
            }
        else:
            project_max = {}
        decorate_gallery_rows(
            submissions_page.object_list,
            family,
            cohort,
            project,
            max_scores=project_max,
        )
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


def _speculative_selection(request) -> tuple[str, tuple, dict[str, str]] | None:
    """The course, selectors and facets a shareable request's filter form will hold.

    Read from the raw query before anything is validated, so the request's
    shared values can be fetched in one round trip up front.  A valid,
    accepted-as-is filter (the only kind the page cache stores) cleans to
    exactly its raw value; a request whose filters clean differently only
    loses the batch: its later reads fetch their own keys as before.
    """

    raw: dict[str, str] = {}
    for key in GALLERY_FILTER_KEYS:
        values = request.GET.getlist(key)
        if len(values) > 1:
            return None
        raw[key] = values[0] if values else ""
    # ``_gallery_filters`` drops a cohort without a course, a project without a cohort.
    if not raw["course"]:
        raw["cohort"] = ""
    if not raw["cohort"]:
        raw["project"] = ""
    scope = scope_for_family(raw["course"]) if raw["course"] else ""
    facets: dict[str, str] = {}
    for param in project_gallery_facets.FACET_PARAMS:
        values = request.GET.getlist(param)
        if len(values) == 1 and project_gallery_facets.valid_value(param, values[0], scope):
            facets[param] = values[0]
    return raw["course"], tuple(sorted(raw.items())), facets


def _prefetch_gallery_selection(request) -> None:
    """Fetch the site gallery's per-query shared values in one round trip (no-op on failure).

    Before anything else reads them: a picked course's packed index (which
    the scope check, the selects and every selection under the course read),
    its facet postings when the query names a facet, the site's course names
    and the score map, plus the page value a signed-in reader shares; for a
    site-wide selection, the site's course names, the score map and its
    rows (the shared row list, or a facet selection's key list).  A picked course's miss is then the
    page lookup, this batch and the page store -- three Redis round trips --
    where it used to read the course's meta, the path manifest, a batch, the
    selection again and the 0.4 MB rows index one by one (``cache_n`` 7-13,
    12 Dec 2026).  A course whose index the batch did not find builds it (and
    its facets) and stores both in one write: four round trips, never a
    second read of a key just found missing.  No gallery value rides the
    path's prefetch manifest: it is shared by every query string of the path,
    so each miss fetched values its selection never reads (intake f1569b00).

    Every spec mirrors a ``shared_public_value(..., prefetch=False)`` read
    the render below makes: same name, parts and generation, with a
    same-file builder so the scope digest matches.  A key the render never
    reads costs only its absence from one ``get_many``.
    """

    speculated = _speculative_selection(request)
    if speculated is None:
        return
    course, selectors, facets = speculated
    sorted_facets = tuple(sorted(facets.items()))
    max_scores = (_MAX_SCORES_NAME, (), "", _speculative_selection, None, _COURSE_ROWS_GENERATION)
    specs: list[tuple] = []
    if course:
        specs += [
            _course_value_spec(_COURSE_INDEX_NAME, course),
            (_SITE_COURSES_NAME, (), "", _speculative_selection, None, None),
            max_scores,
        ]
        if facets:
            specs.append(_course_value_spec(_COURSE_FACETS_NAME, course))
    else:
        # Site-wide: the course names, the score map and the selection's
        # rows -- the one shared row list for an unfaceted page, a facet
        # set's own key list otherwise.  Nothing rides the path's manifest,
        # so a faceted page never fetches the unfaceted row list.
        specs += [
            (_SITE_COURSES_NAME, (), "", _speculative_selection, None, None),
            max_scores,
        ]
        if facets:
            specs.append(
                (
                    _PKS_NAME,
                    ("", "", selectors, sorted_facets),
                    "",
                    _speculative_selection,
                    None,
                    None,
                )
            )
        else:
            specs.append((_SITE_ROWS_NAME, (), "", _speculative_selection, None, None))
    if request.META.get(PAGE_CACHE_ENVIRON_KEY) != "miss":
        # An anonymous miss builds its page directly and never reads this.
        raw_page = request.GET.get("page")
        page_part = "" if raw_page is None else str(raw_page)
        specs.append(
            (
                _PAGE_NAME,
                ("", "", selectors, sorted_facets, page_part),
                "",
                _speculative_selection,
                None,
                None,
            )
        )
    if not specs:
        return
    try:
        prefetch_shared_public_many(specs)
    except Exception:  # A cache outage must never fail the gallery.
        return
    _note_gallery_batch(specs, course)


def _note_gallery_batch(specs: list[tuple], course: str) -> None:
    """Record which of the batch's values it did not find (``_GalleryBatch``).

    Only when the batch really ran (the tier is on, the request has a memo and
    every key resolves); otherwise every read falls back to its own lookup.
    A picked course's facets key is listed even when the batch skipped it:
    a cold index builds them from the same row read.
    """

    memo = current_memo()
    if memo is None or not shared_public_cache._enabled():
        return
    keys: dict[tuple, str] = {}
    fetched: list[str] = []
    for spec in specs:
        key = _batch_value_key(spec)
        if key is None:
            return
        keys[(spec[0], tuple(spec[1]))] = key
        fetched.append(key)
    if course:
        facets_key = _course_value_key(_COURSE_FACETS_NAME, course)
        if facets_key is None:
            return
        keys[(_COURSE_FACETS_NAME, (course,))] = facets_key
    held = memo.get(shared_public_cache._BATCH_MEMO_KEY)
    found = held if isinstance(held, dict) else {}
    memo[_GALLERY_BATCH_MEMO_KEY] = _GalleryBatch(
        keys, {key for key in fetched if key not in found}
    )


def _ordered_gallery_pks(
    submissions, filters, *, family, cohort, selectors, facets: dict[str, str] | None = None
) -> list[int]:
    """Every gallery row's primary key in display order, shared for a minute per filter set.

    Sorting the whole gallery (about 5,400 passed rows site-wide, each with a
    correlated ``repo_gone`` check) and counting it used to run on every page
    of a walk through ``?page=N``; the ordered list is a few KB packed
    (``_pack_keys``), so one build serves every page of the same selection, and
    the count is its length.
    Never on the path's manifest: one path carries many filter sets.  A
    site-wide facet selection's list is looked up in the selection batch and,
    when missing, built and stored with the request's one write.
    """

    facets = facets or {}

    def build() -> bytes:
        ordered = _apply_filters(submissions, filters)
        if not facets:
            return _pack_keys(list(ordered.values_list("pk", flat=True)))
        # Facets belong to the project key (a folder's own key, never the
        # repository around it), which is computed from the submitted link.
        keys = project_gallery_facets.matching_project_keys(facets)
        return _pack_keys(
            [
                pk
                for pk, link in ordered.values_list("pk", "github_link")
                if project_key(link) in keys
            ]
        )

    packed = _batched_value(
        _PKS_NAME,
        build,
        parts=(
            family.pk if family is not None else "",
            cohort.pk if cohort is not None else "",
            selectors,
            tuple(sorted(facets.items())),
        ),
        ttl=GALLERY_PKS_TTL_SECONDS,
    )
    return _unpack_keys(packed)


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
    "project__description",
    "project__evaluation_criteria",
    "project__course__description",
    "project__course__outcome",
    "project__course__promo_summary",
    "project__course__course__description",
    "project__course__course__starting_point",
    "project__course__course__prerequisites",
    "project__course__course__weekly_commitment",
    "project__course__course__instructors",
    "project__course__course__progression",
    "project__course__course__outcome",
    "project__course__course__project_summary",
    "project__course__course__catalog_tools",
    "project__course__course__catalog_fits",
    "enrollment__student__password",
    "enrollment__student__learner_profile__about_me",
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
    submissions: Callable[[], QuerySet],
    filters,
    raw_page,
    *,
    family,
    cohort,
    facets: dict[str, str] | None = None,
    pks: list[int] | None = None,
    batched: bool = False,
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
                submissions(),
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
        # The site gallery's selection batch looked the score map up.
        decorate_gallery_rows(rows, family, cohort, prefetch_max_scores=not batched)
        return page.number, len(ordered), rows

    if request.META.get(PAGE_CACHE_ENVIRON_KEY) == "miss":
        number, total, rows = build()
    else:
        number, total, rows = shared_public_value(
            _PAGE_NAME,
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
