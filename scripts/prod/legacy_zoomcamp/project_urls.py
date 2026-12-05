"""A historical learner's own project repository URL.

zoomcamp-scoring keeps two records of what each learner submitted for a
project:

* the raw project submission form export (``raw_csv``): the learner's own
  plaintext email next to the URL they typed into "Your solution" -- the
  authoritative record;
* the peer-review assignment (``assignment_csv``): ``project_hash`` (the same
  ``sha1(email)`` the graded results are keyed by) -> ``project_url``, built
  from that form by the upstream pipeline -- a fallback for a learner the raw
  export does not cover.

Where both exist they agree for every edition except ML Zoomcamp 2021's
capstone, whose "assignment" file was a copy of the third project's (see
``editions._build_ml_zoomcamp_2021``).

A learner with no recoverable URL gets an empty link ("repository not
recorded"), never a placeholder. In particular no DataTalksClub-owned
repository -- the course repositories, the course-management platform or
the private ``zoomcamp-scoring`` itself -- is ever a learner's project: the
importer used to fall back to ``zoomcamp-scoring`` for every learner it
could not match, which published a private internal repository (and its
enrichment) on hundreds of gallery rows.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from .identity import sha1_hex

#: GitHub owners whose repositories are never a learner's own project.
INTERNAL_GITHUB_OWNERS = frozenset({"datatalksclub"})

_SOLUTION_COLUMN = "your solution"
_COMMIT_COLUMN = "commit id"
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class LearnerProjectLink:
    github_link: str
    commit_id: str


def github_owner(url: str) -> str:
    """The lowercased GitHub owner of ``url``, or "" when it is not GitHub."""

    try:
        parsed = urlsplit(url.strip())
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in {"github.com", "www.github.com"}:
        return ""
    parts = [part for part in parsed.path.split("/") if part]
    return parts[0].lower() if parts else ""


def is_internal_repo(url: str) -> bool:
    return github_owner(url) in INTERNAL_GITHUB_OWNERS


def learner_project_url(raw_value: str | None) -> str:
    """The URL a learner submitted, or "" when there is none usable.

    Takes the first ``http(s)://`` URL in the cell (a few learners typed a
    sentence around it) and refuses any DataTalksClub-owned repository.
    """

    match = _URL_RE.search((raw_value or "").strip())
    if match is None:
        return ""
    url = match.group(0).rstrip(".,;)")
    if is_internal_repo(url):
        return ""
    return url


def _read_rows(path: Path) -> list[dict[str, str]]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _column(fieldnames, wanted: str) -> str | None:
    for name in fieldnames:
        if name.strip().lower() == wanted:
            return name
    return None


def _email_column(fieldnames) -> str | None:
    for name in fieldnames:
        if "email" in name.lower():
            return name
    return None


def _raw_links(raw_csv: Path | None) -> dict[str, LearnerProjectLink]:
    if raw_csv is None or not raw_csv.exists():
        return {}
    rows = _read_rows(raw_csv)
    if not rows:
        return {}
    fieldnames = list(rows[0].keys())
    email_column = _email_column(fieldnames)
    solution_column = _column(fieldnames, _SOLUTION_COLUMN)
    commit_column = _column(fieldnames, _COMMIT_COLUMN)
    if email_column is None or solution_column is None:
        return {}
    links: dict[str, LearnerProjectLink] = {}
    # A resubmission: the last row wins, as in the upstream grading pipeline
    # (``drop_duplicates(subset=['email'], keep='last')``).
    for row in rows:
        email = (row.get(email_column) or "").strip()
        url = learner_project_url(row.get(solution_column))
        if not email or not url:
            continue
        commit = (row.get(commit_column) or "").strip() if commit_column else ""
        links[sha1_hex(email)] = LearnerProjectLink(url, commit)
    return links


def _assignment_links(assignment_csv: Path | None) -> dict[str, LearnerProjectLink]:
    if assignment_csv is None or not assignment_csv.exists():
        return {}
    links: dict[str, LearnerProjectLink] = {}
    for row in _read_rows(assignment_csv):
        key = (row.get("project_hash") or "").strip()
        url = learner_project_url(row.get("project_url"))
        if key and url:
            links[key] = LearnerProjectLink(url, (row.get("commit") or "").strip())
    return links


def load_learner_project_links(source) -> dict[str, LearnerProjectLink]:
    """``source_key`` (sha1 of the learner's email) -> their own project link.

    ``source`` is an ``editions.ProjectSource``. Raw-export links win; the
    assignment fills learners the raw export does not cover, and lends its
    commit to a raw link that came without one.
    """

    assignment = _assignment_links(source.assignment_csv)
    links = dict(assignment)
    for key, link in _raw_links(getattr(source, "raw_csv", None)).items():
        fallback = assignment.get(key)
        if not link.commit_id and fallback is not None and fallback.github_link == link.github_link:
            link = LearnerProjectLink(link.github_link, fallback.commit_id)
        links[key] = link
    return links


__all__ = [
    "INTERNAL_GITHUB_OWNERS",
    "LearnerProjectLink",
    "github_owner",
    "is_internal_repo",
    "learner_project_url",
    "load_learner_project_links",
]
