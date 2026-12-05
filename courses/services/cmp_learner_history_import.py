"""Import the CMP export's learner history into the database.

Step 4 of ``_docs/runbooks/production-data-migration.md`` has two halves.
``accounts.services.cmp_learner_import`` moves the accounts themselves; this
module moves everything that hangs off one -- course registrations, enrollments,
homework submissions and answers, project submissions, peer reviews, criteria
responses, evaluation scores and per-user Wrapped statistics.  Nine tables,
roughly half a million rows, and every one of them personal data.

Never import (a security boundary, not a style preference)
----------------------------------------------------------

:data:`FORBIDDEN_TABLES`.  A session, an OAuth account or token, or a management
API token never travels, whatever a future revision of this module does.
``socialaccount_socialtoken`` is named there even though the current export does
not contain it, so a future export cannot introduce it quietly.

Do **not** substitute ``review_import``'s ``SENSITIVE_TABLES`` here.  That list
builds a sanitized *review* database and excludes every table this importer
exists to move; using it would import nothing and report success.

Reconcile, never invent
-----------------------

``import_cmp_content`` writes cohorts, homework, questions, projects and review
criteria without keeping CMP's row ids, and ``import_cmp_learners`` writes the
accounts.  So every foreign key here is resolved against what those importers
already wrote, through :class:`Resolution`, built once per run from natural keys:

* a cohort by slug;
* a homework through the pairing ``import_cmp_content`` recorded, else by
  ``(cohort, slug)`` (a repository-authored homework keeps its repository slug);
* a project through the pairing ``import_cmp_content`` recorded, else by
  ``(cohort, slug)``;
* a question by its text within its homework -- and, where one homework repeats
  a question's text verbatim, by the order the texts appear, which is the order
  ``import_cmp_content`` writes them in;
* a review criterion by ``(cohort, description)``, unique within a course in the
  export;
* a registration campaign by slug, and a Wrapped year by year;
* an account through the claims ``import_cmp_learners`` recorded in the
  target database (``accounts.models.CmpLearnerClaim``);
* an enrollment, submission, project submission or peer review through this
  importer's own claims, written by the earlier stage of the same run.

A row whose parent does not resolve is **counted under a named bucket and
skipped**.  Nothing is invented to hang a child off: a placeholder cohort or a
stand-in account would turn a reportable gap into data that looks real.  The
buckets are in :data:`UNRESOLVED_BUCKETS` and every one of them is a count --
never a source value, because the source values here are learner answers, names
and addresses.

Order
-----

The tables are imported in :data:`TABLE_ORDER`, which is dependency order: a
submission cannot be written before the enrollment it belongs to exists, and an
answer cannot be written before its submission.  Each stage's claims are the
next stage's foreign keys.

Resumability
------------

Every table is walked in ascending source-id order in fixed-size batches, with
its high-water mark in ``courses.models.CmpHistoryImportProgress``.  A batch's
writes and its watermark advance share one transaction, so a process killed
mid-batch leaves that batch wholly rolled back and a re-run picks up from the
last committed one.  ``--status`` reports how far a run got without opening the
export at all.

Claim tracking
--------------

Which target row this importer created for a given CMP source id is script-owned
state, not a column on a live model -- the same rule
``accounts.services.cmp_learner_import`` follows, and for the same reason: a
source-system row id is provenance of a one-time import, and the permanent
schema carries only what the running application reads.

:class:`CmpHistoryClaims` keeps one ``CmpHistoryClaim`` row per imported source
id, in this database.  :meth:`CmpHistoryClaims.record` runs *inside* the batch's
transaction, so a claim is committed atomically with the row it maps and the
watermark that counts it -- there is no separate file that can fall behind a
commit (audit REL-04).  If claims are lost outright (rows deleted while the
watermark survived), a re-run re-resolves each row's natural key and *attaches*
to the row already there (``rows_attached``) instead of duplicating it, wherever
the target model has a natural key to attach by.

Before the first write, the run is bound to its exact inputs
(:func:`_open_run_binding`): the export file's SHA-256 digest plus this
importer's schema and importer versions are recorded once and must match on
every later run, including a kill-and-resume (audit REL-03).  The user claims
this importer reconciles against are read from the same database, so they
cannot describe a different one; a rebuilt target database starts with no
binding, no claims and no watermark, and can only begin a fresh import.
Pre-binding JSON claims files from earlier revisions are deliberately not
adopted: they carry no provenance, and adopting them would be inferring
ownership from matching ids.

Timestamps
----------

``created_at``/``enrollment_date``/``calculated_at`` are historical facts, so
they are restored from the export after the insert.  Django stamps
``auto_now_add`` and ``auto_now`` columns during the write itself, and the rows
go in through ``bulk_create`` -- which also, deliberately, bypasses the
``save()`` overrides that would otherwise invent a leaderboard name for an
enrollment or re-point a registration at its campaign's current cohort.  A row
is copied as the export has it.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn

from django.db import models, transaction
from django.utils.dateparse import parse_datetime

from accounts.models import User
from accounts.services.cmp_learner_import import (
    _assert_forbidden_tables_untouched,
    _get_progress,
    _open_run_binding,
    _readonly,
    _suppress_outbound_notifications,
)
from courses.models import (
    Answer,
    CmpHistoryClaim,
    CmpHistoryImportBinding,
    CmpHistoryImportProgress,
    Cohort,
    CourseRegistration,
    CriteriaResponse,
    Enrollment,
    Homework,
    PeerReview,
    Project,
    ProjectEvaluationScore,
    ProjectSubmission,
    Question,
    RegistrationCampaign,
    ReviewCriteria,
    Submission,
    UserWrappedStatistics,
    WrappedStatistics,
)
from courses.services.cmp_content_import import homework_pairings, project_pairings
from courses.services.course_family_identity import (
    UnparseableEditionSlug,
    family_and_year_from_edition_slug,
)

__all__ = [
    "CONTENT_TABLES",
    "DEFAULT_BATCH_SIZE",
    "FORBIDDEN_TABLES",
    "LEARNER_TABLES",
    "READ_TABLES",
    "TABLE_ORDER",
    "UNRESOLVED_BUCKETS",
    "CmpHistoryClaims",
    "CmpHistoryImportError",
    "HistoryImportResult",
    "Resolution",
    "TableReport",
    "dry_run_counts",
    "import_cmp_learner_history",
    "progress_status",
]

DEFAULT_BATCH_SIZE = 2000

SCHEMA_VERSION = 2
IMPORTER_VERSION = "cmp-learner-history-import-2"
BINDING_KIND = "learner-history"

# This importer's own never-import set. Deliberately not review_import's
# SENSITIVE_TABLES -- see the module docstring.
FORBIDDEN_TABLES = frozenset(
    {
        "django_session",
        "socialaccount_socialaccount",
        "socialaccount_socialapp",
        "socialaccount_socialapp_sites",
        "socialaccount_socialtoken",
        "accounts_token",
    }
)

# Dependency order: each stage's claims are the next stage's foreign keys.
TABLE_ORDER: tuple[str, ...] = (
    "courses_courseregistration",
    "courses_enrollment",
    "courses_submission",
    "courses_answer",
    "courses_projectsubmission",
    "courses_peerreview",
    "courses_criteriaresponse",
    "courses_projectevaluationscore",
    "courses_userwrappedstatistics",
)

LEARNER_TABLES = frozenset(TABLE_ORDER)

# Read to resolve foreign keys, never copied: import_cmp_content owns these.
CONTENT_TABLES = frozenset(
    {
        "courses_course",
        "courses_homework",
        "courses_question",
        "courses_project",
        "courses_reviewcriteria",
        "courses_registrationcampaign",
        "courses_wrappedstatistics",
    }
)

READ_TABLES = LEARNER_TABLES | CONTENT_TABLES

# Every reason a source row can be skipped, so a report has a fixed shape and a
# reader can tell "none of these" from "this bucket did not exist yet".
UNRESOLVED_BUCKETS: tuple[str, ...] = (
    "campaign",
    "cohort",
    "criteria",
    "enrollment",
    "homework",
    "peer_review",
    "project",
    "project_submission",
    "question",
    "source_json_invalid",
    "submission",
    "user",
    "wrapped",
)


class CmpHistoryImportError(RuntimeError):
    """A fail-closed refusal that never renders a source value."""


def _refuse(code: str) -> NoReturn:
    raise CmpHistoryImportError(code)


class _Unresolved(Exception):
    """A parent row this import will not invent. Carries a bucket, never a value."""

    def __init__(self, bucket: str) -> None:
        if bucket not in UNRESOLVED_BUCKETS:  # pragma: no cover - a code-shape guard
            _refuse("unresolved-bucket-unknown")
        super().__init__(bucket)
        self.bucket = bucket


@dataclass(slots=True)
class CmpHistoryClaims:
    """This importer's own durable "CMP source id -> target pk" record, per table.

    Backed by the script-owned ``CmpHistoryClaim`` table: :meth:`record` is
    called inside the batch's ``transaction.atomic()`` block, so a claim is
    committed atomically with the row it maps and the watermark that counts it
    (audit REL-04).  Not thread- or process-safe for concurrent writers: this
    is a single-threaded one-time script, the same assumption
    ``CmpHistoryImportProgress`` makes.
    """

    _tables: dict[str, dict[int, int]]

    def __init__(self) -> None:
        self._tables = {}

    @classmethod
    def load(cls) -> CmpHistoryClaims:
        return cls()

    def table(self, table: str) -> dict[int, int]:
        cached = self._tables.get(table)
        if cached is not None:
            return cached
        rows = CmpHistoryClaim.objects.filter(table=table).values_list("source_id", "target_id")
        loaded = {int(source_id): int(target_id) for source_id, target_id in rows}
        self._tables[table] = loaded
        return loaded

    def record(self, table: str, source_id: int, target_id: int) -> None:
        """Persist one claim in the caller's transaction.

        Must run inside the same ``transaction.atomic()`` block as the write
        that created or attached ``target_id``; a rolled-back batch discards
        this insert along with everything else it did.
        """

        CmpHistoryClaim.objects.create(table=table, source_id=source_id, target_id=target_id)
        self.table(table)[source_id] = target_id

    def record_many(self, table: str, pairs: Iterable[tuple[int, int]]) -> None:
        """Persist a batch of claims in one query inside the caller's transaction."""

        batch = list(pairs)
        if not batch:
            return
        CmpHistoryClaim.objects.bulk_create(
            [
                CmpHistoryClaim(table=table, source_id=source_id, target_id=target_id)
                for source_id, target_id in batch
            ]
        )
        cache = self.table(table)
        for source_id, target_id in batch:
            cache[source_id] = target_id

    def counts(self) -> dict[str, int]:
        return {table: len(self.table(table)) for table in TABLE_ORDER}


