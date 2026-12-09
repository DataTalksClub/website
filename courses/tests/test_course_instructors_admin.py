"""`dtc courses instructors` server side: read and replace a family's instructor list."""

import json
from datetime import timedelta
from typing import Any

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from courses.models.cohort import Course, User
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token


class CourseInstructorsAdminApiTests(TestCase):
    course: Course
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls):
        cls.course = Course.objects.create(
            slug="instructor-zoomcamp",
            title="Instructor Zoomcamp",
            instructors=[
                {"name": "Ada Lovelace", "url": "https://example.com/ada"},
                {"name": "Will Former", "url": ""},
            ],
        )
        staff = User.objects.create_user(
            username="instr-staff", email="instr-staff@example.com", password="pw"
        )
        perms = Permission.objects.filter(
            content_type__app_label="courses",
            codename__in=["read_course_launch", "manage_course_launch"],
        )
        staff.user_permissions.set(perms)
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="instr-cli",
            identity_snapshot="instr-cli",
            user=staff,
            created_by=staff,
        )
        principal.permissions.set(perms)
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="instr-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=["courses.instructors.read", "courses.instructors.set"],
            expires_at=timezone.now() + timedelta(days=1),
            created_by=staff,
        )
        cls.headers = {"Authorization": f"Bearer {generated.raw}"}

    url = "/api/v1/admin/courses/instructor-zoomcamp/instructors"

    def put(self, body):
        return self.client.put(
            self.url, data=json.dumps(body), content_type="application/json", headers=self.headers
        )

    def test_read_returns_the_ordered_list(self):
        response = self.client.get(self.url, headers=self.headers)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            [item["name"] for item in response.json()["instructors"]],
            ["Ada Lovelace", "Will Former"],
        )

    def test_set_replaces_the_list_in_order(self):
        response = self.put(
            {"instructors": [{"name": "Alan Turing"}, {"name": "Ada Lovelace", "url": ""}]}
        )

        self.assertEqual(response.status_code, 200, response.content)
        self.course.refresh_from_db()
        self.assertEqual(
            self.course.instructors,
            [{"name": "Alan Turing", "url": ""}, {"name": "Ada Lovelace", "url": ""}],
        )

    def test_set_rejects_a_bad_list(self):
        body: Any
        for body in (
            {"instructors": "Ada"},
            {"instructors": [{"name": ""}]},
            {"instructors": [{"name": "Ada", "url": "http://insecure"}]},
            {"instructors": [{"name": "Ada"}, {"name": "ada"}]},
            {"instructors": [{"name": "Ada", "photo": "x"}]},
            {"people": []},
        ):
            response = self.put(body)
            self.assertEqual(response.status_code, 400, body)
            self.assertEqual(response.json()["error"]["code"], "invalid_instructors")
        self.course.refresh_from_db()
        self.assertEqual(len(self.course.instructors), 2)

    def test_unknown_course_is_404_and_no_token_is_401(self):
        response = self.client.get("/api/v1/admin/courses/nope/instructors", headers=self.headers)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(self.client.get(self.url).status_code, 401)
