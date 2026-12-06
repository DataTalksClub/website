"""A historical learner's project link is their own repository, or nothing.

Synthetic ``zoomcamp-scoring`` trees in the project-local ``.tmp/``; every
address and URL here exists only inside this test.
"""

from __future__ import annotations

import csv
import hashlib
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

from django.test import SimpleTestCase, TestCase

import scripts.prod
from scripts.prod.legacy_zoomcamp.project_urls import (
    is_internal_repo,
    learner_project_url,
)

PROD_ROOT = Path(scripts.prod.__file__).resolve().parent

SCORING_REPO = "https://github.com/DataTalksClub/zoomcamp-scoring"
OWN_REPO = "https://github.com/learner-one/churn-prediction"
ASSIGNED_REPO = "https://github.com/learner-two/flight-delays"


def _sha(email: str) -> str:
    return hashlib.sha1(email.strip().lower().encode()).hexdigest()


def _write_csv(path: Path, fieldnames: list[str], rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


class LearnerProjectUrlTests(SimpleTestCase):
    def test_datatalksclub_repositories_are_internal(self) -> None:
        for url in (
            SCORING_REPO,
            "https://github.com/datatalksclub/zoomcamp-scoring/",
            "https://www.github.com/DataTalksClub/machine-learning-zoomcamp/tree/master/x",
            "https://github.com/DataTalksClub/course-management-platform",
        ):
            with self.subTest(url=url):
                self.assertTrue(is_internal_repo(url))
                self.assertEqual(learner_project_url(url), "")

    def test_a_learner_repository_is_kept(self) -> None:
        self.assertFalse(is_internal_repo(OWN_REPO))
        self.assertEqual(learner_project_url(f"  {OWN_REPO} "), OWN_REPO)
        self.assertEqual(learner_project_url(f"my project: {OWN_REPO}."), OWN_REPO)

    def test_a_cell_without_a_url_is_nothing(self) -> None:
        self.assertEqual(learner_project_url("see my github"), "")
        self.assertEqual(learner_project_url(None), "")


class _SourceTreeMixin:
    """A pipeline edition with three graded learners:

    * one in the raw submission export (their own repository);
    * one only in the peer-review assignment;
    * one whose only recorded link is the internal scoring repository.
    """

    EMAILS = ("one@example.invalid", "two@example.invalid", "three@example.invalid")

    # Provided by the TestCase this mixes into.
    addCleanup: Callable[..., None]

    def _build_tree(self) -> Path:
        scratch_root = PROD_ROOT.parents[1] / ".tmp"
        scratch_root.mkdir(parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="legacy-project-urls-test-", dir=scratch_root))
        self.addCleanup(shutil.rmtree, root, True)
        data = root / "old" / "ml-zoomcamp-2022" / "data"
        one, two, three = (_sha(email) for email in self.EMAILS)
        _write_csv(
            data / "processed" / "project-01.csv",
            ["email", "project_total", "evaluation_score", "project_passed", "total_score"],
            [
                {
                    "email": key,
                    "project_total": 10,
                    "evaluation_score": 3,
                    "project_passed": "true",
                    "total_score": 13,
                }
                for key in (one, two, three)
            ],
        )
        _write_csv(
            data / "raw" / "project-01-submissions.csv",
            ["Timestamp", "Email address", "Your solution", "Commit ID "],
            [
                {
                    "Timestamp": "1/1/2022 10:00:00",
                    "Email address": self.EMAILS[0],
                    "Your solution": "https://github.com/learner-one/old-draft",
                    "Commit ID ": "a1",
                },
                {
                    "Timestamp": "1/2/2022 10:00:00",
                    "Email address": self.EMAILS[0],
                    "Your solution": OWN_REPO,
                    "Commit ID ": "b2",
                },
                {
                    "Timestamp": "1/2/2022 10:00:00",
                    "Email address": self.EMAILS[2],
                    "Your solution": SCORING_REPO,
                    "Commit ID ": "c3",
                },
            ],
        )
        _write_csv(
            data / "project" / "assignment-01.csv",
            ["reviewer_hash", "project_hash", "commit", "project_url"],
            [
                {
                    "reviewer_hash": one,
                    "project_hash": two,
                    "commit": "d4",
                    "project_url": ASSIGNED_REPO,
                },
                {
                    "reviewer_hash": two,
                    "project_hash": three,
                    "commit": "e5",
                    "project_url": SCORING_REPO,
                },
            ],
        )
        _write_csv(
            data / "graduates.csv",
            ["email", "name"],
            [{"email": email, "name": "Graduate"} for email in self.EMAILS],
        )
        return root