def _rows(
    connection: sqlite3.Connection, table: str, sql: str, parameters: tuple = ()
) -> list[Any]:
    if table not in READ_TABLES:  # pragma: no cover - a code-shape guard
        _refuse("forbidden-table-boundary-violated")
    try:
        return list(connection.execute(sql, parameters))
    except sqlite3.Error:
        _refuse("source-query-failed")


def _count(connection: sqlite3.Connection, table: str) -> int:
    return int(_rows(connection, table, f"select count(*) from {table}")[0][0])  # noqa: S608


def _text(value: Any) -> str:
    """A NOT NULL ``blank=True`` column: a source NULL becomes "", never None."""

    return "" if value is None else str(value)


def _moment(value: Any) -> datetime | None:
    if value in (None, ""):
        return None
    parsed = parse_datetime(str(value).replace(" ", "T", 1))
    if parsed is None:
        _refuse("source-datetime-invalid")
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _json_list(value: Any) -> list[Any] | None:
    """A JSONField column the export stores as text.

    Every one of the export's such values parses as a list today, so one that
    does not is a shape this importer has never seen: the row is bucketed and
    skipped rather than stored as something a reader would have to guess at.
    """

    if value in (None, ""):
        return None
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError:
        raise _Unresolved("source_json_invalid") from None
    if not isinstance(parsed, list):
        raise _Unresolved("source_json_invalid")
    return parsed


@dataclass(frozen=True, slots=True)
class Resolution:
    """CMP source id -> target primary key, for every parent this import needs.

    Built once per run from natural keys, because ``import_cmp_content`` and
    ``import_cmp_learners`` keep no CMP row id on the rows they write.  A source
    id absent from a map is a parent the target database does not hold; the child
    row is reported under its bucket, never given an invented parent.
    """

    users: Mapping[int, int]
    cohorts: Mapping[int, int]
    campaigns: Mapping[int, int]
    homework: Mapping[int, int]
    questions: Mapping[int, int]
    projects: Mapping[int, int]
    criteria: Mapping[int, int]
    wrapped: Mapping[int, int]
    # The rows earlier stages of this same run created. Read live, because the
    # enrollment a submission needs was claimed a few batches ago.
    claims: CmpHistoryClaims

    def user(self, source_id: Any) -> int:
        resolved = self.users.get(source_id)
        if resolved is None:
            raise _Unresolved("user")
        return resolved

    def cohort(self, source_id: Any) -> int:
        resolved = self.cohorts.get(source_id)
        if resolved is None:
            raise _Unresolved("cohort")
        return resolved

    def campaign(self, source_id: Any) -> int:
        resolved = self.campaigns.get(source_id)
        if resolved is None:
            raise _Unresolved("campaign")
        return resolved

    def homework_row(self, source_id: Any) -> int:
        resolved = self.homework.get(source_id)
        if resolved is None:
            raise _Unresolved("homework")
        return resolved

    def question(self, source_id: Any) -> int:
        resolved = self.questions.get(source_id)
        if resolved is None:
            raise _Unresolved("question")
        return resolved

    def project(self, source_id: Any) -> int:
        resolved = self.projects.get(source_id)
        if resolved is None:
            raise _Unresolved("project")
        return resolved

    def criterion(self, source_id: Any) -> int:
        resolved = self.criteria.get(source_id)
        if resolved is None:
            raise _Unresolved("criteria")
        return resolved

    def wrapped_year(self, source_id: Any) -> int:
        resolved = self.wrapped.get(source_id)
        if resolved is None:
            raise _Unresolved("wrapped")
        return resolved

    def enrollment_if_known(self, source_id: Any) -> int | None:
        """The enrollment for a source id, or ``None`` -- for the one place a
        missing one is a link this page will not render rather than a row this
        import will not write."""

        try:
            return self.enrollment(source_id)
        except _Unresolved:
            return None

    def _claimed(self, table: str, source_id: Any, bucket: str) -> int:
        resolved = None if source_id is None else self.claims.table(table).get(int(source_id))
        if resolved is None:
            raise _Unresolved(bucket)
        return resolved

    def enrollment(self, source_id: Any) -> int:
        return self._claimed("courses_enrollment", source_id, "enrollment")

    def submission(self, source_id: Any) -> int:
        return self._claimed("courses_submission", source_id, "submission")

    def project_submission(self, source_id: Any) -> int:
        return self._claimed("courses_projectsubmission", source_id, "project_submission")

    def peer_review(self, source_id: Any) -> int:
        return self._claimed("courses_peerreview", source_id, "peer_review")


