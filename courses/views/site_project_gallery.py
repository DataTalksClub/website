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
from django.core.cache.backends.locmem import LocMemCache
from django.core.paginator import Page, Paginator
from django.db.models import (
    BigIntegerField,
    Case,
    Exists,
    F,
    FilteredRelation,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.functions import JSONObject, RowNumber
from django.http import Http404, HttpRequest, HttpResponse, HttpResponsePermanentRedirect, QueryDict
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
    PROJECT_GALLERY_FAMILY,
    cache_generation,
    family_generation,
)
from core.request_cache import current_memo
from core.request_phases import note_shared_value, shared_read
from core.shared_public_cache import shared_public_value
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
from courses.views.project_submission_viewer import (
    GalleryJSONAggregate,
    project_viewer_state,
    with_project_viewer,
)
from courses.views.project_submission_votes import project_vote_response

logger = logging.getLogger(__name__)
_gallery_project_key = functools.lru_cache(maxsize=8192)(project_key)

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
_COURSE_MATCHES_GENERATION = (*_COURSE_ROWS_GENERATION, PROJECT_GALLERY_FAMILY)
#: The gallery's filters, in the order the form and every generated URL use.
GALLERY_FILTER_KEYS = ("course", "cohort", "project", "repos")
#: Facet keys a gallery card reads: its chips.
CARD_FACET_KEYS = CHIP_KEYS
#: Query keys an older gallery URL used, and the filter each one became.
LEGACY_FILTER_KEYS = {"year": "cohort", "assignment": "project"}
#: Shared value names the selection batch (``_prefetch_gallery_selection``) reads.
_COURSE_INDEX_NAME = "project-gallery-course-index"
_COURSE_KEYS_NAME = "project-gallery-course-keys"
_COURSE_MATCHES_NAME = "project-gallery-course-matches"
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
# Only the public model fields and public choices enter this value.
_SIGNED_LIST_PUBLIC_CACHE: SharedTTLCache = SharedTTLCache(
    "courses.project_list_public_scope",
    ttl_seconds=GALLERY_INDEX_TTL_SECONDS,
    invalidated_by_labels=frozenset(
        {
            "courses.course",
            "courses.cohort",
            "courses.project",
            "courses.projectcriteriaset",
            "courses.projectcriteriaassignment",
            "courses.reviewcriteria",
        }
    ),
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
    entries: list[tuple[SharedTTLCache[Any, Any], Any]] = []
    scope_cache = (
        _SIGNED_LIST_PUBLIC_CACHE if request.user.is_authenticated else _PROJECT_LIST_SCOPE_CACHE
    )
    entries.append((scope_cache, _scope_meta_key(course_slug, cohort_identifier, project_slug)))
    if facets_course and not request.user.is_authenticated:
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


def _project_lookup(course_slug, cohort_identifier, project_slug):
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
    return lookup


@functools.lru_cache(maxsize=32)
def _signed_scope_query(user_id: int):
    """Reuse only unevaluated ORM plans keyed by numeric viewer id.

    Each caller filters a fresh clone. Never hold a user instance, materialized
    row, visibility decision, or vote in this process cache.
    """
    projects = with_project_viewer(
        _with_rubric_options(Project.objects.select_related("course__course", "criteria_set")),
        user_id,
    )
    # One per visible assignment with public work. An EXISTS keeps an
    # assignment with hundreds of submissions out of the array more than once.
    public = site_project_submissions(
        include_counts=False,
        include_repo_state=False,
        select_related_rows=False,
    ).filter(project_id=OuterRef("pk"))
    choices = (
        Project.objects.filter(course__course_id=OuterRef("course__course_id"))
        .filter(Exists(public))
        .order_by()
        .values("course__course_id")
        .annotate(
            rows=GalleryJSONAggregate(
                JSONObject(
                    cohort="course__identifier",
                    slug="slug",
                    title="title",
                )
            )
        )
        .values("rows")
    )
    projects = projects.annotate(choice_rows=Subquery(choices))
    return projects


def _signed_project_scope(user, course_slug, cohort_identifier, project_slug):
    """Keep the live viewer on the request. Cache only a public projection."""
    fresh = None

    def load():
        nonlocal fresh
        lookup = _project_lookup(course_slug, cohort_identifier, project_slug)
        project = get_object_or_404(_signed_scope_query(user.pk).all(), **lookup)
        fresh = project
        family = project.course.course
        facets = [
            {
                "project__course__course__slug": family.slug,
                "project__course__course__title": family.title,
                "project__course__identifier": row["cohort"],
                "project__slug": row["slug"],
                "project__title": row["title"],
            }
            for row in project.choice_rows or ()
        ]

        # Construct a new model from concrete public fields; never pickle the
        # annotated project or any viewer fields in the shared cache.
        fields = [field.attname for field in Project._meta.concrete_fields]
        public = Project.from_db(project._state.db, fields, [getattr(project, f) for f in fields])
        public.course = project.course
        public.criteria_set = project.criteria_set
        if project.results_final:
            vars(public)["_gallery_max_score"] = _assignment_max_score(project)
        return public, facets

    public, facets = _SIGNED_LIST_PUBLIC_CACHE.get_or_compute(
        _scope_meta_key(course_slug, cohort_identifier, project_slug), load
    )
    project = fresh if fresh is not None else public
    return project.course.course, project.course, project, facets


def _project_scope_objects(course_slug, cohort_identifier, project_slug):
    if course_slug and project_slug:
        lookup = _project_lookup(course_slug, cohort_identifier, project_slug)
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

    if hasattr(project, "_gallery_max_score"):
        return project._gallery_max_score
    yaml_criteria = project_yaml_criteria(project)
    if yaml_criteria:
        return sum(max_points(criterion) for criterion in yaml_criteria) or None
    if hasattr(project, "assigned_options"):
        return _options_max_score(
            project.assigned_options or getattr(project, "legacy_options", None) or ()
        )
    return _criteria_max_score(project)


def _with_rubric_options(projects):
    from courses.models.project import ReviewCriteria

    def options_for(group: str, **filters) -> Subquery:
        return Subquery(
            ReviewCriteria.objects.filter(**filters)
            .order_by()
            .values(group)
            .annotate(options_rows=GalleryJSONAggregate("options"))
            .values("options_rows")
        )

    return projects.annotate(
        assigned_options=options_for(
            "project_assignments__project_id", project_assignments__project_id=OuterRef("pk")
        ),
        legacy_options=Case(
            When(
                course__curriculum_format="legacy",
                then=options_for("course_id", course_id=OuterRef("course_id")),
            )
        ),
    )


def _build_assignment_max_scores() -> dict[int, int | None]:
    """Read each rubric's maximum with the set, explicit, legacy precedence."""

    from courses.models.project import normalize_stored_criteria

    projects = _with_rubric_options(Project.objects).values_list(
        "id",
        "evaluation_criteria",
        "criteria_set__criteria",
        "assigned_options",
        "legacy_options",
    )
    scored: dict[int, int | None] = {}
    for project_id, evaluation_criteria, set_criteria, assigned, legacy in projects:
        yaml_criteria = normalize_stored_criteria(set_criteria or list(evaluation_criteria or []))
        if yaml_criteria:
            scored[project_id] = sum(max_points(criterion) for criterion in yaml_criteria) or None
        else:
            options = assigned or legacy or ()
            scored[project_id] = _options_max_score(options)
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


_CARD_ENRICHMENT_FIELDS = (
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


def _card_enrichments() -> QuerySet:
    return ProjectRepoEnrichment.objects.annotate(
        card_facet=FilteredRelation("facet_rows", condition=Q(facet_rows__key__in=CARD_FACET_KEYS))
    ).annotate(
        card_id=F("card_facet__id"),
        card_key=F("card_facet__key"),
        card_value=F("card_facet__value"),
    )


def _gallery_enrichments(slugs: set[str], loaded: dict[str, list]) -> tuple[dict, dict]:
    """Collect just the page's repositories and facet chips, reusing any joined rows."""

    missing = slugs - loaded.keys()
    rows = (
        _card_enrichments()
        .filter(repo_lower__in=missing)
        .order_by("pk", "card_id")
        .values(*_CARD_ENRICHMENT_FIELDS, "card_id", "card_key", "card_value")
        if missing
        else ()
    )
    enrichments: dict[str, ProjectRepoEnrichment] = {}
    facets: dict[int, list[tuple[str, str]]] = {}
    db = ProjectRepoEnrichment.objects.db
    field_order = [
        field.attname
        for field in ProjectRepoEnrichment._meta.concrete_fields
        if field.attname in _CARD_ENRICHMENT_FIELDS
    ]

    def add(row):
        slug = row["repo_lower"]
        if slug not in enrichments:
            enrichments[slug] = ProjectRepoEnrichment.from_db(
                db, field_order, [row[field] for field in field_order]
            )
        if row["card_key"] is not None:
            facets.setdefault(row["id"], []).append((row["card_key"], row["card_value"]))

    for row in rows:
        add(row)
    for slug in slugs & loaded.keys():
        for row in sorted(loaded[slug], key=lambda row: row["card_id"] or 0):
            add(row)
    return enrichments, facets


def decorate_gallery_rows(
    submissions,
    family=None,
    cohort=None,
    project=None,
    *,
    prefetch_max_scores: bool = True,
    max_scores: dict[int, int | None] | None = None,
    loaded_enrichments: dict[str, list] | None = None,
):
    slugs: set[str] = set()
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
        slug = submission.repository_owner_name.lower()
        submission.repo_slug = slug
        # A folder inside a bigger repository (``/tree/<ref>/<path>``) is the
        # project: its enrichment is keyed by ``owner/name/<path>``, never by
        # the repository around it (often the learner's course notes).
        location = github_location(submission.github_link)
        submission.project_location = location
        submission.project_key = location.project_key if location else ""
        slugs.update(key for key in (slug, submission.project_key) if key)
    enrichments, facet_rows = _gallery_enrichments(slugs, loaded_enrichments or {})
    for submission in submissions:
        repo_enrichment = enrichments.get(submission.repo_slug)
        location = submission.project_location
        in_folder = location is not None and bool(location.path)
        # The repository row describes a whole-repository submission only.
        enrichment = enrichments.get(submission.project_key) if in_folder else repo_enrichment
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
        facets = _facet_selection(request, scope_for_family(supplied_course))
        index = _course_index(supplied_course, facets)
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
    per-selection value is stored for these filters. Facet matching reads the
    repository and folder identities from a separate packed value.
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


def _rank_gallery_rows(submissions: QuerySet) -> QuerySet:
    """Keep the original SQL order when combining submissions with metadata rows."""

    ordering = [
        F(field[1:]).desc() if field.startswith("-") else F(field).asc()
        for field in (*cast(tuple[str, ...], submissions.query.order_by), "pk")
    ]
    return submissions.order_by().annotate(gallery_position=Window(RowNumber(), order_by=ordering))


def _course_rows(
    course_slug: str,
    facet_pairs: set[tuple[str, str]] | None = None,
) -> tuple[_CourseIndex | None, bytes, dict[tuple[str, str], list[int]]]:
    """Build the course index and its project keys; optionally match the active facets."""

    scope = (
        Course.objects.filter(slug=course_slug, visible=True)
        .annotate(visible_cohorts=FilteredRelation("cohorts", condition=Q(cohorts__visible=True)))
        .order_by()
        .values_list(
            Value(0),
            Value(None, output_field=BigIntegerField()),
            F("slug"),
            F("title"),
            F("visible_cohorts__identifier"),
            Value(False),
            Value(False),
            Value(""),
        )
    )
    ordered = _rank_gallery_rows(_course_submissions(course_slug)).values_list(
        "gallery_position",
        "pk",
        "project__course__identifier",
        "project__slug",
        "project__title",
        "passed",
        "repo_gone",
        "github_link",
    )
    records = ordered.union(scope, all=True)
    if facet_pairs:
        # Match only the requested values on the first read, without
        # materializing all the other facets each repository carries.
        keys = project_gallery_facets.project_key_rows_for_pairs(facet_pairs).values_list(
            Value(-1),
            Value(None, output_field=BigIntegerField()),
            F("enrichment__repo_lower"),
            F("key"),
            F("value"),
            Value(False),
            Value(False),
            Value(""),
        )
        records = ordered.union(scope, keys, all=True)

    family = None
    cohorts: set[str] = set()
    rows = []
    choices: dict[tuple[str, str], dict] = {}
    project_keys: dict[int, str] = {}
    pairs_by_key: dict[str, list[tuple[str, str]]] = {}
    matches: dict[tuple[str, str], list[int]] = {pair: [] for pair in facet_pairs or ()}
    batch = _gallery_batch()
    for (
        rank,
        pk,
        cohort_or_course,
        project_or_title,
        title_or_cohort,
        passed,
        gone,
        link,
    ) in records.order_by("gallery_position"):
        if rank == -1:
            pairs_by_key.setdefault(cohort_or_course, []).append(
                (project_or_title, title_or_cohort)
            )
            continue
        if pk is None:
            family = _CourseName(cohort_or_course, project_or_title)
            if title_or_cohort is not None:
                cohorts.add(title_or_cohort)
            continue
        assert family is not None
        if batch is not None:
            batch.links[pk] = link
        key = _gallery_project_key(link)
        if key:
            project_keys[pk] = key
            for pair in pairs_by_key.get(key, ()):
                matches[pair].append(pk)
        rows.append((pk, cohort_or_course, project_or_title, passed, bool(gone)))
        choices.setdefault(
            (cohort_or_course, project_or_title),
            {
                "project__course__course__slug": family.slug,
                "project__course__course__title": family.title,
                "project__course__identifier": cohort_or_course,
                "project__slug": project_or_title,
                "project__title": title_or_cohort,
            },
        )
    index = (
        _CourseIndex(family, frozenset(cohorts), list(choices.values()), _pack_course_rows(rows))
        if family is not None
        else None
    )
    return index, _pack(tuple(project_keys.items())), matches


def _course_submissions(course_slug: str, *, ordered: bool = True) -> QuerySet:
    return site_project_submissions(
        include_counts=False,
        include_repo_state=ordered,
        select_related_rows=False,
    ).filter(project__course__course__slug=course_slug)


def _pack_course_rows(rows: list[tuple]) -> bytes:
    """Pack ``(pk, cohort, project, passed, repo_gone, project_key)`` rows as columns."""

    cohort_codes: dict[str, int] = {}
    project_codes: dict[str, int] = {}
    pks: list[int] = []
    cohorts: list[int] = []
    projects: list[int] = []
    flags = bytearray()
    for pk, cohort_identifier, project_slug, passed, repo_gone in rows:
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


#: Request-memo key of the selection batch's record (``_GalleryBatch``).
_GALLERY_BATCH_MEMO_KEY = ("courses.views.site_project_gallery", "batch")
# Keep only values built here so a local hit never extends a shared value's
# remaining lifetime. Keys already include the relevant generation tokens.
_GALLERY_LOCAL_VALUES = LocMemCache("dtc-project-gallery", {"OPTIONS": {"MAX_ENTRIES": 128}})


class _GalleryBatch:
    """Track shared misses and buffer the values built to fill them.

    The response store can write these values and the HTML together. Private
    responses still flush the public values through the request-end callback.
    """

    __slots__ = ("absent", "blobs", "built", "found", "keys", "links", "project_keys")

    def __init__(self, keys: dict[tuple, str], found: dict[str, Any]) -> None:
        self.keys = keys
        self.found = found
        self.absent = set(keys.values()) - found.keys()
        self.built: dict[str, object] = {}
        self.blobs: dict[str, tuple[bytes, int]] = {}
        self.links: dict[int, str] = {}
        self.project_keys: dict[int, str] = {}

    def queue(self, key: str, value: object, ttl: int) -> None:
        """Hand ``value`` out for the rest of the request and store it with the one write."""

        self.built[key] = value
        try:
            self.blobs[key] = (pickle.dumps(value, pickle.HIGHEST_PROTOCOL), ttl)
            _GALLERY_LOCAL_VALUES.set(key, value, ttl)
        except Exception:  # Not picklable: served this request, never stored.
            logger.warning("project gallery shared value not picklable key=%s", key, exc_info=True)


def _gallery_batch() -> _GalleryBatch | None:
    memo = current_memo()
    batch = memo.get(_GALLERY_BATCH_MEMO_KEY) if memo is not None else None
    return batch if isinstance(batch, _GalleryBatch) else None


def _batch_value_key(spec: tuple, tokens: dict[str, str] | None = None) -> str | None:
    """Resolve the same key that the shared public value reader uses."""

    name, parts, bucket, builder, families, own_generation = spec
    template = shared_public_cache._key_template(
        name,
        parts,
        bucket,
        builder,
        shared_public_cache.value_families(builder, families),
        own_generation,
    )
    if tokens is None:
        return shared_public_cache._resolve(template)
    head, slot, tail = template.split(shared_public_cache._SLOT, 2)
    if own_generation is not None:
        generation = family_generation(own_generation, tokens=tokens)
    else:
        generation = cache_generation(shared_public_cache._spec_families(slot), tokens=tokens)
    return f"{head}{generation}{tail}" if generation is not None else None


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
    """Let the page store commit built values with HTML; flush at request end if bypassed."""

    batch = _gallery_batch()
    if batch is None or not batch.blobs:
        return
    try:
        backend = shared_public_cache._backend()
        state = shared_public_cache._prefetch(backend)
        if state is not None:
            state.pending.update(batch.blobs)
    except Exception:  # A cache backend outage must never fail a page.
        logger.warning("project gallery shared values store failed", exc_info=True)


def _facet_pairs(facets: dict[str, str]) -> set[tuple[str, str]]:
    return {project_gallery_facets.facet_row_pair(param, value) for param, value in facets.items()}


def _missing_course_facet_keys(
    course_slug: str, pairs: set[tuple[str, str]], batch: _GalleryBatch
) -> dict[tuple[str, str], str]:
    return {
        pair: key
        for pair in pairs
        if (key := batch.keys.get((_COURSE_MATCHES_NAME, (course_slug, pair)))) is not None
        and key in batch.absent
        and key not in batch.built
    }


def _course_index(course_slug: str, facets: dict[str, str] | None = None) -> _CourseIndex | None:
    """The compact course ordering and select options, reused by every selection."""

    parts = (course_slug,)
    key = _unread_key(_COURSE_INDEX_NAME, parts)
    if key is None:
        return shared_public_value(
            _COURSE_INDEX_NAME,
            lambda: _course_rows(course_slug)[0],
            parts=parts,
            ttl=GALLERY_INDEX_TTL_SECONDS,
            prefetch=False,
            own_generation=_COURSE_ROWS_GENERATION,
        )
    batch = cast(_GalleryBatch, _gallery_batch())
    if key not in batch.built:
        missing = _missing_course_facet_keys(course_slug, _facet_pairs(facets or {}), batch)
        index, project_keys, matches = _audited_gallery_build(
            _COURSE_INDEX_NAME, lambda: _course_rows(course_slug, set(missing))
        )
        batch.queue(key, index, GALLERY_INDEX_TTL_SECONDS)
        if index is not None:
            # Packed separately so regular pagination only reads the narrow index.
            project_key_cache_key = _course_value_key(_COURSE_KEYS_NAME, course_slug)
            if project_key_cache_key is not None:
                batch.queue(project_key_cache_key, project_keys, GALLERY_INDEX_TTL_SECONDS)
            for pair, match_key in missing.items():
                batch.queue(match_key, _pack_keys(sorted(matches[pair])), GALLERY_PKS_TTL_SECONDS)
    return cast(_CourseIndex | None, batch.built[key])


def _course_project_keys(course_slug: str) -> dict[int, str]:
    def build() -> bytes:
        links = _course_submissions(course_slug, ordered=False).values_list("pk", "github_link")
        return _pack(tuple((pk, _gallery_project_key(link)) for pk, link in links))

    packed = _batched_value(
        _COURSE_KEYS_NAME,
        build,
        parts=(course_slug,),
        own_generation=_COURSE_ROWS_GENERATION,
    )
    return dict(_unpack(packed))


def _course_facet_matches(course_slug: str, facets: dict[str, str]) -> set[int]:
    """Intersect the stored ID lists for this selection's individual facet values."""

    if not facets:
        return set()
    pairs = _facet_pairs(facets)
    project_keys = _course_project_keys(course_slug)
    batch = _gallery_batch()
    if batch is None or any(
        (_COURSE_MATCHES_NAME, (course_slug, pair)) not in batch.keys for pair in pairs
    ):
        matching_repos = project_gallery_facets.matching_project_keys(facets)
        return {pk for pk, repo in project_keys.items() if repo in matching_repos}

    missing = _missing_course_facet_keys(course_slug, pairs, batch)
    if missing:

        def build() -> dict[tuple[str, str], list[int]]:
            pks_by_repo: dict[str, list[int]] = {}
            for pk, repo in project_keys.items():
                pks_by_repo.setdefault(repo, []).append(pk)
            matches: dict[tuple[str, str], list[int]] = {pair: [] for pair in missing}
            rows = project_gallery_facets.project_key_rows_for_pairs(set(missing)).values_list(
                "key", "value", "enrichment__repo_lower"
            )
            for key, value, repo in rows:
                matches[(key, value)].extend(pks_by_repo.get(repo, ()))
            return matches

        fresh_matches = _audited_gallery_build(_COURSE_MATCHES_NAME, build)
        for pair, key in missing.items():
            batch.queue(key, _pack_keys(sorted(fresh_matches[pair])), GALLERY_PKS_TTL_SECONDS)

    values = batch.found | batch.built
    keys = [batch.keys[(_COURSE_MATCHES_NAME, (course_slug, pair))] for pair in pairs]
    id_sets = [set(_unpack_keys(cast(bytes, values[key]))) for key in keys]
    id_sets.sort(key=len)
    batch.project_keys = project_keys
    return id_sets[0].intersection(*id_sets[1:])


def _select_from_index(
    index: _CourseIndex,
    filters,
    facets: dict[str, str],
    facet_matches: Callable[[], set[int]],
) -> list[int]:
    """Ordered primary keys of a valid selection, from the course index.

    The same rows and order ``_apply_filters`` computes in SQL: a picked cohort
    lists passed and not-passed rows, a wider selection passed rows only;
    ``repos=available`` drops gone repositories; a facet keeps the rows whose
    project key carries every selected ``(key, value)``.
    """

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
        matched = facet_matches()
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
        batch = _gallery_batch()
        courses_key = _unread_key(_SITE_COURSES_NAME, ())
        fields = ["pk", "repo_gone"]
        if batch is not None:
            fields.append("github_link")
        if courses_key is not None:
            fields.extend(("project__course__course__slug", "project__course__course__title"))
        courses = set()
        for position, (pk, repo_gone, *extra) in enumerate(ordered.values_list(*fields)):
            pks.append(pk)
            if repo_gone:
                gone.append(position)
            if batch is not None:
                batch.links[pk] = extra[0]
                if courses_key is not None:
                    courses.add((extra[1], extra[2]))
        if batch is not None and courses_key is not None:
            batch.queue(courses_key, sorted(courses), GALLERY_INDEX_TTL_SECONDS)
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
        # Keep a negative course lookup for the same lifetime as the index.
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
    signed_choices = None
    if request.user.is_authenticated and course_slug and project_slug:
        family, cohort, project, signed_choices = _signed_project_scope(
            request.user, course_slug, cohort_identifier, project_slug
        )
    else:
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
    return _shared_cache_policy(
        request, _render_gallery(request, family, cohort, project, signed_choices=signed_choices)
    )


def _render_gallery(
    request,
    family: Course | None = None,
    cohort: Cohort | None = None,
    project: Project | None = None,
    *,
    signed_choices=None,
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
        if _unread_key(_SITE_COURSES_NAME, ()) and _unread_key(_SITE_ROWS_NAME, ()):
            # One cold read also supplies the course names when this query
            # needs the site-wide ordering and neither value was cached.
            _site_rows(eligible_submissions)
        course_pairs = _site_course_pairs(lambda: choice_submissions().filter(passed=True))
    elif family is None:
        facet_rows = [
            *_site_choice_rows(lambda: choice_submissions().filter(passed=True)),
            *_choice_rows(
                choice_submissions().filter(project__course__course__slug=selected_course)
            ),
        ]
    elif signed_choices is not None:
        facet_rows = signed_choices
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
                    lambda: _course_facet_matches(selected_course, facets),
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


def _speculative_selection(query: QueryDict) -> tuple[str, tuple, dict[str, str]] | None:
    """The course, selectors and facets a shareable request's filter form will hold.

    Read from the raw query before anything is validated, so the request's
    shared values can be fetched in one round trip up front.  A valid,
    accepted-as-is filter (the only kind the page cache stores) cleans to
    exactly its raw value; a request whose filters clean differently only
    loses the batch: its later reads fetch their own keys as before.
    """

    raw: dict[str, str] = {}
    for key in GALLERY_FILTER_KEYS:
        values = query.getlist(key)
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
        values = query.getlist(param)
        if len(values) == 1 and project_gallery_facets.valid_value(param, values[0], scope):
            facets[param] = values[0]
    return raw["course"], tuple(sorted(raw.items())), facets


def _gallery_selection_specs(query: QueryDict, *, include_page: bool) -> list[tuple]:
    speculated = _speculative_selection(query)
    if speculated is None:
        return []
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
            specs.append(_course_value_spec(_COURSE_KEYS_NAME, course))
            specs.extend(
                (
                    _COURSE_MATCHES_NAME,
                    (course, pair),
                    "",
                    _speculative_selection,
                    None,
                    _COURSE_MATCHES_GENERATION,
                )
                for pair in sorted(_facet_pairs(facets))
            )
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
    if include_page:
        # An anonymous miss builds its page directly and never reads this.
        raw_page = query.get("page")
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
    return specs


_LOOKUP_MISSING = object()


def gallery_lookup_extras(
    request: HttpRequest, tokens: dict[str, str] | None, canonical_query: str | None
) -> dict[str, object] | None:
    """Include selection values in the HTML lookup using this worker's prior tokens.

    The view only uses results whose keys match the newly read generations.
    If a generation changed, it fetches those keys through the normal batch.
    """
    if tokens is None or not shared_public_cache._enabled():
        return None
    query = QueryDict(canonical_query) if canonical_query is not None else request.GET
    specs = _gallery_selection_specs(query, include_page=False)
    keys = [key for spec in specs if (key := _batch_value_key(spec, tokens)) is not None]
    local = _GALLERY_LOCAL_VALUES.get_many(keys)
    # Carry local hits through request entry as well, so an expiry during the
    # lookup doesn't cause a second read for the same versioned key.
    extras = dict.fromkeys(set(keys) - local.keys(), _LOOKUP_MISSING)
    request._gallery_lookup = (extras, local)  # type: ignore[attr-defined]
    return extras


def _prefetch_gallery_selection(request: HttpRequest) -> None:
    """Reuse the HTML lookup's selection values and fetch any remaining keys."""
    specs = _gallery_selection_specs(
        request.GET, include_page=request.META.get(PAGE_CACHE_ENVIRON_KEY) != "miss"
    )
    if not specs:
        return
    memo = current_memo()
    if memo is None or not shared_public_cache._enabled():
        return
    keys: dict[tuple, str] = {}
    local_keys: list[str] = []
    for spec in specs:
        key = _batch_value_key(spec)
        if key is None:
            return
        keys[(spec[0], spec[1])] = key
        if spec[0] != _PAGE_NAME:
            local_keys.append(key)

    found = _GALLERY_LOCAL_VALUES.get_many(local_keys)
    looked_up, local = cast(
        tuple[dict[str, object], dict[str, object]], getattr(request, "_gallery_lookup", ({}, {}))
    )
    for key in keys.values():
        if key in local:
            found.setdefault(key, local[key])
        if key in looked_up and looked_up[key] is not _LOOKUP_MISSING:
            found.setdefault(key, looked_up[key])
    missing = set(keys.values()) - found.keys() - looked_up.keys()
    if missing:
        try:
            with shared_read():
                found.update(shared_public_cache._backend().get_many(missing))
        except Exception:  # Fail open to the ordinary shared-value reads.
            return

    score_key = keys[(_MAX_SCORES_NAME, ())]
    if score_key not in found:
        # Unscored pages never build the optional map. Remember its absence
        # briefly so a walk through them does not spend a Redis trip on it.
        _GALLERY_LOCAL_VALUES.set(score_key, None, GALLERY_SHARED_TTL_SECONDS)
    elif found[score_key] is None:
        del found[score_key]
    memo.setdefault(shared_public_cache._BATCH_MEMO_KEY, {}).update(found)
    memo[_GALLERY_BATCH_MEMO_KEY] = _GalleryBatch(keys, found)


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
        # Read matching project keys and ordered submissions in one statement.
        # Rank the key rows first so each URL only needs one pass through the
        # same Python parser used by cards, including folder and escaped links.
        rows = _rank_gallery_rows(ordered).values_list("gallery_position", "pk", "github_link")
        keys = project_gallery_facets.matching_project_key_rows(facets).values_list(
            Value(0), Value(None, output_field=BigIntegerField()), F("enrichment__repo_lower")
        )
        matching: set[str] = set()
        links = {}
        for _, pk, key_or_link in rows.union(keys, all=True).order_by("gallery_position"):
            if pk is None:
                matching.add(key_or_link)
            elif matching and _gallery_project_key(key_or_link) in matching:
                links[pk] = key_or_link
        batch = _gallery_batch()
        if batch is not None:
            batch.links.update(links)
        return _pack_keys(list(links))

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


#: A gallery card reads only these public display fields. In particular, never
#: fetch account credentials, contact info, or the assignment's rubric here.
_GALLERY_ROW_FIELDS = (
    "pk",
    "github_link",
    "passed",
    "project_score",
    "repo_status",
    "project__slug",
    "project__title",
    "project__state",
    "project__course__identifier",
    "project__course__course__slug",
    "project__course__course__title",
    "enrollment__display_name",
    "enrollment__display_public_profile",
    "enrollment__student__first_name",
    "enrollment__student__last_name",
    "enrollment__student__learner_profile__certificate_name",
)


def _page_enrichment_payload(keys: set[str]) -> Subquery:
    records = (
        _card_enrichments()
        .filter(repo_lower__in=keys)
        .order_by()
        .annotate(group=Value(1))
        .values("group")
        .annotate(
            payload=GalleryJSONAggregate(
                JSONObject(
                    **{
                        field: F(field)
                        for field in (*_CARD_ENRICHMENT_FIELDS, "card_id", "card_key", "card_value")
                    }
                )
            )
        )
        .values("payload")
    )
    return Subquery(records)


def _hydrate_gallery_page(
    page_ids: list[int],
) -> tuple[dict[int, ProjectSubmission], dict[str, list]]:
    """Load public card fields, skipping vote, review and sort annotations."""

    rows = (
        ProjectSubmission.objects.filter(pk__in=page_ids)
        .select_related(
            "project",
            "project__course",
            "project__course__course",
            "enrollment",
            "enrollment__student",
            "enrollment__student__learner_profile",
        )
        .only(*_GALLERY_ROW_FIELDS)
    )
    batch = _gallery_batch()
    snapshot = batch.links if batch is not None else {}
    keys = {
        key
        for pk in page_ids
        if pk in snapshot
        for key in (_github_repo_slug(snapshot[pk]), project_key(snapshot[pk]))
        if key
    }
    if batch is not None:
        for pk in page_ids:
            if project := batch.project_keys.get(pk):
                keys.add(project)
                keys.add("/".join(project.split("/", 2)[:2]))
    if not keys:
        return rows.in_bulk(), {}
    # Run the uncorrelated enrichment read once, returning its payload on a
    # single page row. The decorator gets missing keys from the current URLs,
    # including a URL changed between the index and this query.
    first_pk = page_ids[0]
    found = rows.annotate(
        page_enrichments=Case(When(pk=first_pk, then=_page_enrichment_payload(keys)))
    ).in_bulk()
    if first_pk not in found:
        return cast(dict[int, ProjectSubmission], found), {}
    records = found[first_pk].page_enrichments
    del found[first_pk].page_enrichments
    loaded: dict[str, list] = {key: [] for key in keys}
    for record in records or ():
        loaded[record["repo_lower"]].append(record)
    return cast(dict[int, ProjectSubmission], found), loaded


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
        found, enrichments = _hydrate_gallery_page(page_ids) if page_ids else ({}, {})
        rows = [found[pk] for pk in page_ids if pk in found]
        # The site gallery's selection batch looked the score map up.
        decorate_gallery_rows(
            rows, family, cohort, prefetch_max_scores=not batched, loaded_enrichments=enrichments
        )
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
    catalogue policy applies. The response middleware keeps credentialed
    requests and query strings outside the reviewed grammar private.
    """

    if getattr(request, "private_response_required", False):
        apply_private_no_store(response)
    elif not response.has_header("Cache-Control"):
        response["Cache-Control"] = "max-age=0, must-revalidate"
    return response
