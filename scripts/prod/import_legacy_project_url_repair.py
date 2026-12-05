#!/usr/bin/env python3
"""Repair pre-2024 project submissions whose repository link is not the learner's.

``import_legacy_zoomcamp.py`` used to give every learner it could not match
to a peer-review assignment row the private ``DataTalksClub/zoomcamp-scoring``
repository as their project, and attached ML Zoomcamp 2021 third-project URLs
to capstone rows (that edition's capstone "assignment" file is a copy of the
third project's). This script recomputes each historical learner's own project
URL from the same ``zoomcamp-scoring`` checkout, matching the same learner and
project the import did -- the cohort slug, the ``project-<slug_part>`` slug,
and the learner's ``sha1(email)`` key resolved to an account the way
``legacy_zoomcamp.identity`` does (recovered real email, else the synthetic
``zc-hist-<key>`` account) -- and:

* writes the recovered URL when the current link is empty or an internal
  DataTalksClub repository (and, for the misattributed 2021 capstone, when
  it differs); a different real learner URL elsewhere is left alone;
* records an unrecoverable link as empty ("repository not recorded"), never a
  guess, and empties any remaining internal link in a legacy project;
* never writes a DataTalksClub-owned repository, and never a GitHub
  repository that is not publicly reachable (a private repository and a
  deleted one look the same unauthenticated; both stay "not recorded").

Dry run by default; ``--apply`` writes, one transaction per project. Replay is
safe: a repaired row is ``unchanged`` on the next run. Output is aggregate
counts only -- no email, account or URL.

    uv run --frozen python scripts/prod/import_legacy_project_url_repair.py \\
        --database .tmp/copy.sqlite3 --source-repo ~/git/zoomcamp-scoring
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False

PublicCheck = Callable[[str], bool | None]

#: (cohort slug, project slug_part) whose imported links came from the wrong
#: file and are replaced even when they look like a real learner URL: ML
#: Zoomcamp 2021's capstone read the third project's peer-review assignment.
MISATTRIBUTED_SOURCES = frozenset({("ml-zoomcamp-2021", "capstone")})


def github_repo_is_public(url: str, *, timeout: float = 15.0) -> bool | None:
    """Whether ``url``'s GitHub repository is publicly reachable, unauthenticated.

    ``True`` for a public repository, ``False`` for a private or deleted one
    (GitHub answers 404 to both), ``None`` when the check itself failed.
    A URL that is not a GitHub repository has no private state: ``True``.
    """

    from scripts.prod.legacy_zoomcamp.project_urls import github_owner

    owner = github_owner(url)
    if not owner:
        return True
    parts = [part for part in urlsplit(url).path.split("/") if part]
    if len(parts) < 2:
        return False
    name = parts[1].removesuffix(".git")
    request = urllib.request.Request(
        f"https://github.com/{parts[0]}/{name}",
        method="HEAD",
        headers={"User-Agent": "dtc-legacy-project-url-repair"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
                return response.status == 200
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return False
            if error.code == 429 or error.code >= 500:
                time.sleep(2 * (attempt + 1))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(2 * (attempt + 1))
    return None


def _find_learner(source_key: str, real_email: str | None):
    """The account the import attached ``source_key`` to, without creating one."""

    from accounts.identity_values import normalize_account_email
    from courses.models import User
    from scripts.prod.legacy_zoomcamp.identity import sha1_hex, username_for_key

    if real_email:
        normalized = normalize_account_email(real_email)
        if normalized and "@" in normalized:
            return User.objects.filter(identity__normalized_email=normalized).order_by("id").first()
        source_key = sha1_hex(real_email)
    return User.objects.filter(username=username_for_key(source_key)).first()


def _result_keys(results_csv: Path) -> list[str]:
    import csv

    with results_csv.open(newline="", encoding="utf-8-sig") as handle:
        return [key for row in csv.DictReader(handle) if (key := (row.get("email") or "").strip())]


def _same_url(left: str, right: str) -> bool:
    """Equal up to surrounding space, a trailing slash and letter case."""

    return left.strip().rstrip("/").lower() == right.strip().rstrip("/").lower()


def _needs_repair(current: str) -> bool:
    from scripts.prod.legacy_zoomcamp.project_urls import is_internal_repo

    return not current.strip() or is_internal_repo(current)


def repair_project(
    cohort,
    source,
    hash_to_email: dict[str, str],
    *,
    apply: bool,
    public_check: PublicCheck | None,
    counts: Counter,
) -> None:
    from django.db import transaction

    from courses.models import Project, ProjectSubmission
    from scripts.prod.legacy_zoomcamp.project_urls import (
        is_internal_repo,
        load_learner_project_links,
    )

    project = Project.objects.filter(course=cohort, slug=f"project-{source.slug_part}").first()
    if project is None:
        counts["projects_missing"] += 1
        return
    counts["projects"] += 1
    links = load_learner_project_links(source)
    misattributed = (cohort.slug, source.slug_part) in MISATTRIBUTED_SOURCES
    updates: dict[int, tuple[str, str | None]] = {}
    seen: set[int] = set()

    for source_key in _result_keys(source.results_csv):
        counts["results_rows"] += 1
        user = _find_learner(source_key, hash_to_email.get(source_key))
        submission = (
            ProjectSubmission.objects.filter(
                project=project, enrollment__course=cohort, enrollment__student=user
            ).first()
            if user is not None
            else None
        )
        if submission is None:
            counts["submission_not_found"] += 1
            continue
        seen.add(submission.pk)
        current = submission.github_link or ""
        link = links.get(source_key)
        recovered = link.github_link if link is not None else ""
        affected = _needs_repair(current)
        if affected:
            counts["affected"] += 1

        if recovered and _same_url(recovered, current):
            counts["unchanged"] += 1
        elif recovered and not affected and not misattributed:
            # A real, different learner URL from elsewhere is left alone.
            counts["mismatch_kept"] += 1
        elif recovered:
            public = public_check(recovered) if public_check is not None else True
            if public is None:
                # Left for a re-run, but an internal link is never kept.
                counts["public_check_failed"] += 1
                if affected and current:
                    updates[submission.pk] = ("", None)
                    counts["set_not_recorded"] += 1
                continue
            if not public:
                counts["recovered_not_public"] += 1
                if affected and current:
                    updates[submission.pk] = ("", None)
                    counts["set_not_recorded"] += 1
                continue
            updates[submission.pk] = (recovered, (link.commit_id or None) if link else None)
            counts["recovered" if affected else "replaced_mismatched"] += 1
        elif affected:
            counts["unrecoverable"] += 1
            if current:
                updates[submission.pk] = ("", None)
                counts["set_not_recorded"] += 1
        else:
            counts["no_source_url_kept"] += 1

    # An internal link on a row no results row reaches is still never a
    # learner's project.
    for submission in ProjectSubmission.objects.filter(project=project).exclude(pk__in=seen):
        if submission.github_link and is_internal_repo(submission.github_link):
            counts["affected"] += 1
            counts["unrecoverable"] += 1
            counts["set_not_recorded"] += 1
            updates[submission.pk] = ("", None)

    if not apply or not updates:
        return
    with transaction.atomic():
        for pk, (github_link, commit_id) in updates.items():
            fields: dict[str, Any] = {"github_link": github_link}
            if commit_id:
                fields["commit_id"] = commit_id[:40]
            ProjectSubmission.objects.filter(pk=pk).update(**fields)
            counts["written"] += 1


def run(
    *,
    source_repo: Path,
    editions: list[str] | None = None,
    apply: bool = False,
    public_check: PublicCheck | None = github_repo_is_public,
) -> dict[str, Any]:
    from courses.models import Cohort
    from scripts.prod.import_legacy_zoomcamp import discover, select
    from scripts.prod.legacy_zoomcamp.email_recovery import build_hash_to_email_map

    if public_check is not None:
        public_check = functools.lru_cache(maxsize=None)(public_check)
    per_edition = []
    total: Counter = Counter()
    for edition in select(discover(source_repo), editions):
        counts: Counter = Counter()
        cohort = Cohort.objects.filter(slug=edition.cohort_slug).first()
        if cohort is None:
            counts["cohort_missing"] += 1
        else:
            hash_to_email = build_hash_to_email_map(edition.email_source_csvs)
            for source in edition.projects:
                repair_project(
                    cohort,
                    source,
                    hash_to_email,
                    apply=apply,
                    public_check=public_check,
                    counts=counts,
                )
        per_edition.append({"cohort": edition.cohort_slug, **dict(sorted(counts.items()))})
        total.update(counts)
    return {
        "mode": "apply" if apply else "dry-run",
        "public_check": public_check is not None,
        "totals": dict(sorted(total.items())),
        "per_edition": per_edition,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_target_arguments(parser)
    parser.add_argument("--source-repo", required=True, type=Path)
    parser.add_argument("--edition", action="append", default=None)
    parser.add_argument("--apply", action="store_true", help="write; default is a dry run")
    parser.add_argument(
        "--skip-public-check",
        action="store_true",
        help="do not probe github.com (tests and offline rehearsal only)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    configure_target(parser, args)
    from scripts.prod.import_legacy_zoomcamp import LegacyZoomcampImportError

    try:
        report = run(
            source_repo=args.source_repo,
            editions=args.edition,
            apply=args.apply,
            public_check=None if args.skip_public_check else github_repo_is_public,
        )
    except LegacyZoomcampImportError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