def _cohort_map(
    connection: sqlite3.Connection,
    family_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    cohort_slug_overrides: Mapping[str, str] = MappingProxyType({}),
) -> dict[int, int]:
    """Source ``courses_course`` id -> target Cohort pk, by slug.

    Almost every edition's local slug is exactly the CMP slug, so that raw match is
    tried first.  A course whose family was renamed after CMP's own export (the same
    ``family_slug_overrides`` correction ``import_cmp_content`` applies -- for example
    ai-dev-tools-zoomcamp, which CMP still exports as ``ai-dev-tools-<year>``) is stored
    locally under the *corrected* slug, so a row that misses the raw match is retried
    against the correction before its whole learner history is reported unresolved.
    """

    local = dict(Cohort.objects.values_list("slug", "pk"))
    resolved = {}
    for row in _rows(connection, "courses_course", "select id, slug from courses_course"):
        raw_slug = str(row["slug"])
        slug = cohort_slug_overrides.get(raw_slug, raw_slug)
        target = local.get(slug)
        if target is None:
            try:
                family_slug, year = family_and_year_from_edition_slug(slug)
            except UnparseableEditionSlug:
                pass
            else:
                corrected = family_slug_overrides.get(family_slug, family_slug)
                target = local.get(f"{corrected}-{year}")
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _campaign_map(connection: sqlite3.Connection) -> dict[int, int]:
    local = dict(RegistrationCampaign.objects.values_list("slug", "pk"))
    resolved = {}
    rows = _rows(
        connection,
        "courses_registrationcampaign",
        "select id, slug from courses_registrationcampaign",
    )
    for row in rows:
        target = local.get(str(row["slug"]))
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _homework_map(connection: sqlite3.Connection, cohorts: Mapping[int, int]) -> dict[int, int]:
    """Source homework id -> target pk.

    ``import_cmp_content`` records which local row it paired each CMP homework with
    (:func:`courses.services.cmp_content_import.homework_pairings`), and that pairing
    wins: on a modules or shared cohort a repository-authored row keeps its repository
    slug, so CMP's slug no longer names it.  A homework the content import has not
    paired falls back to ``(cohort, slug)``, which is the identity both sides agree on
    everywhere else.
    """

    rows_by_pk = {
        pk: course_id
        for pk, course_id in Homework.objects.filter(
            course_id__in=set(cohorts.values())
        ).values_list("pk", "course_id")
    }
    local = {
        (course_id, slug): pk
        for course_id, slug, pk in Homework.objects.filter(
            course_id__in=set(cohorts.values())
        ).values_list("course_id", "slug", "pk")
    }
    pairings = homework_pairings()
    resolved: dict[int, int] = {}
    rows = _rows(connection, "courses_homework", "select id, course_id, slug from courses_homework")
    for row in rows:
        cohort_pk = cohorts.get(row["course_id"])
        if cohort_pk is None:
            continue
        paired = pairings.get(int(row["id"]))
        if paired is not None and rows_by_pk.get(paired) == cohort_pk:
            resolved[int(row["id"])] = paired
            continue
        target = local.get((cohort_pk, str(row["slug"])))
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _question_map(connection: sqlite3.Connection, homework: Mapping[int, int]) -> dict[int, int]:
    """Source question id -> target pk, by text within its homework.

    A question carries no business key of its own, so ``import_cmp_content``
    reconciles a homework's questions by text, in source-id order. Text is
    therefore the identity, and where one homework repeats a text verbatim --
    exactly one homework in the export does -- the repeats are paired in that
    same order.  A text the target does not hold stays out of the map, and the
    answers pointing at it are bucketed rather than attached to a question that
    asked something else.
    """

    by_homework: dict[int, dict[str, list[int]]] = {}
    local = (
        Question.objects.filter(homework_id__in=set(homework.values()))
        .order_by("pk")
        .values_list("homework_id", "text", "pk")
    )
    for homework_pk, text, pk in local:
        by_homework.setdefault(homework_pk, {}).setdefault(text, []).append(pk)

    resolved: dict[int, int] = {}
    rows = _rows(
        connection,
        "courses_question",
        "select id, homework_id, text from courses_question order by id",
    )
    for row in rows:
        homework_pk = homework.get(row["homework_id"])
        if homework_pk is None:
            continue
        available = by_homework.get(homework_pk, {}).get(str(row["text"]))
        if available:
            resolved[int(row["id"])] = available.pop(0)
    return resolved


