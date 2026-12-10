"""Course catalogue fields and cohort project links through the management API."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from courses.models.cohort import Cohort, Course, User
from courses.models.project import Project
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token

SCOPES = [
    "courses.catalog.list",
    "courses.catalog.read",
    "courses.catalog.update",
    "courses.project.read",
    "courses.project.update",
]


def _headers(scopes: list[str], codenames: list[str], name: str) -> dict[str, str]:
    staff = User.objects.create_user(username=name, email=f"{name}@example.com", is_staff=True)
    perms = Permission.objects.filter(content_type__app_label="courses", codename__in=codenames)
    staff.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=name,
        identity_snapshot=name,
        user=staff,
        created_by=staff,
    )
    principal.permissions.set(perms)
    generated = generate_token()
    APICredential.objects.create(
        principal=principal,
        name=f"{name}-token",
        prefix=generated.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(generated.secret),
        scopes=scopes,
        expires_at=timezone.now() + timedelta(days=1),
        created_by=staff,
    )
    return {"Authorization": f"Bearer {generated.raw}"}


class CourseCatalogAdminApiTests(TestCase):
    course: Course
    cohort: Cohort
    project: Project
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.course = Course.objects.create(
            slug="media-agents",
            title="Production AI Agents for Generative Media",
            catalog_level="experienced",
            catalog_duration_weeks=4,
        )
        Course.objects.create(slug="de-zoomcamp", title="DE", outcome="Build pipelines.")
        cls.cohort = Cohort.objects.create(
            course=cls.course,
            identifier="2026",
            slug="media-agents-2026",
            title="Media 2026",
            year=2026,
        )
        due = datetime(2026, 12, 20, 23, tzinfo=UTC)
        cls.project = Project.objects.create(
            course=cls.cohort,
            slug="midterm",
            title="Midterm",
            submission_due_date=due,
            peer_review_due_date=due + timedelta(days=7),
        )
        cls.headers = _headers(
            SCOPES,
            ["view_course", "change_course", "view_project", "change_project"],
            "catalog-staff",
        )

    def patch(self, url: str, body: dict) -> Any:
        return self.client.patch(
            url, data=json.dumps(body), content_type="application/json", headers=self.headers
        )

    def test_list_and_read(self) -> None:
        listed = self.client.get("/api/v1/admin/course-catalog", headers=self.headers)
        self.assertEqual(listed.status_code, 200, listed.content)
        slugs = [row["course"] for row in listed.json()["courses"]]
        self.assertEqual(slugs, ["de-zoomcamp", "media-agents"])
        body = self.client.get(
            "/api/v1/admin/courses/media-agents/catalog", headers=self.headers
        ).json()
        self.assertEqual(body["outcome"], "")
        self.assertEqual(body["level"], "experienced")
        self.assertEqual(body["duration_weeks"], 4)
        self.assertIs(body["duration_from_cohort_dates"], False)

    def test_update_turns_the_cohort_span_length_on_and_off(self) -> None:
        url = "/api/v1/admin/courses/media-agents/catalog"
        turned_on = self.patch(url, {"duration_from_cohort_dates": True})

        self.assertEqual(turned_on.status_code, 200, turned_on.content)
        self.assertEqual(turned_on.json()["changed"], ["duration_from_cohort_dates"])
        self.assertIs(turned_on.json()["duration_from_cohort_dates"], True)
        self.course.refresh_from_db()
        self.assertTrue(self.course.catalog_duration_from_cohort_dates)
        self.assertEqual(self.course.catalog_duration_weeks, 4)

        turned_off = self.patch(url, {"duration_from_cohort_dates": False})

        self.assertEqual(turned_off.json()["duration_from_cohort_dates"], False)
        self.course.refresh_from_db()
        self.assertFalse(self.course.catalog_duration_from_cohort_dates)

    def test_update_changes_only_named_fields(self) -> None:
        response = self.patch(
            "/api/v1/admin/courses/media-agents/catalog",
            {"outcome": "  Build media agents.  "},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["changed"], ["outcome"])
        self.course.refresh_from_db()
        self.assertEqual(self.course.outcome, "Build media agents.")
        self.assertEqual(self.course.catalog_level, "experienced")
        self.assertEqual(self.course.catalog_duration_weeks, 4)

    def test_update_rejects_bad_values_without_writing(self) -> None:
        for body, code in (
            ({"nope": "x"}, "unknown_field"),
            ({}, "empty_update"),
            ({"level": "guru"}, "validation_error"),
            ({"duration_weeks": 0}, "invalid_field"),
            ({"duration_from_cohort_dates": "yes"}, "invalid_field"),
            ({"tools": "Docker"}, "invalid_field"),
            ({"outcome": "x", "fits": ["astronaut"]}, "validation_error"),
        ):
            with self.subTest(body=body):
                response = self.patch("/api/v1/admin/courses/media-agents/catalog", body)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["error"]["code"], code)
        self.course.refresh_from_db()
        self.assertEqual(self.course.outcome, "")

    def test_unknown_family_is_404(self) -> None:
        response = self.client.get("/api/v1/admin/courses/nope/catalog", headers=self.headers)
        self.assertEqual(response.json()["error"]["code"], "unknown_course")

    def test_project_read_and_update_by_identifier_slug_or_year(self) -> None:
        url = "https://github.com/DataTalksClub/x/blob/main/cohorts/2026/projects.md"
        for cohort in ("2026", "media-agents-2026"):
            body = self.client.get(
                f"/api/v1/admin/courses/media-agents/cohorts/{cohort}/projects/midterm",
                headers=self.headers,
            ).json()
            self.assertEqual(body["project"], "midterm")
        response = self.patch(
            "/api/v1/admin/courses/media-agents/cohorts/2026/projects/midterm",
            {"instructions_url": url, "description": "Build a model."},
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["changed"], ["description", "instructions_url"])
        self.project.refresh_from_db()
        self.assertEqual(self.project.instructions_url, url)
        bad = self.patch(
            "/api/v1/admin/courses/media-agents/cohorts/2026/projects/midterm",
            {"instructions_url": "ftp://x"},
        )
        self.assertEqual(bad.status_code, 400)
        missing = self.client.get(
            "/api/v1/admin/courses/media-agents/cohorts/2026/projects/nope",
            headers=self.headers,
        )
        self.assertEqual(missing.json()["error"]["code"], "unknown_project")

    def test_scope_without_permission_is_denied(self) -> None:
        reader = _headers(["courses.catalog.update"], ["view_course"], "catalog-reader")
        response = self.client.patch(
            "/api/v1/admin/courses/media-agents/catalog",
            data='{"outcome": "x"}',
            content_type="application/json",
            headers=reader,
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get("/api/v1/admin/course-catalog").status_code, 401)
