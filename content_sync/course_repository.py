"""Pure parser for the version-one course repository source contract.

The parser deliberately knows nothing about Django, persistence, GitHub, or answer
decryption.  Its input is a commit-pinned repository snapshot represented as POSIX
paths and bytes; its output is an immutable command graph for a later import service.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import posixpath
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Never
from urllib.parse import urlsplit
from uuid import UUID

import yaml
from yaml.events import (
    AliasEvent,
    CollectionStartEvent,
    DocumentStartEvent,
    ScalarEvent,
)

from courses.services.curriculum_source import (
    AnswerEnvelope,
    CohortSource,
    CourseProgressionStepSource,
    CourseRepositorySource,
    CourseSource,
    CurriculumFlowSource,
    HomeworkFormSource,
    HomeworkOptionSource,
    HomeworkQuestionSource,
    HomeworkSource,
    HomeworkSummarySource,
    LessonCodeSource,
    LessonMetadata,
    ModuleFlowSource,
    ModuleSource,
    ProjectFlowSource,
    SyllabusEntrySource,
    UnitSource,
)

SCHEMA_VERSION = 1
PARSER_VERSION = "course-repository-v1"

_SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT_SHA = re.compile(r"[0-9a-f]{40}")
_URL_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
_BASE64URL = re.compile(r"[A-Za-z0-9_-]+")
_GITHUB_NAV_BLOCK = re.compile(
    r"[\r\n]*<!-- nav:start -->.*?<!-- nav:end -->[\r\n]*",
    re.DOTALL,
)
_PLAINTEXT_ANSWER_KEYS = frozenset(
    {
        "answer_key",
        "answer_value",
        "correct_answer",
        "plaintext_answer",
        "solution",
    }
)


@dataclass(frozen=True, slots=True)
class CourseRepositoryLimits:
    max_files: int = 5_000
    max_total_bytes: int = 100_000_000
    max_file_bytes: int = 8_000_000
    max_yaml_file_bytes: int = 512_000
    max_yaml_depth: int = 32
    max_yaml_nodes: int = 50_000
    max_string_chars: int = 100_000
    max_list_items: int = 1_000
    max_mapping_items: int = 1_000
    max_path_chars: int = 512
    max_diagnostics: int = 25
    max_site_description_chars: int = 4_000


DEFAULT_LIMITS = CourseRepositoryLimits()

# The website description a course repository publishes for itself.  Its only job is to
# be this site's copy, which is why the README is never consulted.
SITE_DESCRIPTION_PATH = "SITE.md"

# A description that still looks like a README is a mistake worth refusing loudly: a
# centred HTML banner, a badge block, or a contributors roll never belongs in catalogue
# copy.  These are shapes, not wording, so they do not constrain what an author writes.
_README_SHAPED_DESCRIPTION = (
    re.compile(r"<p\s+align\s*=", re.IGNORECASE),
    re.compile(r"<img\s", re.IGNORECASE),
    re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\("),
    re.compile(r"!\[[^\]]*\]\(https://img\.shields\.io"),
    re.compile(r"^#{1,6}\s*contributors\b", re.IGNORECASE | re.MULTILINE),
)


@dataclass(frozen=True, slots=True)
class CourseRepositoryDiagnostic:
    code: str
    source_path: str
    pointer: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "source_path": self.source_path,
            "pointer": self.pointer,
        }


class CourseRepositoryValidationError(ValueError):
    """A validation failure containing bounded, source-safe diagnostics."""

    def __init__(self, code: str, source_path: str = ".", pointer: str = "") -> None:
        diagnostic = CourseRepositoryDiagnostic(
            code=code[:128],
            source_path=(source_path or ".")[:512],
            pointer=pointer[:512],
        )
        self.diagnostics = (diagnostic,)
        location = f"{diagnostic.source_path}{diagnostic.pointer}"
        super().__init__(f"{location}: {diagnostic.code}")


class _UniqueKeySafeLoader(yaml.SafeLoader):
    pass


def _construct_unique_mapping(
    loader: _UniqueKeySafeLoader,
    node: yaml.nodes.MappingNode,
    deep: bool = False,
) -> dict[object, object]:
    mapping: dict[object, object] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError as error:
            raise yaml.YAMLError("mapping keys must be scalar") from error
        if duplicate:
            raise yaml.YAMLError("duplicate mapping key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeySafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


def _fail(code: str, path: str = ".", pointer: str = "") -> Never:
    raise CourseRepositoryValidationError(code, path, pointer)


def _validate_repository_path(path: object, *, limits: CourseRepositoryLimits) -> str:
    if not isinstance(path, str) or not path or len(path) > limits.max_path_chars:
        _fail("invalid_repository_path")
    if path != path.strip() or "\\" in path or "\x00" in path:
        _fail("invalid_repository_path", path)
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        _fail("invalid_repository_path", path)
    if path.startswith("/") or _URL_SCHEME.match(path):
        _fail("invalid_repository_path", path)
    pure = PurePosixPath(path)
    if pure.as_posix() != path or any(part in {"", ".", ".."} for part in pure.parts):
        _fail("invalid_repository_path", path)
    return path


def _validated_snapshot(
    snapshot: Mapping[str, bytes], *, limits: CourseRepositoryLimits
) -> dict[str, bytes]:
    if not isinstance(snapshot, Mapping):
        _fail("snapshot_mapping_required")
    if len(snapshot) > limits.max_files:
        _fail("file_count_limit_exceeded")
    result: dict[str, bytes] = {}
    folded_paths: dict[str, str] = {}
    total_bytes = 0
    for raw_path, raw in snapshot.items():
        path = _validate_repository_path(raw_path, limits=limits)
        if not isinstance(raw, bytes):
            _fail("file_bytes_required", path)
        if len(raw) > limits.max_file_bytes:
            _fail("file_size_limit_exceeded", path)
        total_bytes += len(raw)
        if total_bytes > limits.max_total_bytes:
            _fail("repository_size_limit_exceeded")
        folded = path.casefold()
        prior = folded_paths.get(folded)
        if prior is not None and prior != path:
            _fail("case_colliding_paths", path)
        folded_paths[folded] = path
        result[path] = raw
    return result


def _decode_utf8(raw: bytes, *, path: str, limits: CourseRepositoryLimits) -> str:
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        _fail("utf8_required", path)
    if len(value) > limits.max_string_chars:
        _fail("string_size_limit_exceeded", path)
    return value


def _validate_loaded_value(
    value: object,
    *,
    path: str,
    pointer: str,
    limits: CourseRepositoryLimits,
    depth: int = 0,
) -> None:
    if depth > limits.max_yaml_depth:
        _fail("yaml_depth_limit_exceeded", path, pointer)
    if isinstance(value, str):
        if len(value) > limits.max_string_chars:
            _fail("string_size_limit_exceeded", path, pointer)
        return
    if value is None or isinstance(value, (bool, int, float, date, datetime)):
        return
    if isinstance(value, list):
        if len(value) > limits.max_list_items:
            _fail("list_size_limit_exceeded", path, pointer)
        for index, item in enumerate(value):
            _validate_loaded_value(
                item,
                path=path,
                pointer=f"{pointer}/{index}",
                limits=limits,
                depth=depth + 1,
            )
        return
    if isinstance(value, dict):
        if len(value) > limits.max_mapping_items:
            _fail("mapping_size_limit_exceeded", path, pointer)
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                _fail("invalid_mapping_key", path, pointer)
            _validate_loaded_value(
                item,
                path=path,
                pointer=f"{pointer}/{key}",
                limits=limits,
                depth=depth + 1,
            )
        return
    _fail("unsupported_yaml_value", path, pointer)


def _load_yaml_mapping(raw: bytes, *, path: str, limits: CourseRepositoryLimits) -> dict[str, Any]:
    if len(raw) > limits.max_yaml_file_bytes:
        _fail("yaml_file_size_limit_exceeded", path)
    text = _decode_utf8(raw, path=path, limits=limits)
    try:
        depth = 0
        nodes = 0
        documents = 0
        for event in yaml.parse(text, Loader=yaml.SafeLoader):
            if isinstance(event, DocumentStartEvent):
                documents += 1
                if documents > 1:
                    raise yaml.YAMLError("one document is required")
            if isinstance(event, AliasEvent):
                raise yaml.YAMLError("aliases are not supported")
            if isinstance(event, (CollectionStartEvent, ScalarEvent)):
                nodes += 1
                if event.anchor is not None or event.tag is not None:
                    raise yaml.YAMLError("anchors and explicit tags are not supported")
                if nodes > limits.max_yaml_nodes:
                    raise yaml.YAMLError("node count exceeded")
            if isinstance(event, CollectionStartEvent):
                depth += 1
                if depth > limits.max_yaml_depth:
                    raise yaml.YAMLError("depth exceeded")
            elif isinstance(event, yaml.events.CollectionEndEvent):
                depth -= 1
        value = yaml.load(text, Loader=_UniqueKeySafeLoader)
    except yaml.YAMLError:
        _fail("invalid_or_unsafe_yaml", path)
    if not isinstance(value, dict):
        _fail("yaml_mapping_required", path)
    _validate_loaded_value(value, path=path, pointer="", limits=limits)
    return value


def _strict_mapping(
    value: object,
    *,
    path: str,
    pointer: str,
    allowed: frozenset[str],
    required: frozenset[str],
    ignore_unknown: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        _fail("mapping_required", path, pointer)
    unknown = sorted(set(value) - allowed)
    if unknown:
        if ignore_unknown:
            value = {key: item for key, item in value.items() if key in allowed}
        else:
            key = unknown[0]
            code = (
                "plaintext_answer_not_allowed" if key in _PLAINTEXT_ANSWER_KEYS else "unknown_key"
            )
            _fail(code, path, f"{pointer}/{key}")
    missing = sorted(required - set(value))
    if missing:
        _fail("required_key_missing", path, f"{pointer}/{missing[0]}")
    return value


def _schema(mapping: Mapping[str, Any], *, path: str) -> None:
    if (
        type(mapping.get("schema_version")) is not int
        or mapping["schema_version"] != SCHEMA_VERSION
    ):
        _fail("unsupported_schema_version", path, "/schema_version")


def _string(
    value: object,
    *,
    path: str,
    pointer: str,
    minimum: int = 1,
    maximum: int = 10_000,
) -> str:
    if not isinstance(value, str) or not minimum <= len(value) <= maximum:
        _fail("invalid_string", path, pointer)
    return value


def _boolean(value: object, *, path: str, pointer: str) -> bool:
    if type(value) is not bool:
        _fail("boolean_required", path, pointer)
    return value


def _integer(value: object, *, path: str, pointer: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        _fail("invalid_integer", path, pointer)
    return value


def _slug(value: object, *, path: str, pointer: str, maximum: int = 100) -> str:
    result = _string(value, path=path, pointer=pointer, maximum=maximum)
    if _SLUG.fullmatch(result) is None:
        _fail("invalid_slug", path, pointer)
    return result


def _content_id(value: object, *, path: str, pointer: str) -> str:
    result = _string(value, path=path, pointer=pointer, maximum=255)
    try:
        parsed = UUID(result)
    except ValueError:
        # Compound ID: slug segments namespaced by the course slug, e.g.
        # "ai-dev-tools-zoomcamp/2026/02-development/hw02/reflection".
        if any(_SLUG.fullmatch(segment) is None for segment in result.split("/")):
            _fail("invalid_content_id", path, pointer)
        return result
    if str(parsed) != result:
        _fail("invalid_content_id", path, pointer)
    return result


def _https_url(value: object, *, path: str, pointer: str) -> str:
    result = _string(value, path=path, pointer=pointer, maximum=2_048)
    parsed = urlsplit(result)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        _fail("invalid_https_url", path, pointer)
    return result


def _date(value: object, *, path: str, pointer: str) -> date:
    if isinstance(value, datetime):
        _fail("date_required", path, pointer)
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value)
        except ValueError:
            pass
    _fail("date_required", path, pointer)


def _datetime(value: object, *, path: str, pointer: str) -> datetime:
    result: datetime
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            _fail("datetime_required", path, pointer)
    else:
        _fail("datetime_required", path, pointer)
    if result.tzinfo is None or result.utcoffset() is None:
        _fail("timezone_required", path, pointer)
    return result


def _sequence(value: object, *, path: str, pointer: str, minimum: int = 0) -> list[Any]:
    if not isinstance(value, list) or len(value) < minimum:
        _fail("list_required", path, pointer)
    return value


def _course_progression(
    value: object,
    *,
    path: str,
    pointer: str,
) -> tuple[CourseProgressionStepSource, ...]:
    """Parse the three source-authored scenes used on a family landing page."""

    items = _sequence(value, path=path, pointer=pointer, minimum=3)
    if len(items) != 3:
        _fail("progression_three_steps_required", path, pointer)
    steps = []
    for index, value in enumerate(items):
        item_pointer = f"{pointer}/{index}"
        item = _strict_mapping(
            value,
            path=path,
            pointer=item_pointer,
            allowed=frozenset({"heading", "description"}),
            required=frozenset({"heading", "description"}),
        )
        steps.append(
            CourseProgressionStepSource(
                heading=_string(
                    item["heading"],
                    path=path,
                    pointer=f"{item_pointer}/heading",
                    maximum=120,
                ),
                description=_string(
                    item["description"],
                    path=path,
                    pointer=f"{item_pointer}/description",
                    maximum=500,
                ),
            )
        )
    return tuple(steps)


def _course_syllabus(
    mapping: Mapping[str, Any], *, path: str
) -> tuple[SyllabusEntrySource, ...] | None:
    if "syllabus" not in mapping:
        return None
    entries = []
    bindings = set()
    for index, value in enumerate(_sequence(mapping["syllabus"], path=path, pointer="/syllabus")):
        pointer = f"/syllabus/{index}"
        item = _strict_mapping(
            value,
            path=path,
            pointer=pointer,
            allowed=frozenset({"title", "summary", "slug", "project"}),
            required=frozenset({"title"}),
        )
        if "slug" in item and "project" in item:
            _fail("syllabus_multiple_bindings", path, pointer)
        refs = {}
        for key in ("slug", "project"):
            if key in item:
                ref = _slug(item[key], path=path, pointer=f"{pointer}/{key}")
                if (key, ref) in bindings:
                    _fail("duplicate_syllabus_binding", path, f"{pointer}/{key}")
                bindings.add((key, ref))
                refs[key] = ref
        title = _string(item["title"], path=path, pointer=f"{pointer}/title", maximum=200).strip()
        if not title:
            _fail("invalid_string", path, f"{pointer}/title")
        entries.append(
            SyllabusEntrySource(
                title=title,
                summary=(
                    _string(item["summary"], path=path, pointer=f"{pointer}/summary", maximum=500)
                    if "summary" in item
                    else ""
                ),
                **refs,
            )
        )
    return tuple(entries)


def _homework_summaries(
    value: object,
    *,
    path: str,
    pointer: str,
) -> tuple[HomeworkSummarySource, ...]:
    """Parse source-owned summaries for legacy homework-backed syllabus rows."""

    items = _sequence(value, path=path, pointer=pointer, minimum=1)
    summaries = []
    slugs: set[str] = set()
    for index, value in enumerate(items):
        item_pointer = f"{pointer}/{index}"
        item = _strict_mapping(
            value,
            path=path,
            pointer=item_pointer,
            allowed=frozenset({"slug", "summary"}),
            required=frozenset({"slug", "summary"}),
        )
        slug = _slug(item["slug"], path=path, pointer=f"{item_pointer}/slug")
        if slug in slugs:
            _fail("duplicate_homework_summary_slug", path, f"{item_pointer}/slug")
        slugs.add(slug)
        summaries.append(
            HomeworkSummarySource(
                slug=slug,
                summary=_string(
                    item["summary"],
                    path=path,
                    pointer=f"{item_pointer}/summary",
                    maximum=500,
                ),
            )
        )
    return tuple(summaries)


def _referenced_path(
    value: object,
    *,
    path: str,
    pointer: str,
    snapshot: Mapping[str, bytes],
    limits: CourseRepositoryLimits,
    suffix: str,
) -> str:
    result = _string(value, path=path, pointer=pointer, maximum=limits.max_path_chars)
    _validate_repository_path(result, limits=limits)
    if PurePosixPath(result).suffix != suffix:
        _fail("invalid_source_extension", path, pointer)
    if result not in snapshot:
        _fail("source_path_missing", path, pointer)
    return result


def _relative_source_path(
    value: object,
    *,
    manifest_path: str,
    pointer: str,
    snapshot: Mapping[str, bytes],
    limits: CourseRepositoryLimits,
    suffix: str,
    beside_manifest: bool = False,
) -> str:
    relative = _string(value, path=manifest_path, pointer=pointer, maximum=limits.max_path_chars)
    _validate_repository_path(relative, limits=limits)
    relative_path = PurePosixPath(relative)
    if len(relative_path.parts) == 0 or (beside_manifest and len(relative_path.parts) != 1):
        _fail("invalid_relative_source_path", manifest_path, pointer)
    resolved = (PurePosixPath(manifest_path).parent / relative_path).as_posix()
    if PurePosixPath(resolved).suffix != suffix or resolved not in snapshot:
        _fail("source_path_missing", manifest_path, pointer)
    return resolved


def _relative_source_reference(
    value: object,
    *,
    source_path: str,
    pointer: str,
    snapshot: Mapping[str, bytes],
    limits: CourseRepositoryLimits,
) -> str:
    """Resolve a safe Markdown-relative reference inside the snapshot."""

    relative = _string(value, path=source_path, pointer=pointer, maximum=limits.max_path_chars)
    if (
        relative != relative.strip()
        or "\\" in relative
        or "\x00" in relative
        or relative.startswith("/")
        or _URL_SCHEME.match(relative)
        or any(ord(character) < 32 or ord(character) == 127 for character in relative)
    ):
        _fail("invalid_repository_path", source_path, pointer)
    resolved = posixpath.normpath(
        (PurePosixPath(source_path).parent / PurePosixPath(relative)).as_posix()
    )
    if resolved == "." or resolved.startswith("../"):
        _fail("invalid_repository_path", source_path, pointer)
    if resolved not in snapshot:
        _fail("source_path_missing", source_path, pointer)
    return resolved


def _strip_github_nav_block(markdown: str) -> str:
    """Remove the GitHub-only prev/next block; the website renders its own navigation.

    Blocks and the blank lines around them are replaced by a single blank line, so
    text on either side stays separated. The result ends with exactly one newline,
    and Markdown without a block is returned untouched.
    """

    if _GITHUB_NAV_BLOCK.search(markdown) is None:
        return markdown
    stripped = _GITHUB_NAV_BLOCK.sub("\n\n", markdown)
    return stripped.strip("\r\n") + "\n"


def _parse_lesson_frontmatter(
    raw: str,
    *,
    source_path: str,
    snapshot: Mapping[str, bytes],
    limits: CourseRepositoryLimits,
) -> tuple[str, LessonMetadata]:
    """Extract the lesson metadata block and return body Markdown.

    Frontmatter keys outside ``allowed`` are dropped rather than rejected: a
    course repository can add editorial fields (e.g. site navigation hints)
    that this importer has no use for yet, and one such field must not take
    the whole repository's pull down.
    """

    lines = raw.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return _strip_github_nav_block(raw), LessonMetadata()

    closing_index: int | None = None
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            closing_index = index
            break
    if closing_index is None:
        _fail("lesson_frontmatter_unclosed", source_path)

    frontmatter_text = "".join(lines[1:closing_index]).encode("utf-8")
    mapping = _strict_mapping(
        _load_yaml_mapping(frontmatter_text, path=source_path, limits=limits),
        path=source_path,
        pointer="/frontmatter",
        allowed=frozenset({"video_url", "code", "video_duration_seconds"}),
        required=frozenset(),
        ignore_unknown=True,
    )

    video_url: str | None = None
    if "video_url" in mapping:
        raw_video_url = mapping["video_url"]
        if raw_video_url is None or (isinstance(raw_video_url, str) and not raw_video_url.strip()):
            video_url = None
        else:
            video_url = _https_url(raw_video_url, path=source_path, pointer="/video_url")
            hostname = (urlsplit(video_url).hostname or "").casefold()
            if hostname not in {
                "youtube.com",
                "www.youtube.com",
                "m.youtube.com",
                "youtu.be",
                "drive.google.com",
            }:
                _fail("lesson_video_url_invalid", source_path, "/video_url")

    code_sources: list[LessonCodeSource] = []
    if "code" in mapping:
        for index, raw_code in enumerate(
            _sequence(mapping["code"], path=source_path, pointer="/code")
        ):
            pointer = f"/code/{index}"
            code = _strict_mapping(
                raw_code,
                path=source_path,
                pointer=pointer,
                allowed=frozenset({"label", "path"}),
                required=frozenset({"label", "path"}),
            )
            code_sources.append(
                LessonCodeSource(
                    label=_string(code["label"], path=source_path, pointer=f"{pointer}/label"),
                    source_path=_relative_source_reference(
                        code["path"],
                        source_path=source_path,
                        pointer=f"{pointer}/path",
                        snapshot=snapshot,
                        limits=limits,
                    ),
                )
            )

    video_duration_seconds: int | None = None
    if "video_duration_seconds" in mapping:
        value = mapping["video_duration_seconds"]
        # Bounded: a positive whole number of seconds, at most a day.
        if type(value) is not int or not 0 < value <= 86_400:
            _fail("lesson_video_duration_invalid", source_path, "/video_duration_seconds")
        if video_url is None:
            _fail("lesson_video_duration_without_video", source_path, "/video_duration_seconds")
        video_duration_seconds = value

    body = "".join(lines[closing_index + 1 :]).lstrip("\n")
    return _strip_github_nav_block(body), LessonMetadata(
        video_url=video_url,
        code=tuple(code_sources),
        video_duration_seconds=video_duration_seconds,
    )


class _Parser:
    def __init__(
        self,
        snapshot: Mapping[str, bytes],
        *,
        commit_sha: str | None,
        limits: CourseRepositoryLimits,
    ) -> None:
        self.limits = limits
        self.snapshot = _validated_snapshot(snapshot, limits=limits)
        if commit_sha is not None and _COMMIT_SHA.fullmatch(commit_sha) is None:
            _fail("source_commit_invalid")
        self.commit_sha = commit_sha
        self.content_ids: dict[str, tuple[str, str]] = {}

    def parse(self) -> CourseRepositorySource:
        self._validate_manifest_placement()
        if "course.yaml" not in self.snapshot:
            _fail("course_manifest_missing", "course.yaml")
        course = self._parse_course()
        modules = tuple(self._parse_module(path) for path in self._module_manifest_paths())
        module_slugs: set[tuple[tuple[str, ...], str]] = set()
        for module in modules:
            parts = PurePosixPath(module.source_path).parts
            scope = parts[:2] if parts[:1] == ("cohorts",) else ("shared",)
            identity = (scope, module.slug)
            if identity in module_slugs:
                _fail("duplicate_module_slug", module.source_path, "/slug")
            module_slugs.add(identity)
        module_by_path = {module.source_path: module for module in modules}
        homeworks = tuple(
            self._parse_homework(path, course_slug=course.slug)
            for path in self._homework_manifest_paths()
        )
        homework_by_path = {homework.source_path: homework for homework in homeworks}
        explicit_cohort_paths = self._cohort_manifest_paths()
        cohorts = [
            self._parse_cohort(
                path,
                course=course,
                module_by_path=module_by_path,
                homework_by_path=homework_by_path,
            )
            for path in explicit_cohort_paths
        ]
        explicit_identifiers = {cohort.identifier for cohort in cohorts}
        for identifier in self._cohort_directory_identifiers():
            if identifier in explicit_identifiers:
                continue
            cohorts.append(
                CohortSource(
                    identifier=identifier,
                    format="legacy",
                    source_path=None,
                    content_id=None,
                    course_slug=course.slug,
                    legacy_slug=None,
                    year=None,
                    title=None,
                    description=None,
                    published=None,
                    start_date=None,
                    end_date=None,
                    flow=(),
                    is_implicit_legacy=True,
                )
            )
        legacy_slugs: set[str] = set()
        for cohort in cohorts:
            if cohort.legacy_slug is None:
                continue
            if cohort.legacy_slug in legacy_slugs:
                _fail("duplicate_legacy_slug", cohort.source_path or ".", "/legacy_slug")
            legacy_slugs.add(cohort.legacy_slug)
        self._validate_homework_references(cohorts, homeworks)
        return CourseRepositorySource(
            schema_version=SCHEMA_VERSION,
            parser_version=PARSER_VERSION,
            commit_sha=self.commit_sha,
            course=course,
            cohorts=tuple(sorted(cohorts, key=lambda cohort: cohort.identifier)),
            modules=modules,
            homeworks=homeworks,
        )

    def _validate_manifest_placement(self) -> None:
        for path in self.snapshot:
            parts = PurePosixPath(path).parts
            name = parts[-1]
            valid = True
            if name == "course.yaml":
                valid = parts == ("course.yaml",)
            elif name == "module.yaml":
                valid = (len(parts) == 2 and parts[0] != "cohorts") or (
                    len(parts) == 4 and parts[0] == "cohorts"
                )
            elif name == "cohort.yaml":
                valid = len(parts) == 3 and parts[0] == "cohorts"
            elif name == "homework.yaml":
                valid = len(parts) == 4 and parts[0] == "cohorts"
            if not valid:
                _fail("manifest_path_invalid", path)

    def _register_content_id(self, value: str, *, kind: str, path: str, pointer: str) -> None:
        prior = self.content_ids.get(value)
        if prior is not None:
            _fail("duplicate_content_id", path, pointer)
        self.content_ids[value] = (kind, path)

    def _module_manifest_paths(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                path
                for path in self.snapshot
                if PurePosixPath(path).name == "module.yaml"
                and (
                    (
                        len(PurePosixPath(path).parts) == 2
                        and PurePosixPath(path).parts[0] != "cohorts"
                    )
                    or (
                        len(PurePosixPath(path).parts) == 4
                        and PurePosixPath(path).parts[0] == "cohorts"
                    )
                )
            )
        )

    def _cohort_manifest_paths(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                path
                for path in self.snapshot
                if len(PurePosixPath(path).parts) == 3
                and PurePosixPath(path).parts[0] == "cohorts"
                and PurePosixPath(path).name == "cohort.yaml"
            )
        )

    def _homework_manifest_paths(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                path
                for path in self.snapshot
                if len(PurePosixPath(path).parts) == 4
                and PurePosixPath(path).parts[0] == "cohorts"
                and PurePosixPath(path).name == "homework.yaml"
            )
        )

    def _cohort_directory_identifiers(self) -> tuple[str, ...]:
        identifiers: set[str] = set()
        for path in self.snapshot:
            parts = PurePosixPath(path).parts
            if len(parts) < 3 or parts[0] != "cohorts":
                continue
            identifier = _slug(parts[1], path=path, pointer="/identifier", maximum=80)
            identifiers.add(identifier)
        return tuple(sorted(identifiers))

    def _parse_course(self) -> CourseSource:
        path = "course.yaml"
        mapping = _strict_mapping(
            _load_yaml_mapping(self.snapshot[path], path=path, limits=self.limits),
            path=path,
            pointer="",
            allowed=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "slug",
                    "title",
                    "description_path",
                    "starting_point",
                    "project_summary",
                    "prerequisites",
                    "progression",
                    "homework_summaries",
                    "syllabus",
                    "outcome",
                    "repository_url",
                    "docs_url",
                    "faq_url",
                    "hashtag",
                    "published",
                }
            ),
            required=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "slug",
                    "title",
                    "outcome",
                    "repository_url",
                    "docs_url",
                    "faq_url",
                    "hashtag",
                    "published",
                }
            ),
        )
        _schema(mapping, path=path)
        # ``description_path`` survives only as a redundant declaration of the one path
        # this parser reads.  Letting it name any file is what allowed ``README.md`` to
        # become a course description; naming anything but ``SITE.md`` now fails closed.
        declared = mapping.get("description_path")
        if declared is not None and declared != SITE_DESCRIPTION_PATH:
            _fail("course_description_path_not_site_md", path, "/description_path")
        content_id = _content_id(mapping["content_id"], path=path, pointer="/content_id")
        self._register_content_id(content_id, kind="course", path=path, pointer="/content_id")
        description, description_source_path = self._parse_site_description()
        hashtag = _string(mapping["hashtag"], path=path, pointer="/hashtag", maximum=100)
        if hashtag.startswith("#") or re.fullmatch(r"[A-Za-z0-9_]+", hashtag) is None:
            _fail("invalid_hashtag", path, "/hashtag")
        return CourseSource(
            content_id=content_id,
            slug=_slug(mapping["slug"], path=path, pointer="/slug"),
            title=_string(mapping["title"], path=path, pointer="/title", maximum=200),
            description=description,
            description_source_path=description_source_path,
            starting_point=(
                _string(mapping["starting_point"], path=path, pointer="/starting_point")
                if "starting_point" in mapping
                else None
            ),
            project_summary=(
                _string(mapping["project_summary"], path=path, pointer="/project_summary")
                if "project_summary" in mapping
                else None
            ),
            prerequisites=(
                _string(mapping["prerequisites"], path=path, pointer="/prerequisites")
                if "prerequisites" in mapping
                else None
            ),
            progression=(
                _course_progression(mapping["progression"], path=path, pointer="/progression")
                if "progression" in mapping
                else None
            ),
            syllabus=_course_syllabus(mapping, path=path),
            homework_summaries=(
                _homework_summaries(
                    mapping["homework_summaries"],
                    path=path,
                    pointer="/homework_summaries",
                )
                if "homework_summaries" in mapping
                else ()
            ),
            outcome=_string(mapping["outcome"], path=path, pointer="/outcome"),
            repository_url=_https_url(
                mapping["repository_url"], path=path, pointer="/repository_url"
            ),
            docs_url=_https_url(mapping["docs_url"], path=path, pointer="/docs_url"),
            faq_url=_https_url(mapping["faq_url"], path=path, pointer="/faq_url"),
            hashtag=hashtag,
            published=_boolean(mapping["published"], path=path, pointer="/published"),
            source_path=path,
        )

    def _parse_site_description(self) -> tuple[str | None, str | None]:
        """Return the website description a repository publishes in ``SITE.md``.

        ``SITE.md`` exists to be the website's copy, so it is the only source for a
        course description.  ``README.md`` is deliberately not read, not even as a
        fallback: the READMEs of these repositories open with centred HTML banners and
        badge tables, and importing one wrote 13,000-19,000 characters of GitHub-shaped
        markup over three families' curated text.

        A repository without ``SITE.md`` yields ``None``, which the importer treats as
        "leave the stored description alone".  That is the permanent behaviour for the
        families whose copy is curated rather than repository-authored, not a
        transitional fallback.
        """

        if SITE_DESCRIPTION_PATH not in self.snapshot:
            return None, None
        description = _decode_utf8(
            self.snapshot[SITE_DESCRIPTION_PATH],
            path=SITE_DESCRIPTION_PATH,
            limits=self.limits,
        ).strip()
        if not description:
            _fail("site_description_empty", SITE_DESCRIPTION_PATH)
        if len(description) > self.limits.max_site_description_chars:
            _fail("site_description_too_long", SITE_DESCRIPTION_PATH)
        for pattern in _README_SHAPED_DESCRIPTION:
            if pattern.search(description):
                _fail("site_description_readme_shaped", SITE_DESCRIPTION_PATH)
        return description, SITE_DESCRIPTION_PATH

    def _parse_module(self, path: str) -> ModuleSource:
        mapping = _strict_mapping(
            _load_yaml_mapping(self.snapshot[path], path=path, limits=self.limits),
            path=path,
            pointer="",
            allowed=frozenset(
                {"schema_version", "content_id", "slug", "title", "summary", "units"}
            ),
            required=frozenset({"schema_version", "content_id", "title", "units"}),
        )
        _schema(mapping, path=path)
        content_id = _content_id(mapping["content_id"], path=path, pointer="/content_id")
        self._register_content_id(content_id, kind="module", path=path, pointer="/content_id")
        module_slug = _slug(
            PurePosixPath(path).parent.name,
            path=path,
            pointer="/slug",
        )
        if "slug" in mapping:
            configured_slug = _slug(mapping["slug"], path=path, pointer="/slug")
            if configured_slug != module_slug:
                _fail("module_slug_path_mismatch", path, "/slug")
        units: list[UnitSource] = []
        unit_ids: set[str] = set()
        unit_slugs: set[str] = set()
        unit_paths: set[str] = set()
        for index, raw_unit in enumerate(
            _sequence(mapping["units"], path=path, pointer="/units", minimum=1)
        ):
            pointer = f"/units/{index}"
            unit = _strict_mapping(
                raw_unit,
                path=path,
                pointer=pointer,
                allowed=frozenset({"content_id", "slug", "title", "path"}),
                required=frozenset({"content_id", "title", "path"}),
            )
            unit_id = _content_id(unit["content_id"], path=path, pointer=f"{pointer}/content_id")
            source_path = _relative_source_path(
                unit["path"],
                manifest_path=path,
                pointer=f"{pointer}/path",
                snapshot=self.snapshot,
                limits=self.limits,
                suffix=".md",
            )
            unit_slug = _slug(
                PurePosixPath(source_path).stem,
                path=path,
                pointer=f"{pointer}/slug",
            )
            if "slug" in unit:
                configured_slug = _slug(unit["slug"], path=path, pointer=f"{pointer}/slug")
                if configured_slug != unit_slug:
                    _fail("unit_slug_path_mismatch", path, f"{pointer}/slug")
            if unit_id in unit_ids or unit_slug in unit_slugs:
                _fail("duplicate_unit_id_or_slug", path, pointer)
            unit_ids.add(unit_id)
            unit_slugs.add(unit_slug)
            self._register_content_id(
                unit_id, kind="unit", path=path, pointer=f"{pointer}/content_id"
            )
            if source_path in unit_paths:
                _fail("duplicate_unit_source", path, f"{pointer}/path")
            unit_paths.add(source_path)
            raw_markdown = _decode_utf8(
                self.snapshot[source_path], path=source_path, limits=self.limits
            )
            markdown, metadata = _parse_lesson_frontmatter(
                raw_markdown,
                source_path=source_path,
                snapshot=self.snapshot,
                limits=self.limits,
            )
            units.append(
                UnitSource(
                    content_id=unit_id,
                    slug=unit_slug,
                    title=_string(
                        unit["title"], path=path, pointer=f"{pointer}/title", maximum=200
                    ),
                    source_path=source_path,
                    markdown=markdown,
                    metadata=metadata,
                )
            )
        return ModuleSource(
            content_id=content_id,
            slug=module_slug,
            title=_string(mapping["title"], path=path, pointer="/title", maximum=200),
            summary=(
                _string(mapping["summary"], path=path, pointer="/summary", maximum=500)
                if "summary" in mapping
                else ""
            ),
            source_path=path,
            units=tuple(units),
        )

    def _parse_answer_envelope(
        self,
        value: object,
        *,
        path: str,
        pointer: str,
        course_slug: str,
        homework_slug: str,
        question_id: str,
    ) -> AnswerEnvelope:
        answer = _strict_mapping(
            value,
            path=path,
            pointer=pointer,
            allowed=frozenset(
                {
                    "version",
                    "algorithm",
                    "kdf",
                    "key_id",
                    "salt",
                    "nonce",
                    "ciphertext",
                    "context_sha256",
                }
            ),
            required=frozenset(
                {
                    "version",
                    "algorithm",
                    "kdf",
                    "key_id",
                    "salt",
                    "nonce",
                    "ciphertext",
                    "context_sha256",
                }
            ),
        )
        if type(answer["version"]) is not int or answer["version"] != 1:
            _fail("invalid_answer_envelope", path, f"{pointer}/version")
        for key, expected in (("algorithm", "A256GCM"), ("kdf", "HKDF-SHA256")):
            if answer[key] != expected:
                _fail("invalid_answer_envelope", path, f"{pointer}/{key}")
        _slug(answer["key_id"], path=path, pointer=f"{pointer}/key_id", maximum=100)
        for key, size in (("salt", 32), ("nonce", 12)):
            encoded = _string(answer[key], path=path, pointer=f"{pointer}/{key}", maximum=256)
            if _BASE64URL.fullmatch(encoded) is None:
                _fail("invalid_answer_envelope", path, f"{pointer}/{key}")
            try:
                decoded = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            except (ValueError, binascii.Error):
                _fail("invalid_answer_envelope", path, f"{pointer}/{key}")
            if len(decoded) != size:
                _fail("invalid_answer_envelope", path, f"{pointer}/{key}")
        ciphertext = _string(
            answer["ciphertext"], path=path, pointer=f"{pointer}/ciphertext", maximum=100_000
        )
        if _BASE64URL.fullmatch(ciphertext) is None:
            _fail("invalid_answer_envelope", path, f"{pointer}/ciphertext")
        try:
            ciphertext_bytes = base64.urlsafe_b64decode(ciphertext + "=" * (-len(ciphertext) % 4))
        except (ValueError, binascii.Error):
            _fail("invalid_answer_envelope", path, f"{pointer}/ciphertext")
        if len(ciphertext_bytes) < 16:
            _fail("invalid_answer_envelope", path, f"{pointer}/ciphertext")
        context = f"dtc-homework-answer:v1\0{course_slug}\0{homework_slug}\0{question_id}".encode()
        expected_context = hashlib.sha256(context).hexdigest()
        context_sha256 = _string(
            answer["context_sha256"],
            path=path,
            pointer=f"{pointer}/context_sha256",
            maximum=64,
        )
        if _SHA256.fullmatch(context_sha256) is None or context_sha256 != expected_context:
            _fail("answer_context_mismatch", path, f"{pointer}/context_sha256")
        frozen = {key: answer[key] for key in answer}
        return MappingProxyType(frozen)

    def _parse_homework(
        self,
        path: str,
        *,
        course_slug: str,
        schema_versions: frozenset[int] = frozenset({SCHEMA_VERSION}),
    ) -> HomeworkSource:
        mapping = _strict_mapping(
            _load_yaml_mapping(self.snapshot[path], path=path, limits=self.limits),
            path=path,
            pointer="",
            allowed=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "slug",
                    "title",
                    "instructions_path",
                    "due_at",
                    "opens_at",
                    "initial_state",
                    "form",
                    "questions",
                }
            ),
            required=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "slug",
                    "title",
                    "instructions_path",
                    "due_at",
                    "initial_state",
                    "form",
                    "questions",
                }
            ),
        )
        version = mapping.get("schema_version")
        if type(version) is not int or version not in schema_versions:
            _fail("unsupported_schema_version", path, "/schema_version")
        content_id = _content_id(mapping["content_id"], path=path, pointer="/content_id")
        self._register_content_id(content_id, kind="homework", path=path, pointer="/content_id")
        slug = _slug(mapping["slug"], path=path, pointer="/slug")
        form_mapping = _strict_mapping(
            mapping["form"],
            path=path,
            pointer="/form",
            allowed=frozenset(
                {
                    "homework_url",
                    "time_spent_lectures",
                    "time_spent_homework",
                    "faq_contribution",
                    "learning_in_public_cap",
                }
            ),
            required=frozenset(
                {
                    "homework_url",
                    "time_spent_lectures",
                    "time_spent_homework",
                    "faq_contribution",
                    "learning_in_public_cap",
                }
            ),
        )
        questions: list[HomeworkQuestionSource] = []
        question_ids: set[str] = set()
        for index, raw_question in enumerate(
            _sequence(mapping["questions"], path=path, pointer="/questions", minimum=1)
        ):
            pointer = f"/questions/{index}"
            question = _strict_mapping(
                raw_question,
                path=path,
                pointer=pointer,
                allowed=frozenset(
                    {
                        "content_id",
                        "id",
                        "type",
                        "prompt",
                        "options",
                        "points",
                        "answer_type",
                        "answer",
                        "lesson",
                    }
                ),
                required=frozenset({"content_id", "id", "type", "prompt", "points"}),
            )
            question_content_id = _content_id(
                question["content_id"], path=path, pointer=f"{pointer}/content_id"
            )
            question_id = _slug(question["id"], path=path, pointer=f"{pointer}/id")
            if question_id in question_ids:
                _fail("duplicate_question_id", path, f"{pointer}/id")
            question_ids.add(question_id)
            self._register_content_id(
                question_content_id,
                kind="question",
                path=path,
                pointer=f"{pointer}/content_id",
            )
            question_type = _string(
                question["type"], path=path, pointer=f"{pointer}/type", maximum=32
            )
            valid_question_types = {
                "multiple_choice",
                "checkboxes",
                "free_form",
                "free_form_long",
            }
            if question_type not in valid_question_types:
                _fail("invalid_question_type", path, f"{pointer}/type")
            options: list[HomeworkOptionSource] = []
            answer_type: str | None = None
            if question_type in {"multiple_choice", "checkboxes"}:
                # A choice question is graded against its encrypted answer.  The one
                # exception is an ungraded survey choice ("Which GPU did you run
                # on?"), declared ``answer_type: any`` like a free-form question: any
                # option is accepted, so there is no answer to carry.
                if "answer_type" in question:
                    answer_type = _string(
                        question.get("answer_type"),
                        path=path,
                        pointer=f"{pointer}/answer_type",
                        maximum=32,
                    )
                    if answer_type != "any":
                        _fail("invalid_answer_type", path, f"{pointer}/answer_type")
                option_ids: set[str] = set()
                for option_index, raw_option in enumerate(
                    _sequence(
                        question.get("options"),
                        path=path,
                        pointer=f"{pointer}/options",
                        minimum=2,
                    )
                ):
                    option_pointer = f"{pointer}/options/{option_index}"
                    option = _strict_mapping(
                        raw_option,
                        path=path,
                        pointer=option_pointer,
                        allowed=frozenset({"id", "label"}),
                        required=frozenset({"id", "label"}),
                    )
                    option_id = _slug(option["id"], path=path, pointer=f"{option_pointer}/id")
                    if option_id in option_ids:
                        _fail("duplicate_option_id", path, f"{option_pointer}/id")
                    option_ids.add(option_id)
                    options.append(
                        HomeworkOptionSource(
                            id=option_id,
                            label=_string(
                                option["label"],
                                path=path,
                                pointer=f"{option_pointer}/label",
                                maximum=1_000,
                            ),
                        )
                    )
            else:
                if "options" in question:
                    _fail("unknown_key", path, f"{pointer}/options")
                answer_type = _string(
                    question.get("answer_type"),
                    path=path,
                    pointer=f"{pointer}/answer_type",
                    maximum=32,
                )
                # Legacy files may carry the stored type codes. Keep their source
                # definition long enough to validate and retain any answer envelope;
                # the database projection imports these questions as Any.
                answer_type = {"FLT": "float", "INT": "integer"}.get(answer_type, answer_type)
                if answer_type not in {
                    "any",
                    "float",
                    "integer",
                    "exact_string",
                    "contains_string",
                }:
                    _fail("invalid_answer_type", path, f"{pointer}/answer_type")
            answer: AnswerEnvelope | None
            if answer_type == "any":
                if "answer" in question:
                    _fail("answer_not_allowed", path, f"{pointer}/answer")
                answer = None
            elif answer_type in {"float", "integer"} and "answer" not in question:
                answer = None
            else:
                if "answer" not in question:
                    _fail("answer_envelope_required", path, f"{pointer}/answer")
                answer = self._parse_answer_envelope(
                    question["answer"],
                    path=path,
                    pointer=f"{pointer}/answer",
                    course_slug=course_slug,
                    homework_slug=slug,
                    question_id=question_id,
                )
            questions.append(
                HomeworkQuestionSource(
                    content_id=question_content_id,
                    id=question_id,
                    type=question_type,  # type: ignore[arg-type]
                    prompt=_string(question["prompt"], path=path, pointer=f"{pointer}/prompt"),
                    points=_integer(
                        question["points"],
                        path=path,
                        pointer=f"{pointer}/points",
                        minimum=0,
                        maximum=1_000,
                    ),
                    options=tuple(options),
                    answer_type=answer_type,  # type: ignore[arg-type]
                    answer=answer,
                    lesson=(
                        _slug(question["lesson"], path=path, pointer=f"{pointer}/lesson")
                        if "lesson" in question
                        else None
                    ),
                )
            )
        instructions_path = _relative_source_path(
            mapping["instructions_path"],
            manifest_path=path,
            pointer="/instructions_path",
            snapshot=self.snapshot,
            limits=self.limits,
            suffix=".md",
            beside_manifest=True,
        )
        initial_state = _string(
            mapping["initial_state"], path=path, pointer="/initial_state", maximum=16
        )
        if initial_state not in {"closed", "open", "scored"}:
            _fail("invalid_homework_state", path, "/initial_state")
        due_at = _datetime(mapping["due_at"], path=path, pointer="/due_at")
        opens_at = (
            _datetime(mapping["opens_at"], path=path, pointer="/opens_at")
            if "opens_at" in mapping
            else None
        )
        if opens_at is not None and (initial_state != "closed" or opens_at >= due_at):
            _fail("invalid_homework_opening", path, "/opens_at")
        return HomeworkSource(
            content_id=content_id,
            slug=slug,
            title=_string(mapping["title"], path=path, pointer="/title", maximum=200),
            source_path=path,
            instructions_source_path=instructions_path,
            instructions_markdown=_decode_utf8(
                self.snapshot[instructions_path], path=instructions_path, limits=self.limits
            ),
            due_at=due_at,
            opens_at=opens_at,
            initial_state=initial_state,  # type: ignore[arg-type]
            form=HomeworkFormSource(
                homework_url=_boolean(
                    form_mapping["homework_url"], path=path, pointer="/form/homework_url"
                ),
                time_spent_lectures=_boolean(
                    form_mapping["time_spent_lectures"],
                    path=path,
                    pointer="/form/time_spent_lectures",
                ),
                time_spent_homework=_boolean(
                    form_mapping["time_spent_homework"],
                    path=path,
                    pointer="/form/time_spent_homework",
                ),
                faq_contribution=_boolean(
                    form_mapping["faq_contribution"],
                    path=path,
                    pointer="/form/faq_contribution",
                ),
                learning_in_public_cap=_integer(
                    form_mapping["learning_in_public_cap"],
                    path=path,
                    pointer="/form/learning_in_public_cap",
                    minimum=0,
                    maximum=100,
                ),
            ),
            questions=tuple(questions),
        )

    def _parse_cohort(
        self,
        path: str,
        *,
        course: CourseSource,
        module_by_path: Mapping[str, ModuleSource],
        homework_by_path: Mapping[str, HomeworkSource],
    ) -> CohortSource:
        mapping = _strict_mapping(
            _load_yaml_mapping(self.snapshot[path], path=path, limits=self.limits),
            path=path,
            pointer="",
            allowed=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "course",
                    "identifier",
                    "legacy_slug",
                    "year",
                    "title",
                    "description",
                    "format",
                    "published",
                    "start_date",
                    "end_date",
                    "flow",
                }
            ),
            required=frozenset(
                {
                    "schema_version",
                    "content_id",
                    "course",
                    "identifier",
                    "legacy_slug",
                    "year",
                    "title",
                    "description",
                    "format",
                    "published",
                    "start_date",
                    "end_date",
                }
            ),
        )
        _schema(mapping, path=path)
        content_id = _content_id(mapping["content_id"], path=path, pointer="/content_id")
        self._register_content_id(content_id, kind="cohort", path=path, pointer="/content_id")
        identifier = _slug(mapping["identifier"], path=path, pointer="/identifier", maximum=80)
        folder_identifier = PurePosixPath(path).parts[1]
        if identifier != folder_identifier:
            _fail("cohort_identifier_path_mismatch", path, "/identifier")
        course_slug = _slug(mapping["course"], path=path, pointer="/course")
        if course_slug != course.slug:
            _fail("cohort_course_mismatch", path, "/course")
        format_value = _string(mapping["format"], path=path, pointer="/format", maximum=16)
        if format_value not in {"legacy", "modules"}:
            _fail("invalid_cohort_format", path, "/format")
        flow: list[CurriculumFlowSource] = []
        module_paths: set[str] = set()
        homework_paths: set[str] = set()
        project_slugs: set[str] = set()
        if format_value == "legacy":
            if "flow" in mapping:
                _fail("legacy_flow_not_allowed", path, "/flow")
        else:
            for index, raw_item in enumerate(
                _sequence(mapping.get("flow"), path=path, pointer="/flow", minimum=1)
            ):
                pointer = f"/flow/{index}"
                item = _strict_mapping(
                    raw_item,
                    path=path,
                    pointer=pointer,
                    allowed=frozenset({"module", "project"}),
                    required=frozenset(),
                )
                if set(item) == {"module"}:
                    module_ref = _strict_mapping(
                        item["module"],
                        path=path,
                        pointer=f"{pointer}/module",
                        allowed=frozenset({"source", "homework"}),
                        required=frozenset({"source", "homework"}),
                    )
                    module_path = _referenced_path(
                        module_ref["source"],
                        path=path,
                        pointer=f"{pointer}/module/source",
                        snapshot=self.snapshot,
                        limits=self.limits,
                        suffix=".yaml",
                    )
                    if module_path not in module_by_path:
                        _fail("module_source_contract_invalid", path, f"{pointer}/module/source")
                    module_parts = PurePosixPath(module_path).parts
                    if module_parts[:1] == ("cohorts",) and module_parts[1] != identifier:
                        _fail("module_cohort_mismatch", path, f"{pointer}/module/source")
                    homework_path = _referenced_path(
                        module_ref["homework"],
                        path=path,
                        pointer=f"{pointer}/module/homework",
                        snapshot=self.snapshot,
                        limits=self.limits,
                        suffix=".yaml",
                    )
                    if homework_path not in homework_by_path:
                        _fail(
                            "homework_source_contract_invalid",
                            path,
                            f"{pointer}/module/homework",
                        )
                    homework_parts = PurePosixPath(homework_path).parts
                    if homework_parts[1] != identifier:
                        _fail("homework_cohort_mismatch", path, f"{pointer}/module/homework")
                    if module_path in module_paths or homework_path in homework_paths:
                        _fail("duplicate_module_or_homework_reference", path, pointer)
                    module_paths.add(module_path)
                    homework_paths.add(homework_path)
                    flow.append(
                        ModuleFlowSource(
                            module=module_by_path[module_path],
                            homework=homework_by_path[homework_path],
                        )
                    )
                elif set(item) == {"project"}:
                    project_slug = _slug(item["project"], path=path, pointer=f"{pointer}/project")
                    if project_slug in project_slugs:
                        _fail("duplicate_project_reference", path, f"{pointer}/project")
                    project_slugs.add(project_slug)
                    flow.append(ProjectFlowSource(slug=project_slug))
                else:
                    _fail("invalid_flow_item", path, pointer)
            if not any(isinstance(item, ModuleFlowSource) for item in flow):
                _fail("module_flow_required", path, "/flow")
        start_date = _date(mapping["start_date"], path=path, pointer="/start_date")
        end_date = _date(mapping["end_date"], path=path, pointer="/end_date")
        if end_date < start_date:
            _fail("invalid_cohort_date_range", path, "/end_date")
        return CohortSource(
            identifier=identifier,
            format=format_value,  # type: ignore[arg-type]
            source_path=path,
            content_id=content_id,
            course_slug=course_slug,
            legacy_slug=_slug(mapping["legacy_slug"], path=path, pointer="/legacy_slug"),
            year=_integer(mapping["year"], path=path, pointer="/year", minimum=2000, maximum=9999),
            title=_string(mapping["title"], path=path, pointer="/title", maximum=200),
            description=_string(mapping["description"], path=path, pointer="/description"),
            published=_boolean(mapping["published"], path=path, pointer="/published"),
            start_date=start_date,
            end_date=end_date,
            flow=tuple(flow),
            is_implicit_legacy=False,
        )

    def _validate_homework_references(
        self, cohorts: Sequence[CohortSource], homeworks: Sequence[HomeworkSource]
    ) -> None:
        referenced = {
            item.homework.source_path
            for cohort in cohorts
            for item in cohort.flow
            if isinstance(item, ModuleFlowSource)
        }
        for homework in homeworks:
            if homework.source_path not in referenced:
                _fail("unreferenced_homework_manifest", homework.source_path)
        seen_slugs: dict[tuple[str, str], str] = {}
        for homework in homeworks:
            identifier = PurePosixPath(homework.source_path).parts[1]
            key = (identifier, homework.slug)
            if key in seen_slugs:
                _fail("duplicate_homework_slug", homework.source_path, "/slug")
            seen_slugs[key] = homework.source_path


def _peek_schema_version(snapshot: Mapping[str, bytes], *, limits: CourseRepositoryLimits) -> int:
    """Return the declared course-manifest schema version, defaulting to 1.

    The peek is deliberately forgiving: a missing, unreadable, or malformed
    ``course.yaml`` returns 1 so the version-one parser produces its own
    precise diagnostic instead of this dispatch inventing a second one.
    """

    raw = snapshot.get("course.yaml")
    if raw is None:
        return 1
    try:
        mapping = _load_yaml_mapping(raw, path="course.yaml", limits=limits)
    except CourseRepositoryValidationError:
        return 1
    version = mapping.get("schema_version")
    if type(version) is int and version == 2:
        return 2
    return 1


def parse_course_repository(
    snapshot: Mapping[str, bytes],
    *,
    commit_sha: str | None = None,
    limits: CourseRepositoryLimits = DEFAULT_LIMITS,
) -> CourseRepositorySource:
    """Parse and validate one immutable repository snapshot.

    ``commit_sha`` is provenance only.  When supplied it must be a full lowercase
    Git SHA; this pure parser does not prove repository reachability.  The
    declared ``course.yaml:schema_version`` selects the contract: schema 1 keeps
    the cohort-owned parser, schema 2 selects the shared-curriculum parser.
    """

    validated = _validated_snapshot(snapshot, limits=limits)
    if _peek_schema_version(validated, limits=limits) == 2:
        from content_sync.course_repository_v2 import parse_course_repository_v2

        return parse_course_repository_v2(validated, commit_sha=commit_sha, limits=limits)
    return _Parser(validated, commit_sha=commit_sha, limits=limits).parse()


__all__ = [
    "DEFAULT_LIMITS",
    "PARSER_VERSION",
    "SCHEMA_VERSION",
    "AnswerEnvelope",
    "CohortSource",
    "CourseRepositoryDiagnostic",
    "CourseRepositoryLimits",
    "CourseRepositorySource",
    "CourseRepositoryValidationError",
    "CourseSource",
    "CurriculumFlowSource",
    "HomeworkFormSource",
    "HomeworkOptionSource",
    "HomeworkQuestionSource",
    "HomeworkSource",
    "ModuleFlowSource",
    "ModuleSource",
    "ProjectFlowSource",
    "UnitSource",
    "parse_course_repository",
]