def _project_map(connection: sqlite3.Connection, cohorts: Mapping[int, int]) -> dict[int, int]:
    """Source project id -> target pk: the content import's pairing, else ``(cohort, slug)``.

    A repository-authored attempt paired through ``project_slug_overrides`` keeps its
    repository slug, so only the recorded pairing names it.
    """

    rows_by_pk = dict(
        Project.objects.filter(course_id__in=set(cohorts.values())).values_list("pk", "course_id")
    )
    local = {
        (course_id, slug): pk
        for course_id, slug, pk in Project.objects.filter(
            course_id__in=set(cohorts.values())
        ).values_list("course_id", "slug", "pk")
    }
    pairings = project_pairings()
    resolved: dict[int, int] = {}
    rows = _rows(connection, "courses_project", "select id, course_id, slug from courses_project")
    for row in rows:
        cohort_pk = cohorts.get(row["course_id"])
        if cohort_pk is None:
            continue
        paired = pairings.get(int(row["id"]))
        if paired is not None and rows_by_pk.get(paired) == cohort_pk:
            resolved[int(row["id"])] = paired
            continue
        target = local.get((cohort_pk, str(row["slug"])))
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _criteria_map(connection: sqlite3.Connection, cohorts: Mapping[int, int]) -> dict[int, int]:
    """Source review criterion id -> target pk, by ``(cohort, description)``.

    A criterion has no slug. ``import_cmp_content`` reconciles a cohort's criteria
    by its verbatim description, and a description is unique
    within a course throughout the export -- so the description is the identity.
    A criterion the target does not hold keeps its responses and scores out
    rather than attaching them to a different question about the project.
    """

    local = {
        (course_id, description): pk
        for course_id, description, pk in ReviewCriteria.objects.filter(
            course_id__in=set(cohorts.values())
        ).values_list("course_id", "description", "pk")
    }
    resolved: dict[int, int] = {}
    rows = _rows(
        connection,
        "courses_reviewcriteria",
        "select id, course_id, description from courses_reviewcriteria",
    )
    for row in rows:
        cohort_pk = cohorts.get(row["course_id"])
        if cohort_pk is None:
            continue
        target = local.get((cohort_pk, str(row["description"])))
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _wrapped_map(connection: sqlite3.Connection) -> dict[int, int]:
    """Source Wrapped id -> target pk, by year.

    ``courses_wrappedstatistics`` is not one of the tables this migration
    imports -- the runbook leaves its fate to an owner decision, and it is a
    derived platform-wide aggregate that ``courses.wrapped_statistics`` can
    recalculate.  So the parent is resolved against whatever the target database
    already holds for that year, and per-user rows for a year with no parent are
    reported under ``wrapped`` rather than given an invented one.  The years the
    export itself carries are created beforehand by :func:`_ensure_wrapped_years`.
    """

    local = dict(WrappedStatistics.objects.values_list("year", "pk"))
    resolved = {}
    rows = _rows(
        connection, "courses_wrappedstatistics", "select id, year from courses_wrappedstatistics"
    )
    for row in rows:
        target = local.get(row["year"])
        if target is not None:
            resolved[int(row["id"])] = target
    return resolved


def _json_or_empty(value: Any) -> list[Any]:
    """A Wrapped aggregate column the export stores as JSON text."""

    if value in (None, ""):
        return []
    try:
        parsed = json.loads(str(value))
    except json.JSONDecodeError:
        _refuse("source-json-invalid")
    return parsed if isinstance(parsed, list) else []


def _ensure_wrapped_years(connection: sqlite3.Connection) -> int:
    """Carry CMP's published Wrapped year across as the parent of its learner pages.

    A learner's Wrapped page is a figure CMP *published* (CMP calculated 2025 on
    2025-12-17 and linked it from the course emails).  Recomputing it here would
    change the numbers learners saw and shared -- the native calculator counts
    different activity -- so the specification keeps historical Wrapped readable
    as CMP left it.  The parent is therefore the CMP row itself, copied verbatim
    and closed (``is_final``), not a placeholder.  Sharing stays off: a share
    link is a member decision this import cannot make for them.  A year this
    database already holds is left exactly as it is.

    Returns how many year rows were created.
    """

    existing = set(WrappedStatistics.objects.values_list("year", flat=True))
    created = 0
    for row in _rows(
        connection,
        "courses_wrappedstatistics",
        "select * from courses_wrappedstatistics order by id",
    ):
        year = int(row["year"])
        if year in existing:
            continue
        columns = set(row.keys())

        def pick(name: str, default: Any = None, row: Any = row, columns: set = columns) -> Any:
            return row[name] if name in columns and row[name] is not None else default

        calculated_at = _moment(pick("calculated_at"))
        created_at = _moment(pick("created_at"))
        stats = WrappedStatistics.objects.create(
            year=year,
            is_visible=bool(pick("is_visible", False)),
            is_final=True,
            sharing_enabled=False,
            data_through=calculated_at,
            total_participants=int(pick("total_participants", 0)),
            total_enrollments=int(pick("total_enrollments", 0)),
            total_hours=float(pick("total_hours", 0)),
            total_certificates=int(pick("total_certificates", 0)),
            total_points=int(pick("total_points", 0)),
            course_stats=_json_or_empty(pick("course_stats")),
            leaderboard=_json_or_empty(pick("leaderboard")),
        )
        # ``calculated_at`` and ``created_at`` are auto-stamped on create; restore
        # CMP's own so the page does not claim it was calculated today.
        restore = {
            name: value
            for name, value in (("calculated_at", calculated_at), ("created_at", created_at))
            if value is not None
        }
        if restore:
            WrappedStatistics.objects.filter(pk=stats.pk).update(**restore)
        existing.add(year)
        created += 1
    return created


def _build_resolution(
    connection: sqlite3.Connection,
    *,
    users: Mapping[int, int],
    claims: CmpHistoryClaims,
    family_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    cohort_slug_overrides: Mapping[str, str] = MappingProxyType({}),
) -> Resolution:
    cohorts = _cohort_map(connection, family_slug_overrides, cohort_slug_overrides)
    homework = _homework_map(connection, cohorts)
    return Resolution(
        users=users,
        cohorts=cohorts,
        campaigns=_campaign_map(connection),
        homework=homework,
        questions=_question_map(connection, homework),
        projects=_project_map(connection, cohorts),
        criteria=_criteria_map(connection, cohorts),
        wrapped=_wrapped_map(connection),
        claims=claims,
    )


def _course_registration(row: Any, resolution: Resolution) -> CourseRegistration:
    """A CMP registration, copied as the export has it.

    ``course`` and ``user`` are nullable in the export and stay so here; a
    *present* one that does not resolve is a skipped row, not a silent NULL.
    ``email_normalized`` is set explicitly because ``bulk_create`` skips the
    ``save()`` that would otherwise compute it -- and would also re-point a
    registration with no cohort at its campaign's current one, inventing a
    cohort choice the export did not record.
    """

    email = _text(row["email"])
    keys = set(row.keys())
    extra: dict[str, Any] = {}
    for col, attr in (
        ("ukraine_region", "ukraine_region"),
        ("years_experience", "years_experience"),
        ("experience", "experience"),
        ("linkedin_url", "linkedin_url"),
        ("github_url", "github_url"),
        ("status", "status"),
        ("source", "source"),
        ("referred_by", "referred_by"),
    ):
        if col in keys:
            extra[attr] = _text(row[col])
    if "why_join" in keys:
        extra["motivation"] = _text(row["why_join"])
    elif "motivation" in keys:
        extra["motivation"] = _text(row["motivation"])
    for col, attr in (
        ("accepted_nebius_sharing", "accepted_nebius_sharing"),
        ("email_confirmed", "email_confirmed"),
        ("prereq_python", "prereq_python"),
        ("prereq_docker", "prereq_docker"),
        ("prereq_cli", "prereq_cli"),
    ):
        if col in keys:
            extra[attr] = bool(row[col])
    if "prereq_http" in keys:
        extra["prereq_http_apis"] = bool(row["prereq_http"])
    elif "prereq_http_apis" in keys:
        extra["prereq_http_apis"] = bool(row["prereq_http_apis"])
    for col, attr in (
        ("email_confirmation_confirmed_at", "email_confirmation_confirmed_at"),
        ("auto_approved_at", "auto_approved_at"),
    ):
        if col in keys and row[col] is not None:
            extra[attr] = _moment(row[col])

    return CourseRegistration(
        campaign_id=resolution.campaign(row["campaign_id"]),
        course_id=None if row["course_id"] is None else resolution.cohort(row["course_id"]),
        user_id=None if row["user_id"] is None else resolution.user(row["user_id"]),
        email=email,
        email_normalized=email.strip().lower(),
        name=_text(row["name"]),
        company_name=_text(row["company_name"]),
        country=_text(row["country"]),
        region=_text(row["region"]),
        role=_text(row["role"]),
        comment=_text(row["comment"]),
        accepted_newsletter=bool(row["accepted_newsletter"]),
        created_at=_moment(row["created_at"]),
        updated_at=_moment(row["updated_at"]),
        **extra,
    )


