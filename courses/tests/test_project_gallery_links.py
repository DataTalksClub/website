"""A project submitted as a folder inside a bigger repository.

Learners often submit ``github.com/<owner>/<notes-repo>/tree/<ref>/<folder>``.
The folder is the project: the gallery links the folder (not the repository
root), names it from the folder's own enrichment row, and never borrows the
notes repository's title, summary or coursework flag. Staff correct links and
titles through the compatibility API that backs ``dtc courses``.
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from api.tests.staff_credentials import issue_staff_bearer
from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Project,
    ProjectRepoEnrichment,
    ProjectSubmission,
    User,
)
from courses.services.project_gallery_links import (
    ProjectLinkError,
    github_location,
    project_key,
    upsert_project_titles,
)

DUE = timezone.now() + timedelta(days=7)
FOLDER_LINK = "https://github.com/Learner/ML-Zoomcamp/tree/main/midterm_project"


class GithubLocationTests(TestCase):
    def test_folder_file_and_root_keys(self) -> None:
        self.assertEqual(project_key(FOLDER_LINK), "learner/ml-zoomcamp/midterm_project")
        self.assertEqual(
            project_key("https://github.com/a/b/blob/main/proj/notebook.ipynb"), "a/b/proj"
        )
        self.assertEqual(project_key("https://github.com/a/b/blob/main/notebook.ipynb"), "a/b")
        self.assertEqual(project_key("https://github.com/a/b/blob/main/7_project"), "a/b/7_project")
        self.assertEqual(project_key("https://github.com/a/b.git"), "a/b")
        self.assertEqual(project_key("https://github.com/a/b/tree/main"), "a/b")
        self.assertEqual(project_key("https://github.com/a/b/commit/abc"), "a/b")
        self.assertEqual(project_key("https://gitlab.com/a/b"), "")
        location = github_location("https://github.com/a/b/tree/main/Midterm%20Project")
        assert location is not None
        self.assertEqual((location.ref, location.path), ("main", "Midterm Project"))


class FolderSubmissionGalleryTests(TestCase):
    family: Course
    cohort: Cohort
    project: Project
    submission: ProjectSubmission

    @classmethod
    def setUpTestData(cls) -> None:
        cls.family = Course.objects.create(slug="ml-zoomcamp", title="Machine Learning Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=cls.family,
            slug="ml-zoomcamp-2021",
            identifier="2021",
            year=2021,
            title="Machine Learning Zoomcamp 2021",
            description="",
            visible=True,
        )
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="project-midterm",
            title="Midterm project",
            submission_due_date=DUE,
            peer_review_due_date=DUE,
        )
        ProjectRepoEnrichment.objects.create(
            repo="Learner/ML-Zoomcamp",
            repo_lower="learner/ml-zoomcamp",
            effective_url="https://github.com/Learner/ML-Zoomcamp",
            is_coursework=True,
            title="Machine Learning Exercise Notebooks",
            title_source="model",
        )
        user = User.objects.create_user(username="learner", email="l@example.com", password="x")
        enrollment = Enrollment.objects.create(student=user, course=cls.cohort)
        cls.submission = ProjectSubmission.objects.create(
            project=cls.project,
            student=user,
            enrollment=enrollment,
            github_link=FOLDER_LINK,
            passed=True,
        )

    def row(self):  # type: ignore[no-untyped-def]
        response = self.client.get(reverse("all_projects"))
        for row in response.context["submissions"]:
            if row.id == self.submission.id:
                return response, row
        self.fail("submission missing from the gallery page")

    def test_folder_is_linked_and_notes_repo_never_names_it(self) -> None:
        response, row = self.row()

        self.assertIsNone(row.repo_enrichment)
        self.assertEqual(row.repository_url, FOLDER_LINK)
        self.assertNotContains(response, "Machine Learning Exercise Notebooks")
        self.assertNotContains(response, 'href="https://github.com/Learner/ML-Zoomcamp"')

    def test_folder_row_names_the_project(self) -> None:
        report = upsert_project_titles(
            [
                {
                    "repo": "Learner/ML-Zoomcamp/midterm_project",
                    "title": "Car Price Prediction",
                    "title_source": "readme",
                    "is_coursework": False,
                }
            ]
        )
        self.assertEqual(report["counts"]["created"], 1)

        response, row = self.row()

        self.assertEqual(row.repo_enrichment.title, "Car Price Prediction")
        self.assertFalse(row.repo_enrichment.is_coursework)
        self.assertContains(response, "Car Price Prediction")
        self.assertEqual(row.repository_url, FOLDER_LINK)

    def test_renamed_repository_keeps_the_folder(self) -> None:
        ProjectRepoEnrichment.objects.filter(repo_lower="learner/ml-zoomcamp").update(
            effective_url="https://github.com/Learner/ml-notes"
        )

        _, row = self.row()

        self.assertEqual(
            row.repository_url, "https://github.com/Learner/ml-notes/tree/main/midterm_project"
        )

    def test_title_rows_are_validated_before_any_write(self) -> None:
        with self.assertRaises(ProjectLinkError):
            upsert_project_titles(
                [
                    {"repo": "Learner/ML-Zoomcamp/a", "title": "Fine Title"},
                    {"repo": "DataTalksClub/machine-learning-zoomcamp", "title": "Nope"},
                ]
            )
        self.assertFalse(ProjectRepoEnrichment.objects.filter(repo_lower="learner/ml-zoomcamp/a"))

    def test_staff_api_sets_link_and_titles(self) -> None:
        staff = User.objects.create_user(
            username="staff", email="s@example.com", password="x", is_staff=True
        )
        auth = issue_staff_bearer(staff)
        url = (
            f"/api/courses/{self.cohort.slug}/projects/by-slug/{self.project.slug}"
            f"/submissions/{self.submission.id}/"
        )
        deep = "https://github.com/Learner/ML-Zoomcamp/tree/main/capstone"

        response = self.client.patch(
            url,
            data=json.dumps({"github_link": deep}),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["previous_github_link"], FOLDER_LINK)
        self.submission.refresh_from_db()
        self.assertEqual(self.submission.github_link, deep)

        response = self.client.post(
            "/api/project-gallery/titles/",
            data=json.dumps(
                {
                    "rows": [
                        {"repo": "Learner/ML-Zoomcamp/capstone", "title": "Dog Breed Classifier"}
                    ]
                }
            ),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["counts"]["created"], 1)

    def test_staff_api_refuses_internal_repositories_and_learner_tokens(self) -> None:
        staff = User.objects.create_user(
            username="staff2", email="s2@example.com", password="x", is_staff=True
        )
        url = (
            f"/api/courses/{self.cohort.slug}/projects/by-slug/{self.project.slug}"
            f"/submissions/{self.submission.id}/"
        )
        response = self.client.patch(
            url,
            data=json.dumps({"github_link": "https://github.com/DataTalksClub/zoomcamp-scoring"}),
            content_type="application/json",
            HTTP_AUTHORIZATION=issue_staff_bearer(staff),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "internal_repository")

        response = self.client.post(
            "/api/project-gallery/titles/",
            data=json.dumps({"rows": []}),
            content_type="application/json",
        )
        self.assertIn(response.status_code, {401, 403})

    def test_staff_api_sets_submission_status_without_touching_certificate(self) -> None:
        cert_url = "https://certificate.datatalks.club/ml-zoomcamp/2021/abc123.pdf"
        self.submission.enrollment.certificate_url = cert_url
        self.submission.enrollment.save(update_fields=["certificate_url"])
        self.submission.project_score = 16
        self.submission.total_score = 20
        self.submission.save(update_fields=["project_score", "total_score"])

        staff = User.objects.create_user(
            username="staff_status", email="ss@example.com", password="x", is_staff=True
        )
        auth = issue_staff_bearer(staff)
        url = (
            f"/api/courses/{self.cohort.slug}/projects/by-slug/{self.project.slug}"
            f"/submissions/{self.submission.id}/status/"
        )

        response = self.client.patch(
            url,
            data=json.dumps({"passed": False, "project_score": 0, "total_score": 0}),
            content_type="application/json",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["changed"])
        self.assertTrue(payload["previous_passed"])
        self.assertFalse(payload["passed"])
        self.assertEqual(payload["project_score"], 0)
        self.assertEqual(payload["total_score"], 0)
        self.assertTrue(payload["certificate_preserved"])

        self.submission.refresh_from_db()
        self.submission.enrollment.refresh_from_db()
        self.assertFalse(self.submission.passed)
        self.assertEqual(self.submission.project_score, 0)
        self.assertEqual(self.submission.total_score, 0)
        self.assertEqual(self.submission.enrollment.certificate_url, cert_url)

    def test_staff_api_empty_audit_lists_low_confidence_and_empty_passed_submissions(self) -> None:
        staff = User.objects.create_user(
            username="staff_audit", email="sa@example.com", password="x", is_staff=True
        )
        auth = issue_staff_bearer(staff)

        user_ok = User.objects.create_user(username="ok", email="ok@example.com", password="x")
        enr_ok = Enrollment.objects.create(student=user_ok, course=self.cohort)
        ProjectSubmission.objects.create(
            project=self.project,
            student=user_ok,
            enrollment=enr_ok,
            github_link="https://github.com/ok/real-project",
            passed=True,
            project_score=18,
            total_score=18,
        )
        ProjectRepoEnrichment.objects.create(
            repo="ok/real-project",
            repo_lower="ok/real-project",
            confidence="high",
            card_summary="Real ML pipeline predicting house prices.",
        )

        user_empty = User.objects.create_user(
            username="empty", email="empty@example.com", password="x"
        )
        enr_empty = Enrollment.objects.create(student=user_empty, course=self.cohort)
        empty_sub = ProjectSubmission.objects.create(
            project=self.project,
            student=user_empty,
            enrollment=enr_empty,
            github_link="https://github.com/empty/blank-repo",
            passed=True,
            project_score=12,
            total_score=12,
        )
        ProjectRepoEnrichment.objects.create(
            repo="empty/blank-repo",
            repo_lower="empty/blank-repo",
            confidence="low",
            card_summary="Data engineering project repository with no code or documentation yet.",
        )

        response = self.client.get(
            "/api/project-gallery/empty-audit/",
            HTTP_AUTHORIZATION=auth,
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        candidate_ids = {item["id"] for item in payload["candidates"]}
        self.assertIn(empty_sub.id, candidate_ids)
        self.assertNotIn(
            ProjectSubmission.objects.get(student=user_ok).id,
            candidate_ids,
        )
