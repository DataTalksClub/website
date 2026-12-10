"""The legacy import note is no longer written, and existing rows are repaired."""

from __future__ import annotations

from datetime import UTC, date, datetime

from django.test import TestCase

from scripts.prod.import_legacy_note_repair import LEGACY_NOTE, run


class LegacyNoteRepairTests(TestCase):
    def setUp(self) -> None:
        from courses.models import Cohort, Homework, Project

        due = datetime(2021, 9, 20, tzinfo=UTC)
        self.cohort = Cohort.objects.create(
            slug="ml-zoomcamp-2021",
            title="Machine Learning Zoomcamp 2021",
            description=f"Machine Learning Zoomcamp, 2021 cohort. {LEGACY_NOTE}",
            start_date=date(2021, 9, 1),
            end_date=date(2022, 1, 31),
        )
        self.homework = Homework.objects.create(
            course=self.cohort,
            slug="homework-1",
            title="Introduction to Machine Learning",
            description=LEGACY_NOTE,
            due_date=due,
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="project-midterm",
            title="Midterm project",
            description=LEGACY_NOTE,
            submission_due_date=due,
            peer_review_due_date=due,
        )
        self.authored = Homework.objects.create(
            course=self.cohort,
            slug="homework-2",
            title="Regression",
            description="Written by an author.",
            due_date=due,
        )

    def _reload(self) -> None:
        for row in (self.cohort, self.homework, self.project, self.authored):
            row.refresh_from_db()

    def test_a_dry_run_counts_and_writes_nothing(self) -> None:
        report = run(apply=False)

        self.assertEqual(report["mode"], "dry-run")
        self.assertEqual(report["matched"], {"cohorts": 1, "homeworks": 1, "projects": 1})
        self._reload()
        self.assertIn(LEGACY_NOTE, self.homework.description)

    def test_apply_replaces_the_note_and_leaves_authored_copy(self) -> None:
        from courses.services.curriculum_import import is_derived_cohort_description

        run(apply=True)

        self._reload()
        self.assertEqual(self.cohort.description, "Machine Learning Zoomcamp 2021 cohort.")
        self.assertTrue(is_derived_cohort_description(self.cohort.description))
        self.assertEqual(
            self.homework.description,
            "Machine Learning Zoomcamp 2021 homework: Introduction to Machine Learning.",
        )
        self.assertEqual(self.project.description, "")
        self.assertEqual(self.authored.description, "Written by an author.")

    def test_a_replay_matches_nothing(self) -> None:
        run(apply=True)

        self.assertEqual(run(apply=True)["matched"], {})