def _course_registration_key(instance: CourseRegistration) -> dict[str, Any]:
    return {
        "email_normalized": instance.email_normalized,
        "campaign_id": instance.campaign_id,
    }


def _enrollment(row: Any, resolution: Resolution) -> Enrollment:
    """A CMP enrollment, certificate URL included.

    There is no certificate table in the export: 2,636 certificates exist only
    as ``courses_enrollment.certificate_url``, so dropping that column would
    silently destroy them.

    ``bonus_points`` is CMP's accrued referral score. CMP already counts it in
    ``total_score``; keeping it separately lets a later native leaderboard
    recomputation add it back instead of dropping it.
    """

    return Enrollment(
        student_id=resolution.user(row["student_id"]),
        course_id=resolution.cohort(row["course_id"]),
        enrollment_date=_moment(row["enrollment_date"]),
        display_name=_text(row["display_name"]),
        display_on_leaderboard=bool(row["display_on_leaderboard"]),
        display_public_profile=bool(row["display_public_profile"]),
        position_on_leaderboard=row["position_on_leaderboard"],
        certificate_name=row["certificate_name"],
        total_score=int(row["total_score"] or 0),
        bonus_points=int(row["bonus_points"] or 0) if "bonus_points" in row.keys() else 0,
        certificate_url=row["certificate_url"],
        disable_learning_in_public=bool(row["disable_learning_in_public"]),
    )


def _enrollment_key(instance: Enrollment) -> dict[str, Any]:
    return {"student_id": instance.student_id, "course_id": instance.course_id}


def _submission(row: Any, resolution: Resolution) -> Submission:
    """A homework submission, with the scores CMP awarded it.

    ``student`` and ``enrollment`` both come from the export and agree there on
    every one of its rows; both are copied rather than one derived from the
    other, so a future export that disagrees is visible instead of quietly
    rewritten.
    """

    return Submission(
        homework_id=resolution.homework_row(row["homework_id"]),
        student_id=resolution.user(row["student_id"]),
        enrollment_id=resolution.enrollment(row["enrollment_id"]),
        homework_link=row["homework_link"],
        learning_in_public_links=_json_list(row["learning_in_public_links"]),
        time_spent_lectures=row["time_spent_lectures"],
        time_spent_homework=row["time_spent_homework"],
        problems_comments=_text(row["problems_comments"]),
        faq_contribution=_text(row["faq_contribution"]),
        faq_contribution_url=row["faq_contribution_url"],
        submitted_at=_moment(row["submitted_at"]),
        questions_score=int(row["questions_score"] or 0),
        faq_score=int(row["faq_score"] or 0),
        learning_in_public_score=int(row["learning_in_public_score"] or 0),
        total_score=int(row["total_score"] or 0),
    )


def _submission_key(instance: Submission) -> dict[str, Any]:
    return {"enrollment_id": instance.enrollment_id, "homework_id": instance.homework_id}


def _answer(row: Any, resolution: Resolution) -> Answer:
    return Answer(
        submission_id=resolution.submission(row["submission_id"]),
        question_id=resolution.question(row["question_id"]),
        answer_text=row["answer_text"],
        is_correct=bool(row["is_correct"]),
    )


def _answer_key(instance: Answer) -> dict[str, Any]:
    return {"submission_id": instance.submission_id, "question_id": instance.question_id}


def _project_submission(row: Any, resolution: Resolution) -> ProjectSubmission:
    """A project submission and every score already computed for it.

    The peer-review scores are copied rather than recomputed: they are the
    outcome of reviews that happened, and the leaderboard the export shipped was
    built from these numbers.  Only the derived *statistics* tables are left to
    be recalculated -- see the runbook's step 4, transform 3.
    """

    return ProjectSubmission(
        project_id=resolution.project(row["project_id"]),
        student_id=resolution.user(row["student_id"]),
        enrollment_id=resolution.enrollment(row["enrollment_id"]),
        github_link=_text(row["github_link"]),
        commit_id=_text(row["commit_id"]),
        learning_in_public_links=_json_list(row["learning_in_public_links"]),
        faq_contribution=_text(row["faq_contribution"]),
        faq_contribution_url=row["faq_contribution_url"],
        time_spent=row["time_spent"],
        problems_comments=_text(row["problems_comments"]),
        submitted_at=_moment(row["submitted_at"]),
        project_score=int(row["project_score"] or 0),
        project_faq_score=int(row["project_faq_score"] or 0),
        project_learning_in_public_score=int(row["project_learning_in_public_score"] or 0),
        peer_review_score=int(row["peer_review_score"] or 0),
        peer_review_learning_in_public_score=int(row["peer_review_learning_in_public_score"] or 0),
        total_score=int(row["total_score"] or 0),
        reviewed_enough_peers=bool(row["reviewed_enough_peers"]),
        passed=bool(row["passed"]),
        volunteer_review_only=bool(row["volunteer_review_only"]),
    )


def _project_submission_key(instance: ProjectSubmission) -> dict[str, Any]:
    return {"enrollment_id": instance.enrollment_id, "project_id": instance.project_id}


def _peer_review(row: Any, resolution: Resolution) -> PeerReview:
    """One learner's review of another's project.

    Both ends are project *submissions*, not accounts: the reviewer is
    identified by the submission that earned them the right to review.
    """

    return PeerReview(
        submission_under_evaluation_id=resolution.project_submission(
            row["submission_under_evaluation_id"]
        ),
        reviewer_id=resolution.project_submission(row["reviewer_id"]),
        note_to_peer=_text(row["note_to_peer"]),
        learning_in_public_links=_json_list(row["learning_in_public_links"]),
        time_spent_reviewing=row["time_spent_reviewing"],
        problems_comments=_text(row["problems_comments"]),
        optional=bool(row["optional"]),
        submitted_at=_moment(row["submitted_at"]),
        state=_text(row["state"]),
    )


