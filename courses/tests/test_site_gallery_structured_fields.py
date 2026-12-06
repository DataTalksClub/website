"""The structured course-fields record stays out of the gallery table (issue #416).

ProjectRepoEnrichment.structured holds the course-structured-v1 record
written by the ingest run. The table once drew its pipeline fields as
"key: value" chips; they repeated the topic chips and read as debug output,
so the table now shows the topics only and the record stays on the row.
"""

from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Project,
    ProjectRepoEnrichment,
    ProjectSubmission,
    User,
)

DUE = timezone.now() + timedelta(days=7)

PIPELINE = {
    "schema": "course-structured-v1",
    "course_fields": {
        "orchestration": {
            "value": "Prefect",
            "confidence": "high",
            "evidence": "README: Prefect orchestrates the pipeline",
        },
        "warehouse": {
            "value": "BigQuery",
            "confidence": "high",
            "evidence": "README: BigQuery serves as the warehouse",
        },
    },
}


class RepoStructuredFieldsTests(TestCase):
    family: Course
    cohort: Cohort
    project: Project

    @classmethod
    def setUpTestData(cls):
        cls.family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        cls.cohort = Cohort.objects.create(
            course=cls.family,
            slug="de-zoomcamp-2026",
            identifier="2026",
            year=2026,
            title="Data Engineering Zoomcamp 2026",
            description="",
            visible=True,
        )
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="capstone-2026",
            title="Capstone 2026",
            submission_due_date=DUE,
            peer_review_due_date=DUE,
        )
        cls._enrichment(repo="learner/structured-project", structured=PIPELINE)
        cls._enrichment(repo="learner/structured-low", confidence="low", structured=PIPELINE)
        cls._enrichment(repo="learner/structured-null")
        for repo, suffix in (
            ("learner/structured-project", "one"),
            ("learner/structured-low", "two"),
            ("learner/structured-null", "three"),
        ):
            cls._submission(f"https://github.com/{repo}", suffix)

    @classmethod
    def _enrichment(cls, repo, **fields):
        fields.setdefault("confidence", "high")
        return ProjectRepoEnrichment.objects.create(repo=repo, repo_lower=repo.lower(), **fields)

    @classmethod
    def _submission(cls, github_link, suffix):
        user = User.objects.create_user(
            username=f"learner-structured-{suffix}",
            email=f"learner-structured-{suffix}@example.com",
            password="x",
        )
        enrollment = Enrollment.objects.create(student=user, course=cls.cohort)
        return ProjectSubmission.objects.create(
            project=cls.project,
            student=user,
            enrollment=enrollment,
            github_link=github_link,
            passed=True,
        )

    def test_structured_fields_stay_out_of_the_table(self):
        # The key:value pipeline facts read as debug output next to the topic
        # chips they repeat; the record stays on the row, the table shows
        # the topics only.
        response = self.client.get(reverse("all_projects"))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "warehouse: BigQuery")
        self.assertNotContains(response, "orchestration: Prefect")
