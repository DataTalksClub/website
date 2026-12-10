"""Where a submitted project lives, and the admin writes that correct it.

A learner often submits a folder inside a bigger repository -- their course
notes -- as ``github.com/<owner>/<repo>/tree/<ref>/<path>``. That folder is the
project; the repository around it is not. The gallery therefore keys a
submission's enrichment (title, summary, coursework flag) by its *project
key*: ``owner/name`` for a whole repository, ``owner/name/<path>`` for a
folder inside one (lowercased, no ``tree/<ref>``). A repository-level
enrichment row only ever describes a submission of the whole repository.

The two writes here back the compatibility course API (staff token,
``compatibility.course_operations``) and ``dtc courses``:

* :func:`set_submission_link` replaces one submission's ``github_link`` with
  the URL the learner actually submitted;
* :func:`upsert_project_titles` creates or updates the enrichment rows that
  name a project (title, title source, coursework flag), so the gallery
  shows the project's own name rather than the name of the notes repository.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from courses.services.project_titles import TITLE_SOURCES, clean_title, summary_problems

GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
#: Owners whose repositories are never a learner's project.
INTERNAL_OWNERS = frozenset({"datatalksclub"})
#: The longest key ``ProjectRepoEnrichment.repo`` holds.
KEY_MAX_LENGTH = 300


class ProjectLinkError(ValueError):
    """A refused write; ``code`` is stable for API clients."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class GithubLocation:
    owner: str
    name: str
    ref: str = ""
    path: str = ""

    @property
    def repo(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def repo_key(self) -> str:
        return self.repo.lower()

    @property
    def project_key(self) -> str:
        return f"{self.repo}/{self.path}".lower() if self.path else self.repo_key

    @property
    def project_repo(self) -> str:
        """The project key with its original case (the enrichment ``repo`` value)."""

        return f"{self.repo}/{self.path}" if self.path else self.repo


def github_location(raw_url: str | None) -> GithubLocation | None:
    """Parse a GitHub URL into repository, ref and in-repository folder.

    ``/tree/<ref>/<path>`` names a folder; ``/blob/<ref>/<path>/<file>`` names
    the folder holding the file (a file at the repository root is the whole
    repository; a last segment without a dot is taken as a folder). Commit,
    issue and other pages name the repository. The first segment after
    ``tree``/``blob`` is taken as the ref: GitHub URLs cannot tell a slash
    inside a branch name from a folder separator.
    """

    try:
        parsed = urlsplit((raw_url or "").strip())
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or (parsed.hostname or "").lower() not in GITHUB_HOSTS
    ):
        return None
    parts = [part for part in unquote(parsed.path).split("/") if part]
    if len(parts) < 2:
        return None
    owner = parts[0]
    name = parts[1].removesuffix(".git").removesuffix(".GIT")
    if not owner or not name:
        return None
    if len(parts) < 4 or parts[2] not in {"tree", "blob"}:
        return GithubLocation(owner, name)
    ref, rest = parts[3], parts[4:]
    if parts[2] == "blob" and rest and "." in rest[-1]:
        # ``blob`` names a file; a folder linked through ``blob`` stays a folder.
        rest = rest[:-1]
    return GithubLocation(owner, name, ref, "/".join(rest).strip("/"))


def project_key(raw_url: str | None) -> str:
    """The enrichment key of a submitted URL, or ``""`` when it is not GitHub."""

    location = github_location(raw_url)
    return location.project_key if location else ""


def folder_url(location: GithubLocation, repo_url: str = "") -> str:
    """The browsable URL of ``location``, on ``repo_url`` when the repository moved."""

    base = (repo_url or f"https://github.com/{location.repo}").rstrip("/")
    if not location.path:
        return base
    return f"{base}/tree/{quote(location.ref)}/{quote(location.path)}"


def _validated_link(raw: Any) -> str:
    link = str(raw or "").strip()
    try:
        parsed = urlsplit(link)
    except ValueError:
        parsed = None
    if (
        parsed is None
        or parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or any(character.isspace() for character in link)
        or len(link) > 1000
    ):
        raise ProjectLinkError("invalid_github_link", "github_link must be an http(s) URL")
    location = github_location(link)
    if location is not None and location.owner.lower() in INTERNAL_OWNERS:
        raise ProjectLinkError(
            "internal_repository", "A DataTalksClub repository is never a learner's project"
        )
    return link


def set_submission_link(
    *, cohort_slug: str, project_slug: str, submission_id: int, github_link: Any
) -> dict[str, Any]:
    """Replace one project submission's ``github_link``; report before and after."""

    from django.db import transaction

    from courses.models.project import ProjectSubmission

    link = _validated_link(github_link)
    with transaction.atomic():
        submission = ProjectSubmission.objects.filter(
            pk=submission_id,
            project__slug=project_slug,
            project__course__slug=cohort_slug,
        ).first()
        if submission is None:
            raise ProjectLinkError("submission_not_found", "No such submission", status=404)
        previous = submission.github_link
        changed = previous != link
        if changed:
            submission.github_link = link
            submission.save(update_fields=["github_link"])
    return {
        "id": submission_id,
        "cohort": cohort_slug,
        "project": project_slug,
        "previous_github_link": previous,
        "github_link": link,
        "changed": changed,
    }


#: Fields a title row may carry; everything else on the row is left as it is.
TITLE_ROW_FIELDS = frozenset({"repo", "title", "title_source", "is_coursework", "confidence"})
CONFIDENCE_VALUES = frozenset({"", "high", "medium", "low", "baseline"})


def _showcase_ok(row: Any) -> bool:
    owner = str(row.repo).split("/", 1)[0]
    return bool(
        not row.is_unavailable
        and (row.availability or "live") == "live"
        and row.confidence == "high"
        and not row.is_coursework
        and row.title
        and row.card_summary
        and not summary_problems(row.card_summary, owner)
    )