def _peer_review_key(instance: PeerReview) -> dict[str, Any]:
    return {
        "reviewer_id": instance.reviewer_id,
        "submission_under_evaluation_id": instance.submission_under_evaluation_id,
    }


def _criteria_response(row: Any, resolution: Resolution) -> CriteriaResponse:
    """One answer a reviewer gave to one rubric criterion.

    ``answer`` is stored exactly as CMP holds it -- a comma-separated list of
    1-based option indices that ``CriteriaResponse.get_scores`` reads against
    the criterion's own options.  Which is why a response may only ever attach
    to the criterion it was actually answered against.
    """

    return CriteriaResponse(
        review_id=resolution.peer_review(row["review_id"]),
        criteria_id=resolution.criterion(row["criteria_id"]),
        answer=row["answer"],
    )


def _criteria_response_key(instance: CriteriaResponse) -> dict[str, Any]:
    return {"review_id": instance.review_id, "criteria_id": instance.criteria_id}


def _project_evaluation_score(row: Any, resolution: Resolution) -> ProjectEvaluationScore:
    return ProjectEvaluationScore(
        submission_id=resolution.project_submission(row["submission_id"]),
        review_criteria_id=resolution.criterion(row["review_criteria_id"]),
        score=int(row["score"] or 0),
    )


def _project_evaluation_score_key(instance: ProjectEvaluationScore) -> dict[str, Any]:
    return {
        "submission_id": instance.submission_id,
        "review_criteria_id": instance.review_criteria_id,
    }


def _user_wrapped_statistics(row: Any, resolution: Resolution) -> UserWrappedStatistics:
    """One learner's Wrapped page, with its per-course rows re-pointed.

    Each entry in ``courses`` carries the enrollment id its leaderboard link is
    built from, and those ids are CMP's.  Left alone they would address whatever
    enrollment happens to hold that number here -- a link from one learner's
    Wrapped page to a stranger's score breakdown.  An entry whose enrollment did
    not import loses the id instead, and ``wrapped_context`` then renders the
    course without a breakdown link.
    """

    courses = _json_list(row["courses"]) or []
    repointed = []
    for entry in courses:
        if not isinstance(entry, dict) or "enrollment_id" not in entry:
            repointed.append(entry)
            continue
        enrollment_id = resolution.enrollment_if_known(entry["enrollment_id"])
        moved = {name: value for name, value in entry.items() if name != "enrollment_id"}
        if enrollment_id is not None:
            moved["enrollment_id"] = enrollment_id
        repointed.append(moved)

    return UserWrappedStatistics(
        wrapped_id=resolution.wrapped_year(row["wrapped_id"]),
        user_id=resolution.user(row["user_id"]),
        total_points=int(row["total_points"] or 0),
        total_hours=float(row["total_hours"] or 0),
        homework_count=int(row["homework_count"] or 0),
        project_count=int(row["project_count"] or 0),
        peer_reviews_given=int(row["peer_reviews_given"] or 0),
        learning_in_public_count=int(row["learning_in_public_count"] or 0),
        faq_contributions_count=int(row["faq_contributions_count"] or 0),
        certificates_earned=int(row["certificates_earned"] or 0),
        courses=repointed,
        rank=row["rank"],
        display_name=_text(row["display_name"]),
        calculated_at=_moment(row["calculated_at"]),
    )


def _user_wrapped_statistics_key(instance: UserWrappedStatistics) -> dict[str, Any]:
    return {"user_id": instance.user_id, "wrapped_id": instance.wrapped_id}


@dataclass(frozen=True, slots=True)
class TablePlan:
    """How one source table becomes target rows.

    ``build`` raises :class:`_Unresolved` rather than inventing a parent.

    ``natural_key`` returns the lookup that identifies a target row uniquely, for
    the tables that have one.  It does two jobs: a replay that lost its claims
    attaches to the row already there instead of refusing on a unique
    constraint, and two source rows that resolve to the same target row inside
    one batch collapse onto it rather than colliding.  The second is not
    hypothetical -- ``import_cmp_learners`` folds two CMP accounts onto one
    target account whenever another importer wrote it first, and their two CMP
    enrollments in one cohort are then the same person's single enrollment.  A
    table with no natural key leaves this ``None``.

    Its **first** key is the selective one, and the batch's existing rows are
    found through a single ``__in`` on it -- one query per batch rather than one
    per row, which is what keeps a 218,577-row table a few hundred queries.

    ``stamps`` names the columns Django would overwrite with the import's own
    clock and this importer restores from the export afterwards.
    """

    table: str
    model: type[models.Model]
    build: Callable[[Any, Resolution], Any]
    natural_key: Callable[[Any], dict[str, Any]] | None = None
    stamps: tuple[str, ...] = ()


TABLE_PLANS: tuple[TablePlan, ...] = (
    TablePlan(
        table="courses_courseregistration",
        model=CourseRegistration,
        build=_course_registration,
        natural_key=_course_registration_key,
        stamps=("created_at", "updated_at"),
    ),
    TablePlan(
        table="courses_enrollment",
        model=Enrollment,
        build=_enrollment,
        natural_key=_enrollment_key,
        stamps=("enrollment_date",),
    ),
    TablePlan(
        table="courses_submission",
        model=Submission,
        build=_submission,
        natural_key=_submission_key,
    ),
    TablePlan(
        table="courses_answer",
        model=Answer,
        build=_answer,
        natural_key=_answer_key,
    ),
    TablePlan(
        table="courses_projectsubmission",
        model=ProjectSubmission,
        build=_project_submission,
        natural_key=_project_submission_key,
    ),
    TablePlan(
        table="courses_peerreview",
        model=PeerReview,
        build=_peer_review,
        natural_key=_peer_review_key,
    ),
    TablePlan(
        table="courses_criteriaresponse",
        model=CriteriaResponse,
        build=_criteria_response,
        natural_key=_criteria_response_key,
    ),
    TablePlan(
        table="courses_projectevaluationscore",
        model=ProjectEvaluationScore,
        build=_project_evaluation_score,
        natural_key=_project_evaluation_score_key,
    ),
    TablePlan(
        table="courses_userwrappedstatistics",
        model=UserWrappedStatistics,
        build=_user_wrapped_statistics,
        natural_key=_user_wrapped_statistics_key,
        stamps=("calculated_at",),
    ),
)


@dataclass(frozen=True, slots=True)
class TableReport:
    table: str
    source_total: int
    created: int
    attached: int
    skipped: int
    unresolved: Mapping[str, int]
    last_source_id: int
    completed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "table": self.table,
            "source_total": self.source_total,
            "created": self.created,
            "attached": self.attached,
            "skipped": self.skipped,
            # Counts only. A source value here would be a learner's answer.
            "unresolved": {name: count for name, count in sorted(self.unresolved.items()) if count},
            "unresolved_total": sum(self.unresolved.values()),
            "completed": self.completed,
        }


