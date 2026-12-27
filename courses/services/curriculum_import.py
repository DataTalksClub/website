"""Transactional projection of parsed course-repository curriculum sources."""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from community_base.coursework.models import ReviewCriteriaSet
from community_base.curriculum.md_links import MODULE_OVERVIEW_SENTINEL, rewrite_md_links
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import IntegrityError, transaction
from django.db.models import F, Max
from django.utils import timezone

from courses.lesson_file_links import Locate, rewrite_lesson_file_links
from courses.models import (
    AnswerTypes,
    Cohort,
    CohortSharedModule,
    Course,
    CourseCurriculumImportRun,
    CurriculumFlowItem,
    CurriculumFormat,
    CurriculumSource,
    DeliveryMode,
    Homework,
    HomeworkState,
    Module,
    Project,
    Question,
    QuestionTypes,
    SharedCurriculum,
    SharedCurriculumAsset,
    SharedLesson,
    SharedModule,
    Submission,
    Unit,
)
from courses.models.curriculum_import import (
    REPOSITORY_BRANCH_PATTERN,
    REPOSITORY_COMPONENT_PATTERN,
    SHA1_PATTERN,
    SHA256_PATTERN,
    SOURCE_CONTENT_ID_PATTERN,
    SOURCE_STABLE_ID_PATTERN,
    SOURCE_VERSION_PATTERN,
    validate_source_path,
)
from courses.models.project import CourseReviewCriteriaSet, PeerReview
from courses.registration import render_markdown
from courses.services.curriculum_source import (
    CohortSource,
    CourseRepositorySource,
    HomeworkQuestionSource,
    HomeworkSource,
    ModuleFlowSource,
    ModuleSource,
    ProjectFlowSource,
    UnitSource,
)
from courses.services.launch_validation import serialize_rows
from courses.services.project_criteria_sets import (
    create_course_review_criteria_set,
    scoring_options,
)

logger = logging.getLogger(__name__)

_QUESTION_TYPES = {
    "multiple_choice": QuestionTypes.MULTIPLE_CHOICE.value,
    "checkboxes": QuestionTypes.CHECKBOXES.value,
    "free_form": QuestionTypes.FREE_FORM.value,
    "free_form_long": QuestionTypes.FREE_FORM_LONG.value,
}
_ANSWER_TYPES = {
    None: None,
    "any": AnswerTypes.ANY.value,
    "float": AnswerTypes.ANY.value,
    "integer": AnswerTypes.ANY.value,
    "exact_string": AnswerTypes.EXACT_STRING.value,
    "contains_string": AnswerTypes.CONTAINS_STRING.value,
}
_HOMEWORK_STATES = {
    "closed": HomeworkState.CLOSED.value,
    "open": HomeworkState.OPEN.value,
    "scored": HomeworkState.SCORED.value,
}

# ai-dev-tools-zoomcamp's own course.yaml declares its family slug as
# "ai-dev-tools-zoomcamp" (matching its own repository name), and that is
# also the site's canonical family slug -- the owner briefly ruled the site
# should drop the "-zoomcamp" suffix, then reversed that call (zoomcamp is
# treated as a trademark and as an SEO signal worth keeping), so the slug is
# back to matching the raw course.yaml value with no correction needed. Every
# other course family's course.yaml slug already matches the site's canonical
# family slug too, so this map is currently empty. Keep it (rather than
# deleting it) as the reviewed place a future one-off family-slug correction
# would go, the same way it briefly held the ai-dev-tools-zoomcamp entry.
FAMILY_SLUG_OVERRIDES: dict[str, str] = {}

# A course-scoped correction, narrowly for one family: ai-dev-tools-zoomcamp's
# schema-2 module directories are numbered ("01-ai-native-workflow",
# "02-development", ...), and the parser
# (content_sync/course_repository_v2.py's ``_parse_module``) uses the whole
# directory name as the module's source slug. The owner asked for the numeric
# prefix stripped from the *published* module slug for this family only, so a
# module page reads /courses/ai-dev-tools-zoomcamp/ai-native-workflow instead
# of /courses/ai-dev-tools-zoomcamp/01-ai-native-workflow -- every other
# schema-2 course keeps its numeric prefix. Deliberately independent of
# FAMILY_SLUG_OVERRIDES (which is currently empty): this set is scoped by the
# raw course.yaml slug, not by any family-slug remapping, so it must not be
# derived from FAMILY_SLUG_OVERRIDES's keys -- doing so would silently drop
# this family (and the fix it carries) whenever FAMILY_SLUG_OVERRIDES has no
# entry for it. This never interacts with the ``module_slug_path_mismatch``
# guard: that guard runs inside the parser, purely against the raw directory
# name and module.yaml's own ``slug:`` field, before either ever reaches this
# importer.
MODULE_SLUG_PREFIX_STRIP_FAMILIES: frozenset[str] = frozenset({"ai-dev-tools-zoomcamp"})
_MODULE_SLUG_NUMERIC_PREFIX = re.compile(r"^[0-9]{2,}-")

_ASSET_CONTENT_TYPES = {
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".flac": "audio/flac",
    ".aac": "audio/aac",
    ".mp4": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ipynb": "application/x-ipynb+json",
    ".py": "text/x-python",
}


def _asset_content_type(filename: str) -> str:
    suffix = PurePosixPath(filename).suffix.lower()
    return _ASSET_CONTENT_TYPES.get(suffix, "application/octet-stream")


_README_LINK = re.compile(r"(!?)\[([^\]]*)\]\(([^)\s]+)((?:\s+\"[^\"]*\")?)\)")
_GITHUB_BLOB = re.compile(r"^https://github\.com/([^/]+/[^/]+)/blob/(.+)$")


def _absolute_readme_links(markdown: str, *, resolve) -> str:
    """Rewrite every Markdown link/image target through ``resolve``.

    Images that resolve to a GitHub file page become raw file URLs so they
    still display.  Targets ``resolve`` leaves unchanged stay as written.
    """

    if not markdown:
        return markdown

    def replace(match: re.Match[str]) -> str:
        bang, text, target, title = match.groups()
        url = resolve(target)
        if bang:
            blob = _GITHUB_BLOB.match(url)
            if blob:
                url = f"https://raw.githubusercontent.com/{blob.group(1)}/{blob.group(2)}"
        return f"{bang}[{text}]({url}{title})"

    return _README_LINK.sub(replace, markdown)


_HTML_MEDIA_TAG_RE = re.compile(
    r"<(?:img|audio|video|source)\b[^>]*>",
    re.IGNORECASE,
)
_HTML_MEDIA_ATTR_RE = re.compile(
    r"""(?P<prefix>\b(?:src|poster)\s*=\s*)(?P<quote>["'])(?P<value>[^"']+)(?P=quote)""",
    re.IGNORECASE,
)


def _rewrite_image_references(markdown: str, asset_paths: Mapping[str, str]) -> str:
    """Point relative Markdown and HTML media references at their managed public paths."""

    pattern = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)\)")

    def replace(match: re.Match[str]) -> str:
        alt, target = match.group(1), match.group(2)
        public = asset_paths.get(target)
        if public is None:
            return match.group(0)
        return f"![{alt}]({public})"

    def replace_html_tag(tag_match: re.Match[str]) -> str:
        def replace_attr(attr_match: re.Match[str]) -> str:
            target = attr_match.group("value").strip()
            public = asset_paths.get(target)
            if public is None:
                return attr_match.group(0)
            q = attr_match.group("quote")
            return f"{attr_match.group('prefix')}{q}{public}{q}"

        return _HTML_MEDIA_ATTR_RE.sub(replace_attr, tag_match.group(0))

    rewritten = pattern.sub(replace, markdown)
    return _HTML_MEDIA_TAG_RE.sub(replace_html_tag, rewritten)


# Every shape ``derived_cohort_description`` has written: the current wording
# and the earlier one still stored by imports that ran before it changed.
# Matched by shape, never against the family's present title, so a title
# edited after the import does not make the stored placeholder look authored.
# ``(?s)`` lets a title that contains a line break match, ``\.?`` one that ends
# in a period.  The title holds no sentence end otherwise, so an author's
# sentence that merely begins like the placeholder is not taken for it.
_DERIVED_TITLE = r"(?:[^.]|\.(?!\s))+"
_DERIVED_COHORT_DESCRIPTION = re.compile(
    rf"(?s)(?:"
    rf"{_DERIVED_TITLE}\.? \S+ cohort\."
    rf"|{_DERIVED_TITLE}\.? self-paced edition\."
    rf"|The \S+ live delivery of {_DERIVED_TITLE}\.?\."
    rf"|The self-paced delivery of {_DERIVED_TITLE}\.?\."
    rf")"
)


def derived_cohort_description(*, course_title: str, identifier: str, self_paced: bool) -> str:
    """Return the placeholder ``Cohort.description`` of a schema-2 cohort.

    A schema-2 manifest no longer states a cohort description while
    ``Cohort.description`` is still required, so the importer stores this
    neutral text.  ``is_derived_cohort_description`` tells it apart from copy
    an author wrote.
    """

    if self_paced:
        return f"{course_title} self-paced edition."
    return f"{course_title} {identifier} cohort."


def is_derived_cohort_description(text: str) -> bool:
    """Return whether ``text`` is a description ``derived_cohort_description`` wrote."""

    return _DERIVED_COHORT_DESCRIPTION.fullmatch(text) is not None


@dataclass(frozen=True, slots=True)
class CurriculumImportDiagnostic:
    """One bounded diagnostic safe to persist and return to a caller."""

    code: str
    source_path: str = "."
    pointer: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code[:128],
            "source_path": (self.source_path or ".")[:512],
            "pointer": self.pointer[:512],
        }


class CurriculumImportError(RuntimeError):
    """A source-safe import rejection that never reflects source values."""

    def __init__(
        self,
        code: str,
        *,
        source_path: str = ".",
        pointer: str = "",
    ) -> None:
        self.code = code[:128]
        self.diagnostics = (
            CurriculumImportDiagnostic(
                code=self.code,
                source_path=source_path,
                pointer=pointer,
            ),
        )
        super().__init__(self.code)


