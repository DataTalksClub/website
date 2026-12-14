"""Facet filters for the project gallery (project-facets-v1, proposal 4.5).

The gallery offers one single-value select per facet filter; the options and
which filters appear come from :mod:`courses.services.project_facets` and from
the facet rows of the repositories in the current scope:

* universal filters (cloud, domain, project type, practices)
  everywhere; course-specific ones only when the scope is one course family;
* an option shows with its count of repositories and only when that count is
  above zero; a filter shows only when at least 25% of the scope's
  repositories carry its key (``FILTER_MIN_COVERAGE``), so no filter hides
  most projects;
* unknown is absence: a repository without a ``cloud`` row is simply not
  matched by a cloud filter.

Facets belong to the submission's *project key*
(``courses.services.project_gallery_links``): ``owner/name`` for a whole
repository, ``owner/name/<folder>`` for a folder inside one; a folder
submission never inherits the facets of the repository around it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from sys import intern

from django.db.models import Count, Q, QuerySet

from courses.models import ProjectRepoFacet
from courses.services import project_facets as vocab

#: The "Practices" select: one practice at a time, each a boolean file facet.
PRACTICES = (
    ("docker", "has_docker", "Docker"),
    ("iac", "has_iac", "Infrastructure as code"),
    ("ci", "has_ci", "CI"),
    ("tests", "has_tests", "Tests"),
)
_UNIVERSAL = ("cloud", "domain", "app_type")
#: Course-specific filters in the order the bar shows them.
_COURSE_FILTERS = (
    "orchestrator",
    "warehouse",
    "bi_tool",
    "ml_task",
    "ml_framework",
    "serving",
    "experiment_tracking",
    "monitoring",
    "vector_store",
    "retrieval",
    "llm_provider",
    "llm_evaluation",
    "ai_tools",
    "web_stack",
    "agent_config",
    "languages",
    "asset_class",
    "sma_task",
)
#: Every GET parameter a facet filter may use.
FACET_PARAMS = (*_UNIVERSAL, "practice", *_COURSE_FILTERS)


@dataclass
class FacetFilter:
    param: str
    label: str
    choices: list[tuple[str, str]]  # (value, "Label (count)")
    keys: tuple[str, ...]


def candidate_params(scope: str) -> list[str]:
    """Filters that may appear for ``scope`` (``""`` = several courses)."""

    params = [*_UNIVERSAL, "practice"]
    if scope:
        params += [param for param in _COURSE_FILTERS if vocab.KEYS[param].filter_in(scope)]
    return params


def valid_value(param: str, value: str, scope: str) -> bool:
    if param not in candidate_params(scope):
        return False
    if param == "practice":
        return value in {name for name, _key, _label in PRACTICES}
    spec = vocab.KEYS[param]
    return value in spec.values and value != vocab.NONE


def matching_project_key_rows(selected: dict[str, str]) -> QuerySet:
    """One row per project key that carries every selected facet."""

    pairs = {facet_row_pair(param, value) for param, value in selected.items()}
    if not pairs:
        return ProjectRepoFacet.objects.none()
    return (
        project_key_rows_for_pairs(pairs)
        .values("enrichment__repo_lower")
        .annotate(matched=Count("pk"))
        .filter(matched=len(pairs))
    )


def project_key_rows_for_pairs(pairs: set[tuple[str, str]]) -> QuerySet:
    """Facet rows matching any requested stored pair, without implicit ordering."""

    if not pairs:
        return ProjectRepoFacet.objects.none()
    predicates = Q()
    for key, value in sorted(pairs):
        predicates |= Q(key=key, value=value)
    return ProjectRepoFacet.objects.filter(predicates).order_by()


def matching_project_keys(selected: dict[str, str]) -> set[str]:
    """Project keys (``owner/name`` or ``owner/name/<folder>``) matching every facet."""

    return set(matching_project_key_rows(selected).values_list("enrichment__repo_lower", flat=True))


def _row_matches(param: str, value: str, key: str, row_value: str) -> bool:
    """Check one stored facet row against a selected filter."""

    if param == "practice":
        wanted = dict((name, practice) for name, practice, _label in PRACTICES).get(value, "")
        return key == wanted and row_value == vocab.TRUE
    return key == param and row_value == value


def facet_row_pair(param: str, value: str) -> tuple[str, str]:
    """The one ``(key, value)`` facet row a selected filter matches (``_row_matches``)."""

    if param == "practice":
        wanted = dict((name, practice) for name, practice, _label in PRACTICES).get(value, "")
        return wanted, vocab.TRUE
    return param, value


def keys_matching_rows(
    selected: dict[str, str], rows_by_key: dict[str, tuple[tuple[int, str, str], ...]]
) -> set[str]:
    """``matching_project_keys`` over facet rows already read (``scope_facet_rows``).

    ``selected`` holds only values ``valid_value`` accepted for the scope the
    rows were read for, so every key a selection can name is among them.
    """

    return {
        project
        for project, rows in rows_by_key.items()
        if all(
            any(_row_matches(param, value, key, row_value) for _id, key, row_value in rows)
            for param, value in selected.items()
        )
    }


def scope_facet_keys(scope: str) -> list[str]:
    """Every facet key the filters of ``scope`` read (their params and the practices)."""

    keys = {param for param in candidate_params(scope) if param != "practice"}
    keys |= {key for _name, key, _label in PRACTICES}
    return sorted(keys)


def scope_facet_rows(
    repo_slugs: set[str], scope: str
) -> dict[str, tuple[tuple[int, str, str], ...]]:
    """``(enrichment_id, key, value)`` of every repository in ``repo_slugs``, by project key."""

    found: dict[str, list[tuple[int, str, str]]] = {}
    if repo_slugs:
        for repo_lower, enrichment_id, key, value in ProjectRepoFacet.objects.filter(
            enrichment__repo_lower__in=list(repo_slugs), key__in=scope_facet_keys(scope)
        ).values_list("enrichment__repo_lower", "enrichment_id", "key", "value"):
            # Interned: a shared value pickles each repeated key and value once.
            found.setdefault(repo_lower, []).append((enrichment_id, intern(key), intern(value)))
    return {repo: tuple(rows) for repo, rows in found.items()}


def facet_filters(repo_slugs: set[str], scope: str) -> list[FacetFilter]:
    """The facet selects to show for the repositories in scope, with counts."""

    if not repo_slugs:
        return []
    rows = list(
        ProjectRepoFacet.objects.filter(
            enrichment__repo_lower__in=list(repo_slugs), key__in=scope_facet_keys(scope)
        ).values_list("enrichment_id", "key", "value")
    )
    return facet_filters_from_rows(rows, len(repo_slugs), scope)


def facet_filters_from_rows(
    rows: list[tuple[int, str, str]], total: int, scope: str
) -> list[FacetFilter]:
    """``facet_filters`` for facet rows already read: ``total`` repositories in scope."""

    params = candidate_params(scope)
    if not total:
        return []
    covered: dict[str, set[int]] = {}
    counts: Counter[tuple[str, str]] = Counter()
    for enrichment_id, key, value in rows:
        covered.setdefault(key, set()).add(enrichment_id)
        counts[(key, value)] += 1
    threshold = total * vocab.FILTER_MIN_COVERAGE

    def shown(key: str) -> bool:
        return len(covered.get(key, ())) >= threshold and bool(covered.get(key))

    filters: list[FacetFilter] = []
    for param in params:
        if param == "practice":
            choices = [
                (name, f"{label} ({counts[(key, vocab.TRUE)]})")
                for name, key, label in PRACTICES
                if counts[(key, vocab.TRUE)] and shown(key)
            ]
            if choices:
                filters.append(FacetFilter("practice", "Practices", choices, ("practice",)))
            continue
        if not shown(param):
            continue
        spec = vocab.KEYS[param]
        if spec.kind == vocab.BOOL:
            values = [vocab.TRUE]
            label = spec.label
        else:
            values = [value for value in spec.values if value != vocab.NONE]
            label = spec.label
        choices = [
            (value, f"{_option_label(param, value)} ({counts[(param, value)]})")
            for value in values
            if counts[(param, value)]
        ]
        if choices:
            filters.append(FacetFilter(param, label, choices, (param,)))
    return filters


def _option_label(param: str, value: str) -> str:
    if value == vocab.TRUE:
        return "Yes"
    return vocab.value_label(value)


def active_filter_label(param: str, value: str) -> str:
    """Human label for an active facet filter chip in the gallery filter bar."""

    if param == "practice":
        for name, _key, label in PRACTICES:
            if name == value:
                return label
    spec = vocab.KEYS.get(param)
    if spec is not None and spec.kind == vocab.BOOL and value == vocab.TRUE:
        return spec.label
    return vocab.value_label(value)


def card_chip_items(rows: list[tuple[str, str]], limit: int = 4) -> list[tuple[str, str, str]]:
    """Up to ``limit`` ``(key, value, label)`` chip tuples from a repository's facet rows."""

    by_key: dict[str, list[str]] = {}
    for key, value in rows:
        by_key.setdefault(key, []).append(value)
    items: list[tuple[str, str, str]] = []
    seen_labels: set[str] = set()
    for key in vocab.CHIP_KEYS:
        for value in by_key.get(key, []):
            if value in {vocab.NONE, "other", "other-cloud"} or len(items) >= limit:
                continue
            label = vocab.value_label(value)
            if label not in seen_labels:
                seen_labels.add(label)
                items.append((key, value, label))
    return items


def card_chips(rows: list[tuple[str, str]], limit: int = 4) -> list[str]:
    """Up to ``limit`` chip labels from a repository's facet rows, fixed order."""

    return [label for _key, _value, label in card_chip_items(rows, limit=limit)]