@dataclass(frozen=True, slots=True)
class HistoryImportResult:
    tables: tuple[TableReport, ...]

    def summary(self) -> dict[str, Any]:
        return {
            "tables": [report.as_dict() for report in self.tables],
            "created_total": sum(report.created for report in self.tables),
            "attached_total": sum(report.attached for report in self.tables),
            "skipped_total": sum(report.skipped for report in self.tables),
            "unresolved_total": sum(sum(report.unresolved.values()) for report in self.tables),
            "applied": True,
        }


def _save_progress(progress: CmpHistoryImportProgress) -> None:
    progress.save(
        update_fields=[
            "last_source_id",
            "rows_created",
            "rows_attached",
            "rows_skipped",
            "unresolved",
            "completed",
            "updated_at",
        ]
    )


def _report(progress: CmpHistoryImportProgress, source_total: int) -> TableReport:
    return TableReport(
        table=progress.table,
        source_total=source_total,
        created=progress.rows_created,
        attached=progress.rows_attached,
        skipped=progress.rows_skipped,
        unresolved=dict(progress.unresolved),
        last_source_id=progress.last_source_id,
        completed=progress.completed,
    )


def _existing_rows(plan: TablePlan, lookups: list[dict[str, Any]]) -> dict[tuple, int]:
    """The target rows a batch's natural keys already match, in one query.

    The lookup's first field is the selective one, so ``field__in`` narrows the
    scan to this batch and the exact composite match is made in Python.  A query
    per row would be a quarter of a million round trips for the answer table
    alone.
    """

    if not lookups:
        return {}
    fields = list(lookups[0])
    prefilter = fields[0]
    wanted = {tuple(lookup[name] for name in fields) for lookup in lookups}
    found: dict[tuple, int] = {}
    rows = plan.model.objects.filter(
        **{f"{prefilter}__in": {lookup[prefilter] for lookup in lookups}}
    ).values_list(*fields, "pk")
    for row in rows:
        key = tuple(row[:-1])
        if key in wanted:
            found[key] = int(row[-1])
    return found


def _reconcile_attached_enrollment_certificates(
    plan: TablePlan,
    attached: list[tuple[int, int, Any]],
) -> None:
    """Reconcile the one reviewed source-owned field on enrollment attachment.

    CMP has no certificate model: a non-empty enrollment ``certificate_url``
    is its authoritative issuance record. Natural-key attachment therefore
    updates an empty or stale target URL. A blank source never erases a target
    URL, and an equal value produces no write, keeping replay idempotent.
    """

    if plan.model is not Enrollment:
        return
    issued = {
        target_id: instance.certificate_url
        for _source_id, target_id, instance in attached
        if instance.certificate_url
    }
    if not issued:
        return
    targets = Enrollment.objects.in_bulk(issued)
    changed = []
    for target_id, source_url in issued.items():
        target = targets.get(target_id)
        if target is not None and target.certificate_url != source_url:
            target.certificate_url = source_url
            changed.append(target)
    if changed:
        Enrollment.objects.bulk_update(changed, ("certificate_url",))


def _reconcile_attached_enrollment_bonus_points(
    plan: TablePlan,
    attached: list[tuple[int, int, Any]],
) -> None:
    """Carry CMP's accrued referral points onto an enrollment the site already had.

    The target's ``total_score`` is the site's own score and may hold native
    work newer than the export, so it is never replaced by CMP's total and the
    leaderboard is never recomputed here: this runs in the enrollment stage,
    before any submission is imported, and a recomputation would zero every
    enrollment the same batch just created. Only the change in bonus points is
    added to the stored total; positions are left as they are. A replay changes
    nothing.
    """

    if plan.model is not Enrollment:
        return
    bonuses = {
        target_id: instance.bonus_points
        for _source_id, target_id, instance in attached
        if instance.bonus_points
    }
    if not bonuses:
        return
    targets = Enrollment.objects.in_bulk(bonuses)
    changed = []
    for target_id, source_bonus in bonuses.items():
        target = targets.get(target_id)
        if target is not None and target.bonus_points != source_bonus:
            target.total_score += source_bonus - target.bonus_points
            target.bonus_points = source_bonus
            changed.append(target)
    if changed:
        Enrollment.objects.bulk_update(changed, ("bonus_points", "total_score"))


def _restore_stamps(plan: TablePlan, created: Iterable[Any], stamps: list[dict[str, Any]]) -> None:
    """Put the export's own timestamps back on rows Django just clock-stamped.

    ``auto_now_add`` and ``auto_now`` columns are written during the insert, so
    the historical value has to be reapplied.  ``QuerySet.update`` with
    ``Case``/``When`` bypasses ``pre_save`` (which is what overwrote them) while
    updating chunks in a single SQL statement instead of one query per row.
    """

    if not plan.stamps:
        return
    pairs = list(zip(created, stamps, strict=True))
    if not pairs:
        return
    chunk_size = 500
    for start in range(0, len(pairs), chunk_size):
        chunk = pairs[start : start + chunk_size]
        pks = [instance.pk for instance, _values in chunk]
        updates: dict[str, Any] = {}
        for field_name in plan.stamps:
            whens = [
                models.When(pk=instance.pk, then=models.Value(values[field_name]))
                for instance, values in chunk
                if values[field_name] is not None
            ]
            if whens:
                updates[field_name] = models.Case(
                    *whens,
                    default=models.F(field_name),
                    output_field=plan.model._meta.get_field(field_name),
                )
        if updates:
            plan.model.objects.filter(pk__in=pks).update(**updates)