@dataclass(frozen=True, slots=True)
class CurriculumImportCommand:
    """Validated source identity and immutable parser output for one import."""

    source: CourseRepositorySource
    source_uuid: UUID
    source_stable_id: str
    repository_owner: str
    repository_name: str
    repository_branch: str
    commit_sha: str
    source_checksums: Mapping[str, str] | None = None
    manifest_checksum: str | None = None
    preserve_existing_records: bool = False
    # Schema-2 imports carry the raw snapshot so current relative assets are
    # validated and stored into managed storage from the same commit.  It is
    # import input only: nothing on a request path ever reads it.
    snapshot: Mapping[str, bytes] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.source, CourseRepositorySource):
            raise CurriculumImportError("invalid_source_graph")
        if not isinstance(self.source_uuid, UUID):
            raise CurriculumImportError("invalid_source_uuid")
        if type(self.preserve_existing_records) is not bool:
            raise CurriculumImportError("invalid_preservation_mode")
        if self.source.schema_version == 2 and not isinstance(self.snapshot, Mapping):
            raise CurriculumImportError("shared_import_requires_snapshot")
        validators = (
            (self.source_stable_id, SOURCE_STABLE_ID_PATTERN, "invalid_source_stable_id"),
            (self.repository_owner, REPOSITORY_COMPONENT_PATTERN, "invalid_repository_owner"),
            (self.repository_name, REPOSITORY_COMPONENT_PATTERN, "invalid_repository_name"),
            (self.repository_branch, REPOSITORY_BRANCH_PATTERN, "invalid_repository_branch"),
            (self.commit_sha, SHA1_PATTERN, "invalid_commit_sha"),
            (self.source.parser_version, SOURCE_VERSION_PATTERN, "invalid_parser_version"),
        )
        for value, pattern, code in validators:
            if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
                raise CurriculumImportError(code)
        if self.source.commit_sha is not None and self.source.commit_sha != self.commit_sha:
            raise CurriculumImportError("source_commit_mismatch")
        if self.manifest_checksum is not None and (
            not isinstance(self.manifest_checksum, str)
            or re.fullmatch(SHA256_PATTERN, self.manifest_checksum) is None
        ):
            raise CurriculumImportError("invalid_manifest_checksum")

        checksums = dict(self.source_checksums or {})
        for path, checksum in checksums.items():
            try:
                validate_source_path(path)
            except ValidationError as error:
                raise CurriculumImportError("invalid_source_checksum_path") from error
            if not isinstance(checksum, str) or re.fullmatch(SHA256_PATTERN, checksum) is None:
                raise CurriculumImportError(
                    "invalid_source_checksum",
                    source_path=path,
                )
        object.__setattr__(self, "source_checksums", MappingProxyType(checksums))


@dataclass(frozen=True, slots=True)
class CurriculumImportResult:
    """Objects and bounded evidence produced by an accepted import."""

    run: CourseCurriculumImportRun
    course: Course
    cohorts: tuple[Cohort, ...]
    counts: Mapping[str, int]
    replayed: bool