class ImporterProjectUrlTests(_SourceTreeMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self._build_tree()

    def _import(self) -> None:
        from scripts.prod.import_legacy_zoomcamp import run

        run(source_repo=self.root, editions=["ml-zoomcamp-2022"], skip_certificates=True)

    def _links(self) -> dict[str, str]:
        from courses.models import ProjectSubmission

        return {
            submission.student.email: submission.github_link
            for submission in ProjectSubmission.objects.select_related("student")
        }

    def test_an_internal_repository_is_never_a_learner_project(self) -> None:
        self._import()

        links = self._links()
        self.assertEqual(len(links), 3)
        for link in links.values():
            self.assertFalse(is_internal_repo(link))
            self.assertNotIn("zoomcamp-scoring", link.lower())

    def test_each_learner_gets_their_own_url_or_none(self) -> None:
        self._import()

        links = self._links()
        self.assertEqual(links[self.EMAILS[0]], OWN_REPO)  # raw export, last row wins
        self.assertEqual(links[self.EMAILS[1]], ASSIGNED_REPO)  # assignment fallback
        self.assertEqual(links[self.EMAILS[2]], "")  # not recorded, never a placeholder

    def test_the_2021_capstone_does_not_read_the_third_projects_assignment(self) -> None:
        from scripts.prod.legacy_zoomcamp.editions import build_editions

        course_dir = self.root / "old" / "ml-zoomcamp"
        for name in ("capstone-project-results.csv", "project-3-results.csv"):
            _write_csv(course_dir / name, ["email"], [])
        for name in (
            "capstone-peer-reviews.csv",
            "project-3-peer-reviews.csv",
            "capstone.csv",
            "project_3.csv",
        ):
            _write_csv(course_dir / name, ["x"], [])

        edition = next(e for e in build_editions(self.root) if e.cohort_slug == "ml-zoomcamp-2021")
        by_slug = {source.slug_part: source for source in edition.projects}
        self.assertIsNone(by_slug["capstone"].assignment_csv)
        self.assertEqual(by_slug["capstone"].raw_csv, course_dir / "capstone.csv")
        self.assertEqual(
            by_slug["project-3"].assignment_csv, course_dir / "project-3-peer-reviews.csv"
        )


class RepairLegacyProjectUrlsTests(_SourceTreeMixin, TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = self._build_tree()
        from scripts.prod.import_legacy_zoomcamp import run as import_run

        import_run(source_repo=self.root, editions=["ml-zoomcamp-2022"], skip_certificates=True)
        # Recreate the defect the old importer wrote: the scoring repository
        # on the learners it could not match.
        from courses.models import ProjectSubmission

        ProjectSubmission.objects.exclude(github_link=OWN_REPO).update(github_link=SCORING_REPO)

    def _repair(self, *, apply: bool, public_check=None) -> dict:
        from scripts.prod.import_legacy_project_url_repair import run

        return run(
            source_repo=self.root,
            editions=["ml-zoomcamp-2022"],
            apply=apply,
            public_check=public_check or (lambda url: True),
        )

    def _links(self) -> dict[str, str]:
        from courses.models import ProjectSubmission

        return {
            submission.student.email: submission.github_link
            for submission in ProjectSubmission.objects.select_related("student")
        }

    def test_a_dry_run_writes_nothing(self) -> None:
        before = self._links()

        report = self._repair(apply=False)

        self.assertEqual(self._links(), before)
        self.assertEqual(report["totals"]["affected"], 2)
        self.assertEqual(report["totals"]["recovered"], 1)
        self.assertEqual(report["totals"]["unrecoverable"], 1)
        self.assertNotIn("written", report["totals"])

    def test_apply_recovers_matches_and_marks_the_rest_not_recorded(self) -> None:
        report = self._repair(apply=True)

        links = self._links()
        self.assertEqual(links[self.EMAILS[0]], OWN_REPO)
        self.assertEqual(links[self.EMAILS[1]], ASSIGNED_REPO)
        self.assertEqual(links[self.EMAILS[2]], "")
        self.assertEqual(report["totals"]["written"], 2)

    def test_replay_is_idempotent(self) -> None:
        self._repair(apply=True)
        after = self._links()

        report = self._repair(apply=True)

        self.assertEqual(self._links(), after)
        self.assertNotIn("written", report["totals"])

    def test_a_repository_that_is_not_public_is_never_written(self) -> None:
        report = self._repair(apply=True, public_check=lambda url: url != ASSIGNED_REPO)

        self.assertEqual(self._links()[self.EMAILS[1]], "")
        self.assertEqual(report["totals"]["recovered_not_public"], 1)

    def test_a_failed_public_check_hides_the_internal_link_until_a_rerun(self) -> None:
        self._repair(apply=True, public_check=lambda url: None)
        self.assertEqual(self._links()[self.EMAILS[1]], "")

        self._repair(apply=True)
        self.assertEqual(self._links()[self.EMAILS[1]], ASSIGNED_REPO)

    def test_the_report_carries_no_url_or_email(self) -> None:
        report = repr(self._repair(apply=False))

        for secret in (*self.EMAILS, OWN_REPO, ASSIGNED_REPO, "@"):
            self.assertNotIn(secret, report)