def _import_table(
    connection: sqlite3.Connection,
    plan: TablePlan,
    *,
    batch_size: int,
    claims: CmpHistoryClaims,
    resolution: Resolution,
) -> TableReport:
    source_total = _count(connection, plan.table)
    progress = _get_progress(plan.table, progress_model=CmpHistoryImportProgress)
    claimed = claims.table(plan.table)
    while not progress.completed:
        rows = _rows(
            connection,
            plan.table,
            f"select * from {plan.table} where id > ? order by id limit ?",  # noqa: S608
            (progress.last_source_id, batch_size),
        )
        if not rows:
            progress.completed = True
            _save_progress(progress)
            break
        pending: list[tuple[int, Any]] = []
        stamps: list[dict[str, Any]] = []
        # Source rows that resolved onto a target row this import is not
        # creating: one already in the database, or one earlier in this batch.
        attached_to_row: list[tuple[int, int, Any]] = []
        attached_to_pending: list[tuple[int, int]] = []
        pending_by_key: dict[tuple, int] = {}
        skipped = 0
        unresolved: Counter[str] = Counter()
        with transaction.atomic():
            candidates: list[tuple[int, Any, dict[str, Any] | None]] = []
            for row in rows:
                source_id = int(row["id"])
                if source_id in claimed:
                    skipped += 1
                    continue
                try:
                    instance = plan.build(row, resolution)
                except _Unresolved as gap:
                    unresolved[gap.bucket] += 1
                    continue
                lookup = plan.natural_key(instance) if plan.natural_key is not None else None
                candidates.append((source_id, instance, lookup))
            existing = _existing_rows(
                plan, [lookup for _, _, lookup in candidates if lookup is not None]
            )
            for source_id, instance, lookup in candidates:
                if lookup is not None:
                    key = tuple(lookup.values())
                    already = existing.get(key)
                    if already is not None:
                        attached_to_row.append((source_id, already, instance))
                        continue
                    if key in pending_by_key:
                        pending_index = pending_by_key[key]
                        if plan.model is Enrollment and instance.certificate_url:
                            pending[pending_index][1].certificate_url = instance.certificate_url
                        attached_to_pending.append((source_id, pending_index))
                        continue
                    pending_by_key[key] = len(pending)
                stamps.append({name: getattr(instance, name) for name in plan.stamps})
                pending.append((source_id, instance))
            created = plan.model.objects.bulk_create([instance for _, instance in pending])
            _restore_stamps(plan, created, stamps)
            _reconcile_attached_enrollment_certificates(plan, attached_to_row)
            _reconcile_attached_enrollment_bonus_points(plan, attached_to_row)
            progress.last_source_id = int(rows[-1]["id"])
            progress.rows_created += len(created)
            progress.rows_attached += len(attached_to_row) + len(attached_to_pending)
            progress.rows_skipped += skipped
            progress.unresolved = dict(Counter(progress.unresolved) + unresolved)
            # The claims are written inside this same transaction: a claim,
            # the row it maps and the watermark commit or roll back as one,
            # so no separate file can fall behind a commit (audit REL-04).
            new_claims: list[tuple[int, int]] = []
            for (source_id, _unsaved), instance in zip(pending, created, strict=True):
                new_claims.append((source_id, int(instance.pk)))
            for source_id, index in attached_to_pending:
                new_claims.append((source_id, int(created[index].pk)))
            for source_id, target_id, _instance in attached_to_row:
                new_claims.append((source_id, target_id))
            claims.record_many(plan.table, new_claims)
            _save_progress(progress)
    return _report(progress, source_total)


def _existing_user_claims(user_claims: Mapping[int, int]) -> dict[int, int]:
    """Keep only claimed target pks that exist in this database.

    A user-claims mapping is trusted for the account rows the learner-account
    importer actually wrote here and nowhere else: a claimed pk with no
    ``User`` row -- a mapping carried from another database, or a
    forged one -- resolves as an ordinary unresolved parent instead of
    inventing a foreign key (audit REL-03).
    """

    target_ids = set(user_claims.values())
    existing = set(User.objects.filter(pk__in=target_ids).values_list("pk", flat=True))
    return {
        source_id: target_id
        for source_id, target_id in user_claims.items()
        if target_id in existing
    }


def import_cmp_learner_history(
    source: Path,
    *,
    user_claims: Mapping[int, int],
    batch_size: int = DEFAULT_BATCH_SIZE,
    tables: Iterable[str] | None = None,
    family_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    cohort_slug_overrides: Mapping[str, str] = MappingProxyType({}),
    rescan_source: bool = False,
) -> HistoryImportResult:
    """Import the CMP export's learner history. Safe to kill and re-run.

    The run is bound to this exact export before the first write; a source
    file that differs from the one the recorded claims and watermarks were
    built from is refused (``run-bound-to-different-source``) unless
    ``rescan_source=True`` is explicitly passed to rebind to a newer or fuller
    CMP export and rescan selected tables from source id 0 while preserving all
    existing claims and business rows.  ``user_claims``
    maps a CMP account id to the ``User`` pk the learner-account
    importer recorded for it in this same database.  ``family_slug_overrides``
    is the same reviewed correction ``import_cmp_content`` takes, for a cohort
    whose CMP edition slug names a family that was since renamed locally --
    see ``_cohort_map``.
    """

    _assert_forbidden_tables_untouched(
        READ_TABLES,
        FORBIDDEN_TABLES,
        error_cls=CmpHistoryImportError,
    )
    wanted = set(tables) if tables is not None else set(TABLE_ORDER)
    unknown = wanted - LEARNER_TABLES
    if unknown:
        _refuse("table-not-in-this-import")
    with transaction.atomic():
        _open_run_binding(
            source,
            binding_model=CmpHistoryImportBinding,
            binding_kind=BINDING_KIND,
            schema_version=SCHEMA_VERSION,
            importer_version=IMPORTER_VERSION,
            error_cls=CmpHistoryImportError,
            rescan_source=rescan_source,
        )
        if rescan_source:
            CmpHistoryImportProgress.objects.filter(table__in=wanted).update(
                last_source_id=0,
                completed=False,
            )
    claims = CmpHistoryClaims.load()
    user_claims = _existing_user_claims(user_claims)
    with _suppress_outbound_notifications():
        connection = _readonly(source, error_cls=CmpHistoryImportError)
        try:
            if "courses_userwrappedstatistics" in wanted:
                with transaction.atomic():
                    _ensure_wrapped_years(connection)
            resolution = _build_resolution(
                connection,
                users=user_claims,
                claims=claims,
                family_slug_overrides=family_slug_overrides,
                cohort_slug_overrides=cohort_slug_overrides,
            )
            reports = [
                _import_table(
                    connection,
                    plan,
                    batch_size=batch_size,
                    claims=claims,
                    resolution=resolution,
                )
                for plan in TABLE_PLANS
                if plan.table in wanted
            ]
        finally:
            connection.close()
    return HistoryImportResult(tables=tuple(reports))


def dry_run_counts(source: Path) -> dict[str, Any]:
    """Report source and already-claimed counts. Writes nothing."""

    _assert_forbidden_tables_untouched(
        READ_TABLES,
        FORBIDDEN_TABLES,
        error_cls=CmpHistoryImportError,
    )
    claims = CmpHistoryClaims.load()
    connection = _readonly(source, error_cls=CmpHistoryImportError)
    try:
        rows = {table: _count(connection, table) for table in TABLE_ORDER}
    finally:
        connection.close()
    already = claims.counts()
    return {
        "tables": [
            {"table": table, "source_total": rows[table], "already_claimed": already[table]}
            for table in TABLE_ORDER
        ],
        "source_total": sum(rows.values()),
        "applied": False,
    }


def progress_status() -> dict[str, Any]:
    """Report accumulated progress without touching the source export."""

    stored = {row.table: row for row in CmpHistoryImportProgress.objects.all()}
    claims = CmpHistoryClaims.load()
    return {
        "progress": [
            {
                "table": table,
                "last_source_id": stored[table].last_source_id,
                "created": stored[table].rows_created,
                "attached": stored[table].rows_attached,
                "skipped": stored[table].rows_skipped,
                "unresolved": {
                    name: count for name, count in sorted(stored[table].unresolved.items()) if count
                },
                "completed": stored[table].completed,
                "updated_at": stored[table].updated_at.isoformat(),
                "claims_recorded": claims.counts()[table],
            }
            for table in TABLE_ORDER
            if table in stored
        ],
        "not_started": [table for table in TABLE_ORDER if table not in stored],
    }