def _canonical_value(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {
            field.name: _canonical_value(getattr(value, field.name))
            for field in fields(value)
            if not (field.metadata.get("checksum_omit_none") and getattr(value, field.name) is None)
        }
    if isinstance(value, Mapping):
        return {
            str(key): _canonical_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (tuple, list)):
        return [_canonical_value(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise CurriculumImportError("unsupported_source_value")


def _checksum(value: object) -> str:
    encoded = json.dumps(
        _canonical_value(value),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _manifest_checksum(command: CurriculumImportCommand) -> str:
    return command.manifest_checksum or _checksum(command.source)


def _validate_model(instance: Any) -> None:
    instance.full_clean(validate_unique=False, validate_constraints=False)


#: Columns that name the commit an import read rather than what it read (or
#: the moment it ran).  A push that leaves a row's files alone changes only
#: these, and saving the row anyway bumped the anonymous page cache's
#: course families on every webhook (intake 78b03d11: 4 imports in an hour,
#: each re-saving the whole curriculum).
_COMMIT_SCOPED_FIELDS = frozenset(
    {"source_commit_sha", "archive_commit_sha", "archive_url", "updated_at"}
)


def _differs_from_stored(instance: Any) -> bool:
    """Whether saving ``instance`` would change a stored column other than its commit.

    A new row always differs.  Values are compared with the row as stored, so
    a type the database would normalise differently only errs towards saving.
    """

    if instance.pk is None or instance._state.adding:
        return True
    model = type(instance)
    fields = [
        field
        for field in model._meta.concrete_fields
        if not field.primary_key
        and field.attname not in _COMMIT_SCOPED_FIELDS
        and not getattr(field, "auto_now", False)
    ]
    stored = (
        model._base_manager.filter(pk=instance.pk)
        .values(*(field.attname for field in fields))
        .first()
    )
    if stored is None:
        return True
    return any(stored[field.attname] != getattr(instance, field.attname) for field in fields)


def _save_if_changed(instance: Any, **save_kwargs: Any) -> bool:
    """Save ``instance`` only when a column other than its commit changed."""

    if not _differs_from_stored(instance):
        return False
    instance.save(**save_kwargs)
    return True


def _update_or_create_if_changed(
    model: type[Any], *, defaults: Mapping[str, Any], **lookup: Any
) -> tuple[Any, bool]:
    """``update_or_create`` that leaves a row whose values already match alone."""

    instance = model._default_manager.filter(**lookup).first()
    if instance is None:
        return model._default_manager.create(**{**defaults, **lookup}), True
    for field, value in defaults.items():
        setattr(instance, field, value)
    _save_if_changed(instance)
    return instance, False


def _stage_if_reordered(queryset: Any, targets: Mapping[Any, int]) -> None:
    """Move ``queryset``'s positions out of the way only when the order changes.

    ``targets`` maps each incoming ``source_content_id`` to its new position.
    Staging every import re-wrote every row's position and so made each row
    look changed (``_save_if_changed``); an unchanged order needs no staging.
    """

    current = dict(queryset.values_list("source_content_id", "position"))
    wanted = set(targets.values())
    reordered = any(
        key in current and current[key] != position for key, position in targets.items()
    ) or any(position in wanted for key, position in current.items() if key not in targets)
    if not reordered:
        return
    offset = (
        (queryset.aggregate(maximum=Max("position"))["maximum"] or 0) + queryset.count() + 1_000
    )
    queryset.update(position=F("position") + offset)


def _note_update(model: type[Any], count: int) -> None:
    """A queryset update sends no ``post_save``: bump the page caches when rows changed.

    Lesson and module values live 24 h in the shared cache (intake fa3ac061),
    so a sync that only retires a lesson must still refresh them at once.
    The same retire changes what cached member homes embed (self-paced
    progress, resume targets), so the member structure token turns over too.
    """

    if count:
        from core.page_cache import note_model_write
        from core.ttl_cache import invalidate_ttl_caches_for_model
        from courses.services.member_home_cache import note_member_home_structure_write

        note_model_write(model)
        invalidate_ttl_caches_for_model(model)
        note_member_home_structure_write(model)


class _CurriculumImporter:
    def __init__(self, command: CurriculumImportCommand) -> None:
        self.command = command
        self.commit_sha = command.commit_sha
        self.checksums = command.source_checksums or {}
        self.counts = {
            "courses": 1,
            "cohorts": 0,
            "modules": 0,
            "units": 0,
            "homeworks": 0,
            "questions": 0,
            "flow_items": 0,
            "projects": 0,
            "shared_modules": 0,
            "shared_lessons": 0,
            "placements": 0,
            "archive_cohorts": 0,
            "criteria_sets": 0,
            "project_placements": 0,
            "project_placements_pending": 0,
        }

    def apply(self) -> tuple[Course, tuple[Cohort, ...], Mapping[str, int]]:
        self._validate_repository_identity()
        course = self._upsert_course()
        imported_cohorts: list[Cohort] = []
        if self.command.source.schema_version == 2:
            shared_curriculum = self._upsert_shared_curriculum(course)
            self._import_shared_modules(shared_curriculum)
            for source in self.command.source.cohorts:
                cohort = self._upsert_cohort(
                    course,
                    source,
                    shared_curriculum=shared_curriculum,
                )
                imported_cohorts.append(cohort)
                self.counts["cohorts"] += 1
                if source.curriculum == CurriculumSource.CURRENT:
                    self._import_shared_placements(shared_curriculum, cohort, source)
                    self._import_cohort_projects(shared_curriculum, cohort, source)
                else:
                    self._import_archive_cohort(cohort, source)
            self._apply_homework_summaries(course)
            return course, tuple(imported_cohorts), MappingProxyType(dict(self.counts))
        for source in self.command.source.cohorts:
            if source.is_implicit_legacy:
                continue
            cohort = self._upsert_cohort(course, source)
            imported_cohorts.append(cohort)
            self.counts["cohorts"] += 1
            if source.format == CurriculumFormat.MODULES:
                self._import_modules_cohort(cohort, source)
            else:
                self._validate_legacy_transition(cohort)
        self._apply_homework_summaries(course)
        return course, tuple(imported_cohorts), MappingProxyType(dict(self.counts))

    def _apply_homework_summaries(self, course: Course) -> None:
        """Reconcile repository-owned copy onto existing legacy syllabus rows."""

        for source in self.command.source.course.homework_summaries:
            _note_update(
                Homework,
                Homework.objects.filter(course__course=course, slug=source.slug)
                .exclude(description=source.summary)
                .update(description=source.summary),
            )

    def _provenance(self, source: object, path: str, content_id: str) -> dict[str, object]:
        if (
            not isinstance(content_id, str)
            or re.fullmatch(SOURCE_CONTENT_ID_PATTERN, content_id) is None
        ):
            raise CurriculumImportError(
                "invalid_source_content_id",
                source_path=path,
                pointer="/content_id",
            )
        return {
            "source_content_id": content_id,
            "source_path": path,
            "source_commit_sha": self.commit_sha,
            "source_checksum": self.checksums.get(path, _checksum(source)),
        }

    def _validate_repository_identity(self) -> None:
        parsed = urlsplit(self.command.source.course.repository_url)
        expected_path = f"/{self.command.repository_owner}/{self.command.repository_name}"
        actual_path = parsed.path.removesuffix(".git").rstrip("/")
        if (
            parsed.scheme not in {"http", "https"}
            or (parsed.hostname or "").casefold() != "github.com"
            or actual_path.casefold() != expected_path.casefold()
            or parsed.query
            or parsed.fragment
        ):
            raise CurriculumImportError(
                "repository_identity_mismatch",
                source_path=self.command.source.course.source_path,
                pointer="/repository_url",
            )

    def _upsert_course(self) -> Course:
        source = self.command.source.course
        # The course.yaml the repository publishes declares its own family
        # slug directly, matching its own repository name -- true for every
        # course family today, including ai-dev-tools-zoomcamp. See
        # FAMILY_SLUG_OVERRIDES above for the reviewed override mechanism
        # this falls back to when that isn't the case.
        family_slug = FAMILY_SLUG_OVERRIDES.get(source.slug, source.slug)
        source_id = source.content_id
        by_stable = Course.objects.filter(source_stable_id=self.command.source_stable_id).first()
        by_content = Course.objects.filter(source_content_id=source_id).first()
        if by_stable is not None and by_content is not None and by_stable.pk != by_content.pk:
            raise CurriculumImportError(
                "course_source_identity_conflict", source_path=source.source_path
            )
        course = by_stable or by_content
        if course is not None:
            if course.source_content_id not in {None, source_id}:
                raise CurriculumImportError(
                    "course_content_id_change", source_path=source.source_path
                )
            if course.source_stable_id not in {None, self.command.source_stable_id}:
                raise CurriculumImportError(
                    "course_source_ownership_conflict", source_path=source.source_path
                )
        else:
            slug_match = Course.objects.filter(slug=family_slug).first()
            if slug_match is not None and slug_match.source_content_id is not None:
                raise CurriculumImportError(
                    "course_slug_collision", source_path=source.source_path, pointer="/slug"
                )
            course = slug_match or Course()

        slug_collision = Course.objects.filter(slug=family_slug).exclude(pk=course.pk).exists()
        if slug_collision:
            raise CurriculumImportError(
                "course_slug_collision", source_path=source.source_path, pointer="/slug"
            )
        if (
            course.pk
            and course.slug != family_slug
            and Submission.objects.filter(homework__course__course=course).exists()
        ):
            raise CurriculumImportError(
                "protected_course_slug_change", source_path=source.source_path, pointer="/slug"
            )

        course.slug = family_slug
        course.title = source.title
        if source.description is not None:
            # A repository without ``SITE.md`` describes no website copy, so the stored
            # description stands.  Assigning unconditionally is what overwrote three
            # families' curated text with their README banners.
            course.description = source.description
        if source.prerequisites is not None:
            course.prerequisites = source.prerequisites
        if source.starting_point is not None:
            course.starting_point = source.starting_point
        if source.project_summary is not None:
            course.project_summary = source.project_summary
        if source.instructors is not None:
            course.instructors = [
                {"name": instructor.name, "url": instructor.url}
                for instructor in source.instructors
            ]
        if source.weekly_commitment is not None:
            course.weekly_commitment = source.weekly_commitment
        if source.progression is not None:
            course.progression = [
                {"heading": step.heading, "description": step.description}
                for step in source.progression
            ]
        course.syllabus = [
            {
                "title": entry.title,
                "summary": entry.summary,
                "slug": entry.slug,
                "project": entry.project,
            }
            for entry in source.syllabus or ()
        ]
        course.outcome = source.outcome
        course.github_repo_url = source.repository_url
        course.docs_url = source.docs_url
        course.faq_document_url = source.faq_url
        course.social_media_hashtag = source.hashtag
        course.visible = source.published
        course.source_stable_id = self.command.source_stable_id
        for field, value in self._provenance(source, source.source_path, source.content_id).items():
            setattr(course, field, value)
        _validate_model(course)
        _save_if_changed(course)
        return course

    def _cohort_slug(self, course: Course, source: CohortSource) -> str:
        """Return the published cohort slug for one source cohort.

        A repository whose course slug was normalized also states its cohort
        ``legacy_slug`` with the repository prefix (``ai-dev-tools-zoomcamp-2026``
        for the published ``ai-dev-tools-2026``).  Rewrite that one prefix so the
        cohort stays addressable under its family, and leave every other legacy
        slug byte-for-byte as the source states it.
        """

        if not source.legacy_slug:
            return f"{course.slug}-{source.identifier}"
        source_slug = self.command.source.course.slug
        prefix = f"{source_slug}-"
        if course.slug != source_slug and source.legacy_slug.startswith(prefix):
            return f"{course.slug}-{source.legacy_slug.removeprefix(prefix)}"
        return source.legacy_slug

    def _upsert_cohort(
        self,
        course: Course,
        source: CohortSource,
        *,
        shared_curriculum: SharedCurriculum | None = None,
    ) -> Cohort:
        if source.content_id is None or source.source_path is None:
            raise CurriculumImportError("explicit_cohort_source_identity_missing")
        source_id = source.content_id
        target_slug = self._cohort_slug(course, source)
        by_content = Cohort.objects.filter(course=course, source_content_id=source_id).first()
        by_identifier = Cohort.objects.filter(course=course, identifier=source.identifier).first()
        by_slug = Cohort.objects.filter(slug=target_slug).first()
        collisions = {row.pk for row in (by_content, by_identifier, by_slug) if row is not None}
        if len(collisions) > 1:
            raise CurriculumImportError("cohort_identity_collision", source_path=source.source_path)
        cohort = by_content
        if cohort is None:
            candidate = by_identifier or by_slug
            if candidate is not None and candidate.source_content_id is not None:
                raise CurriculumImportError(
                    "cohort_source_identity_conflict", source_path=source.source_path
                )
            cohort = candidate or Cohort(course=course)

        if Cohort.objects.filter(slug=target_slug).exclude(pk=cohort.pk).exists():
            raise CurriculumImportError(
                "cohort_slug_collision", source_path=source.source_path, pointer="/legacy_slug"
            )
        if (
            Cohort.objects.filter(course=course, identifier=source.identifier)
            .exclude(pk=cohort.pk)
            .exists()
        ):
            raise CurriculumImportError(
                "cohort_identifier_collision", source_path=source.source_path, pointer="/identifier"
            )

        existing = cohort.pk is not None
        cohort.course = course
        cohort.slug = target_slug
        cohort.identifier = source.identifier
        if not (existing and self.command.preserve_existing_records):
            cohort.year = source.year or cohort.year
            cohort.title = source.title or cohort.title
            # The family's rule, a few lines up: a manifest that states no cohort
            # description has no opinion, so the stored copy stands.  Assigning
            # ``""`` unconditionally replaced every curated cohort description
            # with the derived placeholder on each import.
            if source.description is not None:
                cohort.description = source.description
            cohort.start_date = source.start_date
            cohort.end_date = source.end_date
            cohort.visible = bool(source.published)
        if source.delivery is not None:
            # Schema-2 projection: the manifest discriminators map one way
            # onto the database fields; nothing infers them back.
            cohort.delivery_mode = source.delivery
            cohort.curriculum_source = source.curriculum
            if source.year is not None:
                cohort.year = source.year
            elif cohort.pk is None:
                # ``year`` is display metadata, never identity.  A v2 manifest
                # need not carry one, so new rows get a deterministic,
                # collision-free value while the legacy (course, year)
                # uniqueness stays intact.
                cohort.year = self._display_year(course, source)
            # title/description are retired v2 cohort.yaml fields, same as
            # year/legacy_slug: no manifest states them, so a blank value
            # (new row, or an old row that never had one) gets a derived
            # one rather than failing Cohort.full_clean's non-blank check.
            if not cohort.title:
                cohort.title = self._display_cohort_title(course, source)
            if not cohort.description:
                cohort.description = self._display_cohort_description(course, source)
            if source.curriculum == CurriculumSource.CURRENT:
                cohort.curriculum_format = CurriculumFormat.SHARED
                cohort.shared_curriculum = shared_curriculum
                cohort.archive_notice_path = ""
                cohort.archive_url = ""
                cohort.archive_commit_sha = ""
            else:
                # A github_archive cohort keeps its existing curriculum
                # format, has no shared placement, and stores only the
                # notice path plus the importer-derived immutable URL.
                cohort.shared_curriculum = None
                cohort.archive_notice_path = source.archive_notice_path or ""
                cohort.archive_commit_sha = self.commit_sha
                cohort.archive_url = self._derived_archive_url(
                    source.archive_notice_path,
                    source_path=source.source_path or ".",
                )
        else:
            cohort.curriculum_format = source.format
        for field, value in self._provenance(source, source.source_path, source.content_id).items():
            setattr(cohort, field, value)
        _validate_model(cohort)
        _save_if_changed(cohort)
        return cohort

    def _display_year(self, course: Course, source: CohortSource) -> int:
        if source.identifier.isdigit():
            return int(source.identifier)
        if source.start_date is not None:
            return source.start_date.year
        known = list(Cohort.objects.filter(course=course).values_list("year", flat=True))
        known.extend(
            int(candidate.identifier)
            for candidate in self.command.source.cohorts
            if candidate.identifier.isdigit()
        )
        return (max(known) if known else 2026) + 1

    def _display_cohort_title(self, course: Course, source: CohortSource) -> str:
        if source.delivery == DeliveryMode.SELF_PACED:
            return f"{course.title} (self-paced)"
        return f"{course.title} {source.identifier}"

    def _display_cohort_description(self, course: Course, source: CohortSource) -> str:
        return derived_cohort_description(
            course_title=course.title,
            identifier=source.identifier,
            self_paced=source.delivery == DeliveryMode.SELF_PACED,
        )

    def _derived_archive_url(self, notice_path: str | None, *, source_path: str) -> str:
        """Derive the immutable GitHub blob URL for an archive notice.

        The repository identity has already been validated against the import
        command, and the commit is the incoming full SHA -- never a branch and
        never a commit the manifest named itself.
        """

        if not notice_path:
            raise CurriculumImportError("archive_notice_missing", source_path=source_path)
        repository_url = self.command.source.course.repository_url.rstrip("/")
        return f"{repository_url}/blob/{self.commit_sha}/{notice_path}"

    def _validate_legacy_transition(self, cohort: Cohort) -> None:
        if Module.objects.filter(cohort=cohort, source_content_id__isnull=False).exists():
            raise CurriculumImportError(
                "protected_curriculum_format_change",
                source_path=cohort.source_path or ".",
                pointer="/format",
            )

    # -- schema-2 shared projection -----------------------------------------

    _IMAGE_REFERENCE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
    _EXTERNAL_REFERENCE = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*:|//|/|#)")

    def _upsert_shared_curriculum(self, course: Course) -> SharedCurriculum:
        source = self.command.source.course
        shared, created = SharedCurriculum.objects.get_or_create(
            course=course,
            defaults={
                "parser_version": self.command.source.parser_version,
                "updated_at": timezone.now(),
                **self._provenance(source, source.source_path, source.content_id),
            },
        )
        if not created:
            shared.parser_version = self.command.source.parser_version
            for field, value in self._provenance(
                source, source.source_path, source.content_id
            ).items():
                setattr(shared, field, value)
            if not _differs_from_stored(shared):
                return shared
            shared.updated_at = timezone.now()
            _validate_model(shared)
            shared.save(
                update_fields=(
                    "parser_version",
                    "updated_at",
                    "source_content_id",
                    "source_path",
                    "source_commit_sha",
                    "source_checksum",
                )
            )
        return shared

    def _import_shared_modules(self, shared_curriculum: SharedCurriculum) -> None:
        incoming_ids: set[str] = set()
        existing = SharedModule.objects.filter(
            curriculum=shared_curriculum, source_content_id__isnull=False
        )
        # Stage old positions out of the way so a reshuffle or a retirement
        # cannot collide with an incoming module's position.
        _stage_if_reordered(
            existing,
            {module.content_id: index for index, module in enumerate(self.command.source.modules)},
        )
        course_slug = shared_curriculum.course.slug
        unit_lookup = self._build_shared_unit_lookup()
        for position, module_source in enumerate(self.command.source.modules):
            incoming_ids.add(module_source.content_id)
            shared_module = self._upsert_shared_module(
                shared_curriculum,
                module_source,
                position,
                course_slug=course_slug,
                unit_lookup=unit_lookup,
            )
            self._upsert_shared_lessons(
                shared_module,
                module_source,
                course_slug=course_slug,
                unit_lookup=unit_lookup,
            )
        # Source-scoped soft retirement: removed modules stay as inactive rows
        # for rollback/audit and never disappear under existing read state.
        stale_modules = SharedModule.objects.filter(
            curriculum=shared_curriculum,
            source_content_id__isnull=False,
        ).exclude(source_content_id__in=incoming_ids)
        now = timezone.now()
        _note_update(SharedModule, stale_modules.update(published=False, retired_at=now))
        stale_lessons = SharedLesson.objects.filter(
            module__curriculum=shared_curriculum,
            module__source_content_id__isnull=False,
            source_content_id__isnull=False,
        ).exclude(module__source_content_id__in=incoming_ids)
        _note_update(SharedLesson, stale_lessons.update(published=False, retired_at=now))

    def _shared_module_slug(self, source: ModuleSource) -> str:
        """Return the published slug for one shared module.

        Scoped to MODULE_SLUG_PREFIX_STRIP_FAMILIES by the raw (un-overridden)
        course.yaml slug, so this stays keyed the same way
        FAMILY_SLUG_OVERRIDES is, and applies on every sync.
        """

        if self.command.source.course.slug not in MODULE_SLUG_PREFIX_STRIP_FAMILIES:
            return source.slug
        return _MODULE_SLUG_NUMERIC_PREFIX.sub("", source.slug)

    def _build_shared_unit_lookup(self) -> dict[str, dict[str, Any]]:
        """Build the nested module/unit lookup for ``rewrite_md_links``."""

        lookup: dict[str, dict[str, Any]] = {}
        for module_source in self.command.source.modules:
            mod_slug = self._shared_module_slug(module_source)
            dir_name = PurePosixPath(module_source.source_path).parent.name or mod_slug
            files: dict[str, str] = {"README.md": MODULE_OVERVIEW_SENTINEL}
            for unit_source in module_source.units:
                filename = PurePosixPath(unit_source.source_path).name
                if filename:
                    files[filename] = unit_source.slug
                files.setdefault(f"{unit_source.slug}.md", unit_source.slug)
            lookup[mod_slug] = {
                "dir_name": dir_name,
                "files": files,
                "children": {},
            }
        return lookup

    def _upsert_shared_module(
        self,
        shared_curriculum: SharedCurriculum,
        source: ModuleSource,
        position: int,
        *,
        course_slug: str = "",
        unit_lookup: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> SharedModule:
        source_id = source.content_id
        module_slug = self._shared_module_slug(source)
        overview_markdown = (
            rewrite_md_links(
                source.overview_markdown,
                course_slug=course_slug,
                module_slug=module_slug,
                unit_lookup=unit_lookup,
                source_path=source.source_path,
            )
            if source.overview_markdown
            else ""
        )
        shared_module, created = _update_or_create_if_changed(
            SharedModule,
            curriculum=shared_curriculum,
            source_content_id=source_id,
            defaults={
                "slug": module_slug,
                "title": source.title,
                "summary": source.summary,
                "position": position,
                "overview_markdown": overview_markdown,
                "overview_rendered_html": (
                    render_markdown(overview_markdown) if overview_markdown else ""
                ),
                **self._module_overview_fields(source),
                "published": True,
                "retired_at": None,
                **self._provenance(source, source.source_path, source.content_id),
            },
        )
        if created:
            self.counts["shared_modules"] += 1
        return shared_module

    def _module_overview_fields(self, source: ModuleSource) -> dict[str, Any]:
        """The README parsed into the module page's fields, links resolved.

        A relative link in a module README is relative to the module
        directory on GitHub.  Lesson links stay as written (the renderer maps
        ``NN-slug.md`` to its lesson route); every other relative link
        becomes an absolute GitHub URL on the synced branch, so nothing on the
        page points at a path that only exists in the repository.
        """

        module_dir = str(PurePosixPath(source.source_path).parent)
        overview = source.overview
        if overview is None:
            return {
                "overview_intro_markdown": "",
                "overview_parts": [],
                "overview_sections": [],
                "workshop_recordings": [],
                "community_notes": [],
                "code_url": self._module_code_url(module_dir, None),
            }
        lesson_files = {PurePosixPath(unit.source_path).name for unit in source.units}

        def markdown(text: str) -> str:
            return _absolute_readme_links(
                text,
                resolve=lambda target: self._readme_target_url(module_dir, target, lesson_files),
            )

        def link(item) -> dict[str, str]:
            url = self._readme_target_url(module_dir, item.url, lesson_files)
            return {"label": item.label, "title": item.title, "url": url}

        return {
            "overview_intro_markdown": markdown(overview.intro_markdown),
            "overview_parts": [
                {
                    "heading": part.heading,
                    "intro_markdown": markdown(part.intro_markdown),
                    "lessons": [
                        {
                            "slug": lesson.slug,
                            "title": lesson.title,
                            "description": lesson.description,
                        }
                        for lesson in part.lessons
                    ],
                }
                for part in overview.parts
            ],
            "overview_sections": [
                {"heading": section.heading, "markdown": markdown(section.markdown)}
                for section in overview.sections
            ],
            "workshop_recordings": [link(item) for item in overview.recordings],
            "community_notes": [link(item) for item in overview.notes],
            "code_url": self._module_code_url(module_dir, overview.code_target),
        }

    def _readme_target_url(self, module_dir: str, target: str, lesson_files: set[str]) -> str:
        """Resolve one README link target; unknown shapes stay as written."""

        if self._EXTERNAL_REFERENCE.match(target):
            return target
        path, _, fragment = target.partition("#")
        if path in lesson_files or path.removeprefix("./") in lesson_files:
            return target
        resolved = posixpath.normpath(posixpath.join(module_dir, path)) if path else module_dir
        if resolved == ".." or resolved.startswith("../"):
            # The README points outside the repository; leave it to the author.
            return target
        snapshot = self.command.snapshot or {}
        is_file = resolved in snapshot
        is_directory = resolved == "." or any(key.startswith(f"{resolved}/") for key in snapshot)
        if not (is_file or is_directory):
            return target
        repository_url = self.command.source.course.repository_url.rstrip("/")
        view = "blob" if is_file else "tree"
        branch = self.command.repository_branch
        suffix = "" if resolved == "." else f"/{resolved}"
        url = f"{repository_url}/{view}/{branch}{suffix}"
        return f"{url}#{fragment}" if fragment else url

    def _module_code_url(self, module_dir: str, code_target: str | None) -> str:
        """The module's code link: the README ``Code:`` line, else ``code/``.

        Derived deterministically at import, never guessed by a template: an
        explicit ``Code:`` link wins; otherwise a ``code/`` directory inside
        the module is the module's code.  No link when neither exists.
        """

        if code_target:
            url = self._readme_target_url(module_dir, code_target, set())
            if url.startswith("https://"):
                return url
        code_dir = f"{module_dir}/code/"
        if any(key.startswith(code_dir) for key in (self.command.snapshot or {})):
            return self._readme_target_url(module_dir, "code/", set())
        return ""

    def _upsert_shared_lessons(
        self,
        shared_module: SharedModule,
        source: ModuleSource,
        *,
        course_slug: str = "",
        unit_lookup: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        incoming_ids = {unit.content_id for unit in source.units}
        existing = SharedLesson.objects.filter(module=shared_module)
        _stage_if_reordered(
            existing, {unit.content_id: index for index, unit in enumerate(source.units)}
        )
        descriptions = source.overview.lesson_descriptions() if source.overview else {}
        for position, unit_source in enumerate(source.units):
            self._upsert_shared_lesson(
                shared_module,
                unit_source,
                position,
                summary=descriptions.get(unit_source.slug, ""),
                course_slug=course_slug,
                unit_lookup=unit_lookup,
            )
            self.counts["shared_lessons"] += 1
        stale_lessons = SharedLesson.objects.filter(module=shared_module).exclude(
            source_content_id__in=incoming_ids
        )
        _note_update(SharedLesson, stale_lessons.update(published=False, retired_at=timezone.now()))

    def _asset_references(self, unit_source: UnitSource) -> list[tuple[str, bool]]:
        """Relative media references plus declared code sources of one lesson.

        Markdown and HTML media references are relative to the lesson's module;
        the parser already resolved code sources to repository-relative paths.
        """

        references: list[tuple[str, bool]] = []
        seen: set[tuple[str, bool]] = set()

        def add_ref(target: str, already_resolved: bool) -> None:
            key = (target, already_resolved)
            if key not in seen:
                seen.add(key)
                references.append(key)

        for match in self._IMAGE_REFERENCE.finditer(unit_source.markdown):
            target = match.group(1)
            if self._EXTERNAL_REFERENCE.match(target):
                # Absolute external HTTPS references stay external untouched.
                continue
            add_ref(target, False)
        for tag_match in _HTML_MEDIA_TAG_RE.finditer(unit_source.markdown):
            for attr_match in _HTML_MEDIA_ATTR_RE.finditer(tag_match.group(0)):
                target = attr_match.group("value").strip()
                if not target or self._EXTERNAL_REFERENCE.match(target):
                    continue
                add_ref(target, False)
        for code in unit_source.metadata.code:
            add_ref(code.source_path, True)
        return references

    def _resolve_asset_source_path(
        self, module_dir: str, reference: str, *, lesson_path: str
    ) -> str:
        resolved = posixpath.normpath(
            (PurePosixPath(module_dir) / PurePosixPath(reference)).as_posix()
        )
        if resolved == "." or resolved.startswith("../"):
            raise CurriculumImportError(
                "shared_asset_reference_invalid",
                source_path=lesson_path,
            )
        if resolved not in (self.command.snapshot or {}):
            raise CurriculumImportError(
                "shared_asset_reference_missing",
                source_path=lesson_path,
            )
        return resolved

    def _snapshot_locate(self) -> Locate:
        """How the synced commit holds a repository path, for a lesson's file links.

        The snapshot is the commit's whole exported tree, so it says whether
        a link names a file, a directory, or nothing the repository holds.
        """

        snapshot = self.command.snapshot or {}

        def locate(path: str, directory_link: bool) -> str | None:
            if path in snapshot:
                return "blob"
            if directory_link or any(name.startswith(f"{path}/") for name in snapshot):
                return "tree"
            return None

        return locate

    def _import_shared_assets(
        self,
        lesson: SharedLesson,
        unit_source: UnitSource,
        module_dir: str,
    ) -> dict[str, str]:
        """Validate, store, and register the lesson's relative assets.

        Returns a mapping from repository-relative reference to stable public
        path.  Storage keys embed the lesson's stable ID, the full commit SHA,
        and the content checksum, so a re-import can never overwrite bytes
        that are currently being served.
        """

        mapping: dict[str, str] = {}
        resolved_paths: set[str] = set()
        for reference, already_resolved in self._asset_references(unit_source):
            source_path = (
                reference
                if already_resolved
                else self._resolve_asset_source_path(
                    module_dir, reference, lesson_path=unit_source.source_path
                )
            )
            resolved_paths.add(source_path)
        # A moved module directory changes resolved source paths; the old rows
        # would collide on their content-addressed public paths, so they go
        # first.  This is one transaction: a later failure restores them.  Row
        # deletion never deletes stored bytes, which stay content-addressed
        # for the commits that reference them.
        SharedCurriculumAsset.objects.filter(lesson=lesson).exclude(
            source_path__in=resolved_paths
        ).delete()
        for reference, already_resolved in self._asset_references(unit_source):
            source_path = (
                reference
                if already_resolved
                else self._resolve_asset_source_path(
                    module_dir, reference, lesson_path=unit_source.source_path
                )
            )
            raw = self.command.snapshot[source_path]
            checksum = hashlib.sha256(raw).hexdigest()
            filename = PurePosixPath(source_path).name
            content_id = str(lesson.source_content_id)
            storage_key = f"shared-lesson/{content_id}/{self.commit_sha}/{checksum}/{filename}"
            public_path = f"/course-assets/lessons/{content_id}/{checksum}/{filename}"
            stored_asset = SharedCurriculumAsset.objects.filter(
                lesson=lesson, source_path=source_path
            ).first()
            if (
                stored_asset is not None
                and stored_asset.public_path == public_path
                and stored_asset.storage_key
            ):
                # Same bytes (the public path carries their checksum): keep the
                # object an earlier commit stored instead of a copy per commit.
                # The existence check below re-uploads it if it went missing.
                storage_key = stored_asset.storage_key
            _update_or_create_if_changed(
                SharedCurriculumAsset,
                lesson=lesson,
                source_path=source_path,
                defaults={
                    "public_path": public_path,
                    "storage_key": storage_key,
                    "content_type": _asset_content_type(filename),
                    "byte_size": len(raw),
                    **self._provenance(unit_source, source_path, str(unit_source.content_id)),
                },
            )
            stored = default_storage.exists(storage_key)
            if not stored:
                default_storage.save(storage_key, ContentFile(raw))
            mapping[reference] = public_path
        return mapping

    def _upsert_shared_lesson(
        self,
        shared_module: SharedModule,
        unit_source: UnitSource,
        position: int,
        *,
        summary: str = "",
        course_slug: str = "",
        unit_lookup: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> SharedLesson:
        source_id = unit_source.content_id
        module_dir = str(PurePosixPath(unit_source.source_path).parent)
        defaults: dict[str, Any] = {
            "slug": unit_source.slug,
            "title": unit_source.title,
            "position": position,
            "content_markdown": unit_source.markdown,
            "summary": summary[:500],
            "video_url": unit_source.metadata.video_url or "",
            "video_duration_seconds": unit_source.metadata.video_duration_seconds,
            "code_sources": [
                {"label": code.label, "source_path": code.source_path}
                for code in unit_source.metadata.code
            ],
            "published": True,
            "retired_at": None,
            **self._provenance(unit_source, unit_source.source_path, unit_source.content_id),
        }
        shared_lesson = SharedLesson.objects.filter(
            module=shared_module, source_content_id=source_id
        ).first()
        if shared_lesson is None:
            shared_lesson = SharedLesson.objects.create(
                **{**defaults, "module": shared_module, "source_content_id": source_id}
            )
        # Assets are validated and stored after the row exists (asset rows key
        # on it) but before the rendered HTML is finalised: a missing or
        # escaping reference fails the whole import atomically.
        asset_paths = self._import_shared_assets(shared_lesson, unit_source, module_dir)
        markdown = _rewrite_image_references(unit_source.markdown, asset_paths)
        if course_slug and unit_lookup is not None:
            markdown = rewrite_md_links(
                markdown,
                course_slug=course_slug,
                module_slug=shared_module.slug,
                unit_lookup=unit_lookup,
                source_path=unit_source.source_path,
            )
        # What is still relative names a file with no page here. It goes
        # where the module README's such links go: the file on GitHub, which
        # the renderer opens in a new tab.
        markdown, _ = rewrite_lesson_file_links(
            markdown,
            repository_url=self.command.source.course.repository_url,
            branch=self.command.repository_branch,
            source_path=unit_source.source_path,
            locate=self._snapshot_locate(),
        )
        for field, value in defaults.items():
            setattr(shared_lesson, field, value)
        shared_lesson.content_markdown = markdown
        shared_lesson.rendered_html = render_markdown(markdown)
        # One write, and none when only the commit moved (intake 78b03d11).
        _save_if_changed(shared_lesson)
        return shared_lesson

    def _import_shared_placements(
        self,
        shared_curriculum: SharedCurriculum,
        cohort: Cohort,
        source: CohortSource,
    ) -> None:
        homework_by_path = {
            homework.source_path: homework for homework in self.command.source.homeworks
        }
        module_by_slug = {module.slug: module for module in self.command.source.modules}
        incoming_module_ids = {module.content_id for module in self.command.source.modules}
        # Placements bound to modules this source no longer declares go first:
        # their positions and module binding would collide with the incoming
        # rows otherwise.  A self-paced cohort binds nothing, so it correctly
        # ends with zero placements and zero manufactured homework rows.
        CohortSharedModule.objects.filter(cohort=cohort).exclude(
            shared_module__source_content_id__in=incoming_module_ids
        ).delete()
        kept_placements: set[int] = set()
        bound_homework_ids: set[str] = set()
        for position, binding in enumerate(source.homework_bindings):
            if binding.module is None:
                raise CurriculumImportError(
                    "archive_module_reference",
                    source_path=source.source_path or ".",
                )
            module_source = module_by_slug.get(binding.module)
            if module_source is None:
                raise CurriculumImportError(
                    "curriculum_source_mismatch",
                    source_path=source.source_path or ".",
                )
            shared_module = SharedModule.objects.filter(
                curriculum=shared_curriculum,
                source_content_id=module_source.content_id,
            ).first()
            if shared_module is None:
                raise CurriculumImportError(
                    "shared_module_missing",
                    source_path=source.source_path or ".",
                )
            homework: Homework | None = None
            if binding.source is not None:
                homework_source = homework_by_path.get(binding.source)
                if homework_source is None:
                    raise CurriculumImportError(
                        "homework_source_contract_invalid",
                        source_path=source.source_path or ".",
                    )
                homework = self._upsert_homework(
                    cohort, homework_source, shared_module=shared_module
                )
                bound_homework_ids.add(homework_source.content_id)
            placement = _update_or_create_if_changed(
                CohortSharedModule,
                cohort=cohort,
                shared_module=shared_module,
                defaults={
                    "position": position,
                    "terminal_homework": homework,
                    # A bound homework carries its own deadline.
                    "homework_due_at": binding.due_at if homework is None else None,
                },
            )[0]
            _validate_model(placement)
            kept_placements.add(placement.pk)
            self.counts["placements"] += 1
        CohortSharedModule.objects.filter(cohort=cohort).exclude(pk__in=kept_placements).delete()
        # A homework the cohort no longer binds goes with its binding, unless learners
        # submitted it.  Rows without repository identity (CMP's, an operator's) are
        # not this import's to delete.
        stale = Homework.objects.filter(course=cohort, source_content_id__isnull=False).exclude(
            source_content_id__in=bound_homework_ids
        )
        if self.command.preserve_existing_records:
            return
        if Submission.objects.filter(homework__in=stale).exists():
            raise CurriculumImportError(
                "protected_homework_removal", source_path=source.source_path or "."
            )
        stale.delete()

    def _import_cohort_projects(
        self,
        shared_curriculum: SharedCurriculum,
        cohort: Cohort,
        source: CohortSource,
    ) -> None:
        """Upsert the cohort's criteria sets and project attempts; never delete.

        A re-import refreshes what the source owns (title, description,
        deadlines, peers, criteria set, module placement) and leaves the
        project's state and every submission and review untouched.
        """
        criteria_sets: dict[str, ReviewCriteriaSet] = {}
        if source.criteria_sets:
            serialize_rows(Course.objects.filter(pk=cohort.course_id))
        for item in source.criteria_sets:
            criteria = list(item.criteria)
            binding = (
                CourseReviewCriteriaSet.objects.select_related("criteria_set")
                .filter(course_id=cohort.course_id, slug=item.slug)
                .first()
            )
            if binding is None:
                binding = create_course_review_criteria_set(
                    cohort.course, item.slug, item.title, item.description, criteria
                )
            else:
                criteria_set = binding.criteria_set
                if scoring_options(criteria_set.criteria) != scoring_options(criteria) and (
                    PeerReview.objects.filter(
                        submission_under_evaluation__project__criteria_set=criteria_set
                    ).exists()
                ):
                    raise CurriculumImportError(
                        "review_criteria_locked_after_assignment", source_path=item.source_path
                    )
                criteria_set.title = item.title
                criteria_set.description = item.description
                criteria_set.criteria = criteria
                criteria_set.status = ReviewCriteriaSet.STATUS_PUBLISHED
                _save_if_changed(criteria_set)
            criteria_sets[item.slug] = binding.criteria_set
            self.counts["criteria_sets"] += 1
        module_ids = {module.slug: module.content_id for module in self.command.source.modules}
        for item in source.projects:
            shared_module = None
            if item.module is not None:
                shared_module = SharedModule.objects.filter(
                    curriculum=shared_curriculum,
                    source_content_id=module_ids.get(item.module),
                ).first()
                if shared_module is None:
                    raise CurriculumImportError(
                        "shared_module_missing",
                        source_path=source.source_path or ".",
                    )
            projects = Project.objects.filter(course=cohort, slug=item.slug)
            if not item.placement_only:
                serialize_rows(projects)
            project = projects.first()
            if item.placement_only:
                # The attempt belongs to the CMP export; a fresh database that
                # has not imported it yet simply has nothing to place.
                if project is None:
                    self.counts["project_placements_pending"] += 1
                    continue
                project.shared_module = shared_module
                _save_if_changed(project, update_fields=["shared_module"])
                self.counts["project_placements"] += 1
                continue
            if project is None:
                project = Project(course=cohort, slug=item.slug)
            project.title = item.title
            project.description = item.description_markdown
            project.submission_due_date = item.submission_due
            if item.review_due != project.review_deadline_rescheduled_from:
                project.peer_review_due_date = item.review_due
                project.review_deadline_rescheduled_from = None
            project.number_of_peers_to_evaluate = item.peers
            if not project.criteria_set_operator_managed or not project.criteria_set_id:
                selected_set = criteria_sets[item.criteria_set]
                if (
                    project.pk
                    and project.criteria_set_id != selected_set.pk
                    and (
                        PeerReview.objects.filter(
                            submission_under_evaluation__project=project
                        ).exists()
                    )
                ):
                    raise CurriculumImportError(
                        "project_criteria_locked_after_assignment", source_path=source.source_path
                    )
                project.criteria_set = selected_set
            project.shared_module = shared_module
            _validate_model(project)
            _save_if_changed(project)
            self.counts["projects"] += 1

        default_instructions = self.command.source.course.project_instructions_markdown
        if default_instructions:
            explicit_description_slugs = {
                item.slug
                for item in source.projects
                if not item.placement_only and item.description_markdown
            }
            for project in Project.objects.filter(course=cohort).exclude(
                slug__in=explicit_description_slugs
            ):
                project.description = default_instructions
                _save_if_changed(project, update_fields=["description"])

    def _import_archive_cohort(self, cohort: Cohort, source: CohortSource) -> None:
        """An archive cohort never creates shared rows or placements.

        Only an explicitly mapped ``module: null`` homework may be registered,
        so historical submissions keep their operational assignment.
        """

        homework_by_path = {
            homework.source_path: homework for homework in self.command.source.homeworks
        }
        for binding in source.homework_bindings:
            if binding.module is not None:
                raise CurriculumImportError(
                    "archive_module_reference",
                    source_path=source.source_path or ".",
                )
            homework_source = homework_by_path.get(binding.source)
            if homework_source is None:
                raise CurriculumImportError(
                    "homework_source_contract_invalid",
                    source_path=source.source_path or ".",
                )
            self._upsert_homework(cohort, homework_source)
        CohortSharedModule.objects.filter(cohort=cohort).delete()
        self.counts["archive_cohorts"] += 1

    def _import_modules_cohort(self, cohort: Cohort, source: CohortSource) -> None:
        project_by_position: dict[int, Project] = {}
        for position, item in enumerate(source.flow):
            if not isinstance(item, ProjectFlowSource):
                continue
            project = Project.objects.filter(course=cohort, slug=item.slug).first()
            if project is None:
                raise CurriculumImportError(
                    "project_reference_missing",
                    source_path=source.source_path or ".",
                    pointer=f"/flow/{position}/project",
                )
            project_by_position[position] = project

        module_items = [item for item in source.flow if isinstance(item, ModuleFlowSource)]
        incoming_module_ids = {item.module.content_id for item in module_items}
        incoming_homework_ids = {item.homework.content_id for item in module_items}
        self._validate_removals(cohort, incoming_module_ids, incoming_homework_ids)
        CurriculumFlowItem.objects.filter(cohort=cohort).delete()
        self._stage_positions(Module, cohort=cohort)

        module_by_source_id: dict[str, Module] = {}
        for module_position, item in enumerate(module_items):
            homework = self._upsert_homework(cohort, item.homework)
            module = self._upsert_module(cohort, item.module, homework, module_position)
            self._upsert_units(module, item.module)
            module_by_source_id[item.module.content_id] = module

        if not self.command.preserve_existing_records:
            self._delete_stale_source_rows(cohort, incoming_module_ids, incoming_homework_ids)

        for flow_position, item in enumerate(source.flow):
            if isinstance(item, ModuleFlowSource):
                module = module_by_source_id[item.module.content_id]
                CurriculumFlowItem.objects.create(
                    cohort=cohort,
                    position=flow_position,
                    module=module,
                )
            else:
                CurriculumFlowItem.objects.create(
                    cohort=cohort,
                    position=flow_position,
                    project=project_by_position[flow_position],
                )
                self.counts["projects"] += 1
            self.counts["flow_items"] += 1

    @staticmethod
    def _stage_positions(model: type[Any], **scope: object) -> None:
        queryset = model.objects.filter(**scope, source_content_id__isnull=False)
        maximum = model.objects.filter(**scope).aggregate(maximum=Max("position"))["maximum"] or 0
        queryset.update(position=F("position") + maximum + queryset.count() + 1_000)

    def _upsert_homework(
        self,
        cohort: Cohort,
        source: HomeworkSource,
        *,
        shared_module: SharedModule | None = None,
    ) -> Homework:
        source_id = source.content_id
        homework = Homework.objects.filter(course=cohort, source_content_id=source_id).first()
        slug_match = Homework.objects.filter(course=cohort, slug=source.slug).first()
        if slug_match is not None and slug_match.source_content_id not in {None, source_id}:
            raise CurriculumImportError(
                "homework_source_identity_conflict",
                source_path=source.source_path,
                pointer="/content_id",
            )
        if self.command.preserve_existing_records and homework is None and slug_match is not None:
            homework = slug_match
        if homework is None:
            if slug_match is not None:
                raise CurriculumImportError(
                    "homework_slug_collision", source_path=source.source_path, pointer="/slug"
                )
            if (
                source.initial_state == "closed"
                and source.opens_at is None
                and source.due_at > timezone.now()
                and cohort.delivery_mode == DeliveryMode.LIVE
                and not cohort.finished
            ):
                logger.warning(
                    "Closed homework has a future deadline and no opening date",
                    extra={"cohort_slug": cohort.slug, "source_path": source.source_path},
                )
            homework = Homework(
                course=cohort,
                state=_HOMEWORK_STATES[source.initial_state],
                opens_at=source.opens_at,
            )
        elif slug_match is not None and slug_match.pk != homework.pk:
            raise CurriculumImportError(
                "homework_slug_collision", source_path=source.source_path, pointer="/slug"
            )

        if self.command.preserve_existing_records and homework.pk:
            if homework.source_content_id not in {None, source_id}:
                raise CurriculumImportError(
                    "homework_source_identity_conflict",
                    source_path=source.source_path,
                    pointer="/content_id",
                )
            for field, value in self._provenance(
                source, source.source_path, source.content_id
            ).items():
                setattr(homework, field, value)
            _validate_model(homework)
            _save_if_changed(
                homework,
                update_fields=(
                    "source_content_id",
                    "source_path",
                    "source_commit_sha",
                    "source_checksum",
                ),
            )
            self.counts["homeworks"] += 1
            return homework

        if homework.pk and Submission.objects.filter(homework=homework).exists():
            protected_before = (
                homework.slug,
                homework.due_date,
                homework.learning_in_public_cap,
                homework.homework_url_field,
                homework.time_spent_lectures_field,
                homework.time_spent_homework_field,
                homework.faq_contribution_field,
            )
            protected_after = (
                source.slug,
                source.due_at,
                source.form.learning_in_public_cap,
                source.form.homework_url,
                source.form.time_spent_lectures,
                source.form.time_spent_homework,
                source.form.faq_contribution,
            )
            if protected_before != protected_after:
                raise CurriculumImportError(
                    "protected_homework_change", source_path=source.source_path
                )

        homework.slug = source.slug
        homework.title = source.title
        homework.instructions_markdown = source.instructions_markdown
        # The path is the only bridge between a lesson that links to
        # ``homework.md`` and the page that publishes those instructions.
        homework.instructions_source_path = source.instructions_source_path
        homework.due_date = source.due_at
        homework.learning_in_public_cap = source.form.learning_in_public_cap
        homework.homework_url_field = source.form.homework_url
        homework.time_spent_lectures_field = source.form.time_spent_lectures
        homework.time_spent_homework_field = source.form.time_spent_homework
        homework.faq_contribution_field = source.form.faq_contribution
        for field, value in self._provenance(source, source.source_path, source.content_id).items():
            setattr(homework, field, value)
        _validate_model(homework)
        # A homework scored before this import has a closed question set: a question
        # the repository adds now can never be answered, has no answers to score and
        # would sit in the statistics as a question nobody saw.
        questions_closed = homework.pk is not None and homework.state == HomeworkState.SCORED.value
        _save_if_changed(homework)
        self._upsert_questions(
            homework,
            source,
            questions_closed=questions_closed,
            lessons_by_slug=self._anchor_lessons(shared_module),
        )
        self.counts["homeworks"] += 1
        return homework

    @staticmethod
    def _anchor_lessons(shared_module: SharedModule | None) -> dict[str, SharedLesson]:
        """The lessons a question of this homework may anchor to, by slug.

        Only a homework that closes a shared module has lessons to anchor to;
        an archive or legacy-modules homework imports its anchors as unset.
        """

        if shared_module is None:
            return {}
        return {
            lesson.slug: lesson
            for lesson in SharedLesson.objects.filter(
                module=shared_module, retired_at__isnull=True
            ).only("pk", "slug", "module_id")
        }

    def _upsert_questions(
        self,
        homework: Homework,
        source: HomeworkSource,
        *,
        questions_closed: bool = False,
        lessons_by_slug: Mapping[str, SharedLesson] | None = None,
    ) -> None:
        incoming_ids = {question.content_id for question in source.questions}
        stale = Question.objects.filter(
            homework=homework,
            source_content_id__isnull=False,
        ).exclude(source_content_id__in=incoming_ids)
        if stale.exists() and Submission.objects.filter(homework=homework).exists():
            raise CurriculumImportError(
                "protected_question_removal", source_path=source.source_path
            )
        stale.delete()

        adopted_remaps: list[tuple[str, str, list[str] | None]] = []
        for index, question_source in enumerate(source.questions):
            lesson: SharedLesson | None = None
            if question_source.lesson is not None and lessons_by_slug is not None:
                if lessons_by_slug:
                    lesson = lessons_by_slug.get(question_source.lesson)
                    if lesson is None:
                        raise CurriculumImportError(
                            "question_lesson_unknown",
                            source_path=source.source_path,
                            pointer=f"/questions/{index}/lesson",
                        )
            question, adopted = self._upsert_question(
                homework,
                source.source_path,
                question_source,
                questions_closed=questions_closed,
                lesson=lesson,
            )
            if question is not None:
                self.counts["questions"] += 1
                if adopted and question.source_question_id:
                    adopted_remaps.append(
                        (
                            f"q-{question.pk}",
                            question.source_question_id,
                            list(question.source_option_ids)
                            if question.source_option_ids
                            else None,
                        )
                    )
        if adopted_remaps:
            self._remap_adopted_homework_drafts(homework, adopted_remaps)

    @staticmethod
    def _remap_adopted_homework_drafts(
        homework: Homework,
        remaps: Sequence[tuple[str, str, list[str] | None]],
    ) -> None:
        """Keep existing learner drafts aligned when CMP questions gain repo IDs.

        Before a homework is adopted by its course repository, ``HomeworkDraft``
        stores answers under ``q-<pk>`` with 1-based option indices.  Once the
        repository supplies ``source_question_id`` and ``source_option_ids``,
        translate any existing draft answers in place so pre-filled answers do
        not disappear.
        """

        from community_base.homework_steps.models import HomeworkDraft

        from courses.views.homework_steps import assignment_key

        def remap_option(value: object, option_ids: list[str] | None) -> object:
            if not option_ids:
                return value
            if isinstance(value, list):
                out: list[object] = []
                for item in value:
                    if isinstance(item, str) and item.isdigit():
                        idx = int(item)
                        if 1 <= idx <= len(option_ids):
                            out.append(option_ids[idx - 1])
                            continue
                    out.append(item)
                return out
            if isinstance(value, str) and value.isdigit():
                idx = int(value)
                if 1 <= idx <= len(option_ids):
                    return option_ids[idx - 1]
            return value

        key = assignment_key(homework)
        for draft in HomeworkDraft.objects.filter(assignment_key=key):
            if not isinstance(draft.answers, dict):
                continue
            answers = dict(draft.answers)
            changed = False
            for old_key, new_key, option_ids in remaps:
                if old_key in answers and new_key not in answers:
                    answers[new_key] = remap_option(answers.pop(old_key), option_ids)
                    changed = True
            if changed:
                draft.answers = answers
                draft.save(update_fields=["answers"])

    def _upsert_question(
        self,
        homework: Homework,
        source_path: str,
        source: HomeworkQuestionSource,
        *,
        questions_closed: bool = False,
        lesson: SharedLesson | None = None,
    ) -> tuple[Question | None, bool]:
        source_id = source.content_id
        question = Question.objects.filter(homework=homework, source_content_id=source_id).first()
        stable_match = Question.objects.filter(
            homework=homework, source_question_id=source.id
        ).first()
        possible_answers = "\n".join(option.label for option in source.options) or None
        option_ids = [option.id for option in source.options] or None
        envelope = dict(source.answer) if source.answer is not None else None
        definition = (
            source.id,
            source.prompt,
            _QUESTION_TYPES[source.type],
            _ANSWER_TYPES[source.answer_type],
            possible_answers,
            option_ids,
            envelope,
            source.points,
        )
        adopted = False
        if question is None:
            if stable_match is not None:
                raise CurriculumImportError("question_identity_collision", source_path=source_path)
            question = self._adoptable_question(homework, definition)
            adopted = question is not None
            if question is None and questions_closed:
                logger.warning(
                    "curriculum_question_addition_skipped",
                    extra={
                        "homework_id": homework.pk,
                        "source_path": source_path,
                        "source_question_id": source.id,
                    },
                )
                return None, False
            if question is None:
                question = Question(homework=homework)
        elif stable_match is not None and stable_match.pk != question.pk:
            raise CurriculumImportError("question_identity_collision", source_path=source_path)

        if question.pk and Submission.objects.filter(homework=homework).exists():
            existing_definition = (
                question.source_question_id,
                question.text,
                question.question_type,
                question.answer_type,
                question.possible_answers or None,
                question.source_option_ids,
                question.answer_envelope,
                question.scores_for_correct_answer,
            )
            # An adopted row never had repository identity, so only what learners
            # answered has to agree; the identity columns are what adoption adds.
            compared = (
                (
                    existing_definition[1:5] + existing_definition[6:],
                    definition[1:5] + definition[6:],
                )
                if adopted
                else (existing_definition, definition)
            )
            if compared[0] != compared[1]:
                raise CurriculumImportError("protected_question_change", source_path=source_path)

        (
            question.source_question_id,
            question.text,
            question.question_type,
            question.answer_type,
            question.possible_answers,
            question.source_option_ids,
            question.answer_envelope,
            question.scores_for_correct_answer,
        ) = definition
        # A legacy numeric definition no longer uses an answer key. A repeat
        # import must leave any plaintext answer already stored for it intact.
        if source.answer_type not in {"float", "integer"}:
            question.correct_answer = None
        # The anchor is placement, not what a learner answered: it may move
        # even on a question that already has submissions.
        question.lesson = lesson
        for field, value in self._provenance(source, source_path, source.content_id).items():
            setattr(question, field, value)
        _validate_model(question)
        _save_if_changed(question)
        return question, adopted

    @staticmethod
    def _adoptable_question(homework: Homework, definition: tuple[Any, ...]) -> Question | None:
        """Return the one provenance-less question this source question already is.

        The CMP content import writes a homework's questions before or after a
        repository pull, matched by text, and learner answers attach to whichever row
        held the text when the history import ran.  When that is a CMP-created row the
        repository's question would otherwise be created beside it, so the learners'
        answers sit on a question the repository does not know and the homework shows
        the same question twice.  A row with no repository identity whose text, type,
        answer type, options, answer and points all equal the source definition is that
        question: it is given the repository's identity instead.  Anything less than an
        exact, unique match creates a new row as before.
        """

        _, prompt, question_type, answer_type, possible_answers, _, envelope, points = definition
        candidates = [
            candidate
            for candidate in Question.objects.filter(
                homework=homework,
                source_content_id__isnull=True,
                source_question_id__isnull=True,
                text=prompt,
            )
            if (
                candidate.question_type,
                candidate.answer_type,
                candidate.possible_answers or None,
                candidate.answer_envelope,
                candidate.scores_for_correct_answer,
            )
            == (question_type, answer_type, possible_answers, envelope, points)
        ]
        return candidates[0] if len(candidates) == 1 else None

    def _upsert_module(
        self,
        cohort: Cohort,
        source: ModuleSource,
        homework: Homework,
        position: int,
    ) -> Module:
        source_id = source.content_id
        module = Module.objects.filter(cohort=cohort, source_content_id=source_id).first()
        slug_match = Module.objects.filter(cohort=cohort, slug=source.slug).first()
        if module is None:
            if slug_match is not None:
                raise CurriculumImportError(
                    "module_slug_collision", source_path=source.source_path, pointer="/slug"
                )
            module = Module(cohort=cohort)
        elif slug_match is not None and slug_match.pk != module.pk:
            raise CurriculumImportError(
                "module_slug_collision", source_path=source.source_path, pointer="/slug"
            )
        if Module.objects.filter(
            cohort=cohort, position=position, source_content_id__isnull=True
        ).exists():
            raise CurriculumImportError(
                "db_managed_module_position_collision", source_path=source.source_path
            )

        module.position = position
        module.slug = source.slug
        module.title = source.title
        module.terminal_homework = homework
        for field, value in self._provenance(source, source.source_path, source.content_id).items():
            setattr(module, field, value)
        _validate_model(module)
        module.save()
        self.counts["modules"] += 1
        return module

    def _upsert_units(self, module: Module, source: ModuleSource) -> None:
        incoming_ids = {unit.content_id for unit in source.units}
        if not self.command.preserve_existing_records:
            Unit.objects.filter(module=module, source_content_id__isnull=False).exclude(
                source_content_id__in=incoming_ids
            ).delete()
        self._stage_positions(Unit, module=module)
        for position, unit_source in enumerate(source.units):
            self._upsert_unit(module, unit_source, position)
            self.counts["units"] += 1

    def _upsert_unit(self, module: Module, source: UnitSource, position: int) -> Unit:
        source_id = source.content_id
        unit = Unit.objects.filter(module=module, source_content_id=source_id).first()
        slug_match = Unit.objects.filter(module=module, slug=source.slug).first()
        if unit is None:
            if slug_match is not None:
                raise CurriculumImportError("unit_slug_collision", source_path=source.source_path)
            unit = Unit(module=module)
        elif slug_match is not None and slug_match.pk != unit.pk:
            raise CurriculumImportError("unit_slug_collision", source_path=source.source_path)
        if Unit.objects.filter(
            module=module, position=position, source_content_id__isnull=True
        ).exists():
            raise CurriculumImportError(
                "db_managed_unit_position_collision", source_path=source.source_path
            )

        unit.position = position
        unit.slug = source.slug
        unit.title = source.title
        unit.content_markdown = source.markdown
        unit.rendered_html = render_markdown(source.markdown)
        # The parser already lifts the lesson's video and companion code files
        # out of the frontmatter.  Persist them instead of discarding them: the
        # Markdown body no longer contains either, so a unit page that does not
        # read these columns can only lose them.
        unit.video_url = source.metadata.video_url or ""
        unit.code_sources = [
            {"label": code.label, "source_path": code.source_path} for code in source.metadata.code
        ]
        for field, value in self._provenance(source, source.source_path, source.content_id).items():
            setattr(unit, field, value)
        _validate_model(unit)
        unit.save()
        return unit

    @staticmethod
    def _validate_removals(
        cohort: Cohort,
        incoming_module_ids: set[str],
        incoming_homework_ids: set[str],
    ) -> None:
        stale_homeworks = Homework.objects.filter(
            course=cohort,
            source_content_id__isnull=False,
        ).exclude(source_content_id__in=incoming_homework_ids)
        if Submission.objects.filter(homework__in=stale_homeworks).exists():
            raise CurriculumImportError(
                "protected_homework_removal", source_path=cohort.source_path or "."
            )
        stale_modules = Module.objects.filter(
            cohort=cohort,
            source_content_id__isnull=False,
        ).exclude(source_content_id__in=incoming_module_ids)
        stale_homework_ids = set(stale_modules.values_list("terminal_homework_id", flat=True))
        if Submission.objects.filter(homework_id__in=stale_homework_ids).exists():
            raise CurriculumImportError(
                "protected_module_removal", source_path=cohort.source_path or "."
            )

    @staticmethod
    def _delete_stale_source_rows(
        cohort: Cohort,
        incoming_module_ids: set[str],
        incoming_homework_ids: set[str],
    ) -> None:
        Module.objects.filter(cohort=cohort, source_content_id__isnull=False).exclude(
            source_content_id__in=incoming_module_ids
        ).delete()
        Homework.objects.filter(course=cohort, source_content_id__isnull=False).exclude(
            source_content_id__in=incoming_homework_ids
        ).delete()


def _run_values(
    command: CurriculumImportCommand,
    *,
    manifest_checksum: str,
) -> dict[str, object]:
    return {
        "source_uuid": command.source_uuid,
        "source_stable_id": command.source_stable_id,
        "repository_owner": command.repository_owner,
        "repository_name": command.repository_name,
        "repository_branch": command.repository_branch,
        "commit_sha": command.commit_sha,
        "schema_version": command.source.schema_version,
        "parser_version": command.source.parser_version,
        "manifest_checksum": manifest_checksum,
    }


def _get_or_create_run(
    command: CurriculumImportCommand,
    manifest_checksum: str,
) -> CourseCurriculumImportRun:
    identity = {
        "source_uuid": command.source_uuid,
        "commit_sha": command.commit_sha,
        "parser_version": command.source.parser_version,
    }
    existing = CourseCurriculumImportRun.objects.filter(**identity).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            run = CourseCurriculumImportRun(
                **_run_values(command, manifest_checksum=manifest_checksum),
                state=CourseCurriculumImportRun.State.RECEIVED,
                diagnostics=[],
                counts={},
                started_at=timezone.now(),
            )
            _validate_model(run)
            run.save(force_insert=True)
            return run
    except IntegrityError:
        return CourseCurriculumImportRun.objects.get(**identity)


def _result_for_replay(
    command: CurriculumImportCommand,
    run: CourseCurriculumImportRun,
) -> CurriculumImportResult:
    course = Course.objects.filter(source_stable_id=command.source_stable_id).first()
    if course is None:
        raise CurriculumImportError("idempotent_projection_missing")
    content_ids = [
        source.content_id
        for source in command.source.cohorts
        if not source.is_implicit_legacy and source.content_id is not None
    ]
    cohort_by_content_id = {
        cohort.source_content_id: cohort
        for cohort in Cohort.objects.filter(course=course, source_content_id__in=content_ids)
    }
    if len(cohort_by_content_id) != len(content_ids):
        raise CurriculumImportError("idempotent_projection_missing")
    cohorts = tuple(cohort_by_content_id[content_id] for content_id in content_ids)
    return CurriculumImportResult(
        run=run,
        course=course,
        cohorts=cohorts,
        counts=MappingProxyType(dict(run.counts)),
        replayed=True,
    )


def _record_failure(
    run_id: UUID,
    error: CurriculumImportError,
    *,
    state: str,
) -> None:
    with transaction.atomic():
        run = CourseCurriculumImportRun.objects.get(pk=run_id)
        run.state = state
        run.diagnostics = [diagnostic.as_dict() for diagnostic in error.diagnostics]
        run.counts = {}
        run.finished_at = timezone.now()
        _validate_model(run)
        run.save(
            update_fields=(
                "state",
                "diagnostics",
                "counts",
                "finished_at",
                "updated_at",
            )
        )


def import_course_repository_curriculum(
    command: CurriculumImportCommand,
) -> CurriculumImportResult:
    """Atomically project one parsed source graph into source-managed rows."""

    if not isinstance(command, CurriculumImportCommand):
        raise CurriculumImportError("invalid_import_command")
    manifest_checksum = _manifest_checksum(command)
    run = _get_or_create_run(command, manifest_checksum)
    if run.manifest_checksum != manifest_checksum:
        raise CurriculumImportError("source_commit_checksum_conflict")
    expected_run_values = _run_values(command, manifest_checksum=manifest_checksum)
    if any(getattr(run, field) != value for field, value in expected_run_values.items()):
        raise CurriculumImportError("source_import_identity_conflict")
    if run.state == CourseCurriculumImportRun.State.SUCCEEDED:
        return _result_for_replay(command, run)

    try:
        with transaction.atomic():
            run = CourseCurriculumImportRun.objects.get(pk=run.pk)
            run.state = CourseCurriculumImportRun.State.APPLYING
            run.diagnostics = []
            run.counts = {}
            run.finished_at = None
            run.save(
                update_fields=(
                    "state",
                    "diagnostics",
                    "counts",
                    "finished_at",
                    "updated_at",
                )
            )
            course, cohorts, counts = _CurriculumImporter(command).apply()
            run.state = CourseCurriculumImportRun.State.SUCCEEDED
            run.diagnostics = []
            run.counts = dict(counts)
            run.finished_at = timezone.now()
            _validate_model(run)
            run.save(
                update_fields=(
                    "state",
                    "diagnostics",
                    "counts",
                    "finished_at",
                    "updated_at",
                )
            )
        return CurriculumImportResult(
            run=run,
            course=course,
            cohorts=cohorts,
            counts=counts,
            replayed=False,
        )
    except CurriculumImportError as error:
        _record_failure(
            run.pk,
            error,
            state=CourseCurriculumImportRun.State.REJECTED,
        )
        raise
    except (IntegrityError, ValidationError) as cause:
        error = CurriculumImportError("curriculum_import_constraint_failure")
        _record_failure(
            run.pk,
            error,
            state=CourseCurriculumImportRun.State.FAILED,
        )
        raise error from cause


__all__ = (
    "CurriculumImportCommand",
    "CurriculumImportDiagnostic",
    "CurriculumImportError",
    "CurriculumImportResult",
    "import_course_repository_curriculum",
)
