"""`dtc courses self-paced show|open`: a family's self-paced cohort and its campaign."""

import json
from datetime import date, timedelta

from django.contrib.auth.models import Permission
from django.test import TestCase
from django.utils import timezone

from courses.models import CohortSharedModule, SharedCurriculum, SharedModule
from courses.models.cohort import Cohort, Course, DeliveryMode, RegistrationCampaign, User
from courses.services.registration_campaigns import family_registration
from courses.services.self_paced import family_is_self_paced_only
from management_auth.constants import DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token


class SelfPacedAdminApiTests(TestCase):
    headers: dict[str, str]

    @classmethod
    def setUpTestData(cls):
        staff = User.objects.create_user(
            username="sp-staff", email="sp-staff@example.com", password="pw"
        )
        perms = Permission.objects.filter(
            content_type__app_label="courses",
            codename__in=["read_course_launch", "manage_course_launch"],
        )
        staff.user_permissions.set(perms)
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="sp-cli",
            identity_snapshot="sp-cli",
            user=staff,
            created_by=staff,
        )
        principal.permissions.set(perms)
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="sp-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=["courses.self_paced.read", "courses.self_paced.open"],
            expires_at=timezone.now() + timedelta(days=1),
            created_by=staff,
        )
        cls.headers = {"Authorization": f"Bearer {generated.raw}"}

    def family(self, slug: str, *, live_years=(2025, 2026), campaign: bool = True) -> Course:
        family = Course.objects.create(slug=slug, title=slug.replace("-", " ").title())
        for year in live_years:
            Cohort.objects.create(
                course=family,
                slug=f"{slug}-{year}",
                identifier=str(year),
                title=f"{family.title} {year}",
                description="x",
                year=year,
                start_date=date(year, 6, 1),
                end_date=date(year, 9, 1),
                finished=True,
                registration_url=(
                    f"https://courses.datatalks.club/register/{slug}/" if campaign else ""
                ),
            )
        if campaign:
            RegistrationCampaign.objects.create(slug=slug, title=family.title, is_active=True)
        return family

    def open(self, slug: str, body=None):
        return self.client.post(
            f"/api/v1/admin/courses/{slug}/self-paced",
            data=json.dumps(body or {}),
            content_type="application/json",
            headers=self.headers,
        )

    def test_open_creates_the_self_paced_cohort_once(self):
        family = self.family("pace-zoomcamp")
        curriculum = SharedCurriculum.objects.create(course=family, parser_version="t")
        for position, slug in enumerate(("intro", "rag"), start=1):
            SharedModule.objects.create(
                curriculum=curriculum, position=position, slug=slug, title=slug, published=True
            )

        first = self.open("pace-zoomcamp")
        self.assertEqual(first.status_code, 200, first.content)
        body = first.json()
        self.assertIn("cohort_created", body["changes"])
        cohort = Cohort.objects.get(course=family, delivery_mode=DeliveryMode.SELF_PACED)
        self.assertEqual(cohort.identifier, "self-paced")
        self.assertEqual(cohort.year, 2024)  # below the live editions: BETWEEN
        self.assertEqual(CohortSharedModule.objects.filter(cohort=cohort).count(), 2)
        self.assertFalse(family_is_self_paced_only(family))
        self.assertEqual(body["campaign"]["slug"], "pace-zoomcamp")

        again = self.open("pace-zoomcamp")
        self.assertEqual(again.json()["changes"], [])
        self.assertEqual(Cohort.objects.filter(course=family).count(), 3)

    def test_self_paced_only_family_gets_a_campaign_and_sorts_last(self):
        family = self.family("ops-zoomcamp", live_years=(2025,), campaign=False)
        self.assertFalse(family_registration(family))

        response = self.open("ops-zoomcamp", {"self_paced_only": True})
        self.assertEqual(response.status_code, 200, response.content)
        changes = response.json()["changes"]
        self.assertIn("campaign_created", changes)
        self.assertIn("campaign_bound", changes)
        cohort = Cohort.objects.get(course=family, delivery_mode=DeliveryMode.SELF_PACED)
        self.assertEqual(cohort.year, 2026)
        self.assertTrue(family_is_self_paced_only(family))
        offered = family_registration(family).campaign
        assert offered is not None
        self.assertEqual(offered.slug, "ops-zoomcamp")
        self.assertIsNone(offered.current_course)
        page = self.client.get(f"/courses/{family.slug}")
        self.assertContains(page, 'name="rollover"')
        self.assertContains(page, "Tell me if a live cohort is announced")

    def test_reopens_a_hidden_cohort(self):
        family = self.family("hidden-zoomcamp")
        self.open("hidden-zoomcamp")
        Cohort.objects.filter(course=family, delivery_mode=DeliveryMode.SELF_PACED).update(
            visible=False, finished=True
        )
        response = self.open("hidden-zoomcamp")
        self.assertIn("cohort_reopened", response.json()["changes"])
        cohort = Cohort.objects.get(course=family, delivery_mode=DeliveryMode.SELF_PACED)
        self.assertTrue(cohort.visible)
        self.assertFalse(cohort.finished)

    def test_genmedia_is_refused_and_errors_map(self):
        Course.objects.create(
            slug="production-ai-agents-generative-media", title="Production AI Agents"
        )
        refused = self.open("production-ai-agents-generative-media")
        self.assertEqual(refused.status_code, 409)
        self.assertEqual(refused.json()["error"]["code"], "excluded_course")
        self.assertFalse(Cohort.objects.filter(delivery_mode=DeliveryMode.SELF_PACED).exists())
        self.assertEqual(self.open("nope").status_code, 404)
        self.family("bad-zoomcamp")
        self.assertEqual(self.open("bad-zoomcamp", {"year": 1}).status_code, 400)
        self.assertEqual(
            self.client.get("/api/v1/admin/courses/bad-zoomcamp/self-paced").status_code, 401
        )

    def test_show_reads_the_state(self):
        self.family("read-zoomcamp")
        response = self.client.get(
            "/api/v1/admin/courses/read-zoomcamp/self-paced", headers=self.headers
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIsNone(response.json()["self_paced_cohort"])
        self.assertEqual(response.json()["campaign"]["slug"], "read-zoomcamp")
