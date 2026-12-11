"""Course registration totals grouped by cohort through the management API."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from courses.models.cohort import (
    Course,
    CourseRegistration,
    RegistrationCampaign,
    User,
)
from courses.services.registration_totals_admin import course_registration_totals
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.course_catalog import make_cohort, make_family

SCOPES = ["courses.registrations.totals"]
CUTOVER = datetime(2026, 6, 1, tzinfo=UTC)


def _registration(
    campaign: RegistrationCampaign,
    email: str,
    *,
    cohort=None,
    status: str = CourseRegistration.Status.APPROVED,
    confirmed: bool = True,
) -> CourseRegistration:
    return CourseRegistration.objects.create(
        campaign=campaign,
        course=cohort,
        email=email,
        name="Synthetic learner",
        country="Germany",
        region="Europe",
        role=CourseRegistration.Role.DATA_ENGINEER,
        status=status,
        email_confirmed=confirmed,
    )


def _headers() -> dict[str, str]:
    staff = User.objects.create_user(
        username="reg-totals-staff", email="reg-totals-staff@example.com", is_staff=True
    )
    perms = Permission.objects.filter(
        content_type__app_label="courses", codename__in=["view_course"]
    )
    staff.user_permissions.set(perms)
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name="reg-totals",
        identity_snapshot="reg-totals",
        user=staff,
        created_by=staff,
    )
    principal.permissions.set(perms)
    generated = generate_token()
    APICredential.objects.create(
        principal=principal,
        name="reg-totals-token",
        prefix=generated.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(generated.secret),
        scopes=SCOPES,
        expires_at=timezone.now() + timedelta(days=1),
        created_by=staff,
    )
    return {"Authorization": f"Bearer {generated.raw}"}


class CourseRegistrationTotalsTests(TestCase):
    family: Course
    cohort_2026: Any
    cohort_2027: Any
    campaign: RegistrationCampaign
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls) -> None:
        cls.family = make_family("de-zoomcamp", "DE Zoomcamp")
        cls.cohort_2026 = make_cohort(cls.family, 2026)
        cls.cohort_2027 = make_cohort(cls.family, 2027)
        other_family = make_family("ml-zoomcamp", "ML Zoomcamp")
        other_cohort = make_cohort(other_family, 2026)
        cls.campaign = RegistrationCampaign.objects.create(
            slug="de-zoomcamp",
            title="DE Zoomcamp",
            current_course=cls.cohort_2027,
            registration_baseline_cohort=cls.cohort_2027,
            registration_baseline_count=100,
            registration_native_start_at=CUTOVER,
        )
        other_campaign = RegistrationCampaign.objects.create(
            slug="ml-zoomcamp", title="ML Zoomcamp", current_course=other_cohort
        )
        waiting_campaign = RegistrationCampaign.objects.create(
            slug="waiting-course", title="Waiting"
        )
        # Two pre-cutover rows (excluded from the site total) and three live rows.
        pre = [
            _registration(cls.campaign, f"pre-{index}@example.invalid", cohort=cls.cohort_2027)
            for index in range(2)
        ]
        CourseRegistration.objects.filter(pk__in=[row.pk for row in pre]).update(
            created_at=CUTOVER - timedelta(days=1)
        )
        for index in range(3):
            _registration(cls.campaign, f"live-{index}@example.invalid", cohort=cls.cohort_2027)
        _registration(
            cls.campaign,
            "pending@example.invalid",
            cohort=cls.cohort_2026,
            status=CourseRegistration.Status.PENDING,
            confirmed=False,
        )
        _registration(
            cls.campaign,
            "rejected@example.invalid",
            cohort=cls.cohort_2026,
            status=CourseRegistration.Status.REJECTED,
        )
        _registration(other_campaign, "ml@example.invalid", cohort=other_cohort)
        # Null-cohort "next cohort" rows on a campaign promoting nothing.
        for index in range(2):
            _registration(waiting_campaign, f"waiting-{index}@example.invalid")
        cls.headers = _headers()

    def test_service_groups_rows_applies_baseline_and_totals(self) -> None:
        body = course_registration_totals({})
        by_slug = {row["cohort_slug"]: row for row in body["cohorts"]}
        edition_2027 = by_slug["de-zoomcamp-2027"]
        self.assertEqual(edition_2027["rows"], 5)
        self.assertEqual(edition_2027["excluded_pre_cutover_rows"], 2)
        self.assertEqual(edition_2027["baseline_count"], 100)
        self.assertEqual(edition_2027["site_total"], 103)
        self.assertEqual(edition_2027["family_slug"], "de-zoomcamp")
        edition_2026 = by_slug["de-zoomcamp-2026"]
        self.assertEqual(edition_2026["rows"], 2)
        self.assertEqual(edition_2026["site_total"], 2)
        self.assertEqual(
            edition_2026["status"],
            {"pending": 1, "approved": 0, "rejected": 1},
        )
        totals = body["totals"]
        self.assertEqual(totals["rows"], 10)
        self.assertEqual(totals["rows_excluding_null_cohort"], 8)
        self.assertEqual(totals["site_total"], 8 - 2 + 100 + 2)
        self.assertEqual(body["null_cohort"]["rows"], 2)

    def test_api_lists_family_filter_and_unknown_family(self) -> None:
        body = self.client.get(
            "/api/v1/admin/courses/registrations/totals", headers=self.headers
        ).json()
        self.assertEqual(body["totals"]["rows"], 10)
        filtered = self.client.get(
            "/api/v1/admin/courses/registrations/totals",
            {"family": "de-zoomcamp"},
            headers=self.headers,
        )
        self.assertEqual(filtered.status_code, 200, filtered.content)
        payload = filtered.json()
        self.assertEqual(payload["family"], "de-zoomcamp")
        self.assertEqual(
            {row["cohort_slug"] for row in payload["cohorts"]},
            {"de-zoomcamp-2026", "de-zoomcamp-2027"},
        )
        self.assertIsNone(payload["null_cohort"])
        missing = self.client.get(
            "/api/v1/admin/courses/registrations/totals",
            {"family": "no-such-course"},
            headers=self.headers,
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(json.loads(missing.content)["error"]["code"], "unknown_course_family")

    def test_api_requires_the_totals_scope(self) -> None:
        response = self.client.get("/api/v1/admin/courses/registrations/totals")
        self.assertEqual(response.status_code, 401)