def _title_row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ProjectLinkError("invalid_row", "Each row must be an object")
    unknown = set(raw) - TITLE_ROW_FIELDS
    if unknown:
        raise ProjectLinkError("unknown_field", f"Unknown fields: {', '.join(sorted(unknown))}")
    repo = str(raw.get("repo") or "").strip().strip("/")
    parts = [part for part in repo.split("/") if part]
    if (
        len(parts) < 2
        or len(repo) > KEY_MAX_LENGTH
        or any(c.isspace() for c in parts[0] + parts[1])
    ):
        raise ProjectLinkError("invalid_repo", f"repo must be owner/name[/path]: {repo!r}")
    if parts[0].lower() in INTERNAL_OWNERS:
        raise ProjectLinkError("internal_repository", f"Internal repository: {repo!r}")
    row: dict[str, Any] = {"repo": "/".join(parts)}
    if "title" in raw:
        title = clean_title(str(raw.get("title") or ""), parts[0])
        if raw.get("title") and not title:
            raise ProjectLinkError("invalid_title", f"Title fails the title rules: {repo!r}")
        row["title"] = title
        source = str(raw.get("title_source") or ("readme" if title else ""))
        if title and source not in TITLE_SOURCES:
            raise ProjectLinkError(
                "invalid_title_source", f"title_source must be one of {TITLE_SOURCES}"
            )
        row["title_source"] = source if title else ""
    if "is_coursework" in raw:
        if not isinstance(raw["is_coursework"], bool):
            raise ProjectLinkError("invalid_is_coursework", "is_coursework must be a boolean")
        row["is_coursework"] = raw["is_coursework"]
    if "confidence" in raw:
        confidence = str(raw.get("confidence") or "")
        if confidence not in CONFIDENCE_VALUES:
            raise ProjectLinkError(
                "invalid_confidence", f"confidence must be one of {sorted(CONFIDENCE_VALUES)}"
            )
        row["confidence"] = confidence
    return row


#: The columns a title upsert can change on an existing row.
_TITLE_UPDATE_FIELDS = ("title", "title_source", "is_coursework", "confidence", "showcase_ok")


def upsert_project_titles(rows: Any, *, dry_run: bool = False) -> dict[str, Any]:
    """Create or update the enrichment rows that name submitted projects.

    A row for a folder (``owner/name/<path>``) that does not exist yet is
    created with the repository row's availability, so a deleted repository
    still renders as gone. Every row is validated before anything is written;
    the writes share one transaction.

    The statements and cache calls do not grow with the rows (intake
    5dc7f3e2): one read of the named rows and their repositories, one insert
    and one update for all of them; bulk writes send no signal, so the page
    cache is told once and the showcase preview cache replaced once.
    """

    from django.db import transaction
    from django.utils import timezone

    from courses.models.project_repo_enrichment import ProjectRepoEnrichment

    if not isinstance(rows, list) or not rows:
        raise ProjectLinkError("invalid_rows", "rows must be a non-empty list")
    if len(rows) > 2000:
        raise ProjectLinkError("too_many_rows", "At most 2000 rows per call")
    cleaned = [_title_row(raw) for raw in rows]
    keys = [row["repo"].lower() for row in cleaned]
    if len(set(keys)) != len(keys):
        raise ProjectLinkError("duplicate_repo", "Each repo may appear once")
    report: dict[str, Any] = {"created": [], "updated": [], "unchanged": [], "dry_run": dry_run}
    with transaction.atomic():
        repo_keys = {"/".join(key.split("/")[:2]) for key in keys}
        # The named rows and the repository rows around folders, in one read.
        found = {
            row.repo_lower: row
            for row in ProjectRepoEnrichment.objects.filter(repo_lower__in={*keys, *repo_keys})
        }
        now = timezone.now()
        created: list[Any] = []
        updated: list[Any] = []
        for row, key in zip(cleaned, keys, strict=True):
            current = found.get(key)
            if current is None:
                parent = found.get("/".join(key.split("/")[:2]))
                current = ProjectRepoEnrichment(
                    repo=row["repo"],
                    repo_lower=key,
                    availability=parent.availability if parent else "live",
                    is_unavailable=parent.is_unavailable if parent else False,
                )
                bucket = "created"
            else:
                bucket = "updated"
            changed = False
            for field in ("title", "title_source", "is_coursework", "confidence"):
                if field in row and getattr(current, field) != row[field]:
                    setattr(current, field, row[field])
                    changed = True
            showcase = _showcase_ok(current)
            if current.showcase_ok != showcase:
                current.showcase_ok = showcase
                changed = True
            if bucket == "updated" and not changed:
                report["unchanged"].append(row["repo"])
                continue
            report[bucket].append(row["repo"])
            current.updated_at = now
            (created if bucket == "created" else updated).append(current)
        if not dry_run and (created or updated):
            if created:
                ProjectRepoEnrichment.objects.bulk_create(created)
            if updated:
                ProjectRepoEnrichment.objects.bulk_update(
                    updated, [*_TITLE_UPDATE_FIELDS, "updated_at"]
                )
            _note_title_writes(ProjectRepoEnrichment)
    return {
        **report,
        "counts": {name: len(report[name]) for name in ("created", "updated", "unchanged")},
    }


def _note_title_writes(model: Any) -> None:
    """One page-cache note and one showcase preview replacement for a bulk title write."""

    from django.db import transaction

    from core.page_cache import note_model_write

    note_model_write(model)

    def after_commit() -> None:
        from courses.views.course_page_context import _GALLERY_PREVIEW_CACHE

        _GALLERY_PREVIEW_CACHE.clear()

    transaction.on_commit(after_commit)
