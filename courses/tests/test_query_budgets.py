"""Query-budget and crawler-handling regression tests (t4286u / t4317u).

Pins the warm-render SQL round-trip ceilings on the homepage (``/``) and
course family pages (``/courses/<slug>``), verifies that cohort projects do
not trigger an N+1 query per cohort, verifies immediate write invalidation of
the stamp cache, and pins leaderboard student-page crawler controls.
"""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from core.models import Sponsor, SponsorPlacementAssignment
from core.ttl_cache import clear_all_ttl_caches
from core.views import PRODUCTION_ROBOTS_BODY
from courses.models import (
    Cohort,
    Course,
    CourseRegistration,
    DeliveryMode,
    Enrollment,
    Homework,
    Project,
    ProjectRepoEnrichment,
    ProjectSubmission,
    RegistrationCampaign,
)

User = get_user_model()


class WarmRenderQueryBudgetTests(TestCase):
    """Pin warm-render SQL query budgets for ``/`` and ``/courses/<slug>``."""

    def setUp(self) -> None:
        clear_all_ttl_caches()
        self.addCleanup(clear_all_ttl_caches)

        self.family = Course.objects.create(
            slug="budget-zoomcamp",
            title="Budget Zoomcamp",
            description="Hands-on engineering course.",
            visible=True,
        )
        today = timezone.localdate()
        self.cohorts: list[Cohort] = []
        for idx in range(6):
            year = today.year - 4 + idx
            cohort = Cohort.objects.create(
                course=self.family,
                slug=f"budget-zoomcamp-{year}",
                identifier=str(year),
                year=year,
                title=f"Budget Zoomcamp {year}",
                visible=True,
                delivery_mode=DeliveryMode.LIVE.value,
                start_date=(
                    today + timedelta(days=30)
                    if idx == 5
                    else today - timedelta(days=365 * (5 - idx))
                ),
                finished=idx < 5,
            )
            self.cohorts.append(cohort)
            Project.objects.create(
                course=cohort,
                slug=f"capstone-{year}",
                title=f"Capstone {year}",
                submission_due_date=timezone.now() + timedelta(days=60),
                peer_review_due_date=timezone.now() + timedelta(days=67),
            )

        self.latest_cohort = self.cohorts[-1]
        Homework.objects.create(
            course=self.latest_cohort,
            slug="hw-1",
            title="Homework 1",
            due_date=timezone.now() + timedelta(days=14),
        )
        self.campaign = RegistrationCampaign.objects.create(
            slug="budget-zoomcamp",
            title="Budget Zoomcamp",
            current_course=self.latest_cohort,
            is_active=True,
        )

        self.student = User.objects.create_user(
            username="budget-student",
            email="budget-student@example.com",
            password="test-password-123",
        )
        enrollment = Enrollment.objects.create(
            student=self.student,
            course=self.cohorts[0],
            display_name="Budget Learner",
            certificate_url="https://example.com/cert/1",
            # A scored learner: before any score the leaderboard shows its
            # empty state instead of student rows.
            total_score=10,
        )
        past_project = Project.objects.get(course=self.cohorts[0])
        for i in range(6):
            ProjectSubmission.objects.create(
                project=past_project,
                student=self.student,
                enrollment=enrollment,
                github_link=f"https://github.com/example/project-{i}",
                commit_id=f"abc{i}",
                passed=True,
            )
        # The family page showcases only well-described projects (68ea9375):
        # one is, so the proof gallery draws its card and nofollow byline.
        ProjectRepoEnrichment.objects.create(
            repo="example/project-0",
            repo_lower="example/project-0",
            card_summary="A budget learner's capstone.",
            confidence="high",
            availability="live",
            showcase_ok=True,
        )
        CourseRegistration.objects.create(
            campaign=self.campaign,
            course=self.latest_cohort,
            user=self.student,
            email=self.student.email,
            email_normalized=self.student.email.lower(),
        )

        for pos in range(1, 5):
            sponsor = Sponsor.objects.create(
                key=f"budget-sponsor-{pos}",
                name=f"Budget Sponsor {pos}",
                url=f"https://sponsor{pos}.example.com",
                tagline="Supporting learners",
                featured_on_home=True,
                lifecycle=Sponsor.Lifecycle.ACTIVE,
                source="studio",
                revision=1,
            )
            SponsorPlacementAssignment.objects.create(
                sponsor=sponsor,
                placement_key="public_directory",
                position=pos,
                enabled=True,
            )

    def test_home_warm_render_at_most_15_queries(self) -> None:
        # Warm the process caches (stamps, catalogue, chrome, sponsors).
        warm = self.client.get("/")
        self.assertEqual(warm.status_code, 200)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(queries),
            15,
            f"Warm / ran {len(queries)} queries (budget <= 15): "
            + "; ".join(q["sql"][:120] for q in queries),
        )

    def test_course_family_warm_render_anon_at_most_12_queries_and_no_cohort_n_plus_1(self) -> None:
        url = reverse("course_family", args=[self.family.slug])
        warm = self.client.get(url)
        self.assertEqual(warm.status_code, 200)

        with CaptureQueriesContext(connection) as queries_6:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(queries_6),
            12,
            f"Warm anon {url} ran {len(queries_6)} queries (budget <= 12): "
            + "; ".join(q["sql"][:120] for q in queries_6),
        )

        # Adding 4 more cohorts + projects must NOT increase the warm query count.
        for extra in range(4):
            year = 2015 + extra
            cohort = Cohort.objects.create(
                course=self.family,
                slug=f"budget-zoomcamp-{year}",
                identifier=str(year),
                year=year,
                title=f"Budget Zoomcamp {year}",
                visible=True,
                delivery_mode=DeliveryMode.LIVE.value,
                start_date=date(year, 1, 15),
                finished=True,
            )
            Project.objects.create(
                course=cohort,
                slug=f"capstone-{year}",
                title=f"Capstone {year}",
                submission_due_date=timezone.now() - timedelta(days=365),
                peer_review_due_date=timezone.now() - timedelta(days=358),
            )

        # Re-warm after the write invalidated stamp caches.
        self.assertEqual(self.client.get(url).status_code, 200)
        with CaptureQueriesContext(connection) as queries_10:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            len(queries_10),
            len(queries_6),
            f"Cohort count grew from 6 to 10 and queries grew from "
            f"{len(queries_6)} to {len(queries_10)}",
        )

    def test_course_family_warm_render_authenticated_at_most_15_queries(self) -> None:
        self.client.force_login(self.student)
        url = reverse("course_family", args=[self.family.slug])
        warm = self.client.get(url)
        self.assertEqual(warm.status_code, 200)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertLessEqual(
            len(queries),
            15,
            f"Warm logged-in {url} ran {len(queries)} queries (budget <= 15): "
            + "; ".join(q["sql"][:120] for q in queries),
        )

    def test_stamp_cache_invalidates_immediately_on_model_write(self) -> None:
        from core.sponsors import public_home_sponsors

        before = public_home_sponsors()
        self.assertEqual(len(before), 4)

        extra = Sponsor.objects.create(
            key="budget-sponsor-new",
            name="Budget Sponsor New",
            url="https://sponsor-new.example.com",
            tagline="Fresh sponsor",
            featured_on_home=True,
            lifecycle=Sponsor.Lifecycle.ACTIVE,
            source="studio",
            revision=1,
        )
        SponsorPlacementAssignment.objects.create(
            sponsor=extra,
            placement_key="public_directory",
            position=5,
            enabled=True,
        )

        after = public_home_sponsors()
        self.assertEqual(len(after), 5)
        self.assertIn("Budget Sponsor New", [s["name"] for s in after])

    @override_settings(NOINDEX=False)
    def test_leaderboard_student_pages_disallowed_in_robots_and_nofollow_in_links(self) -> None:
        robots = self.client.get("/robots.txt")
        self.assertEqual(robots.status_code, 200)
        self.assertIn("Disallow: /courses/*/leaderboard/\n", robots.content.decode())
        self.assertEqual(robots.content.decode(), PRODUCTION_ROBOTS_BODY)

        family_response = self.client.get(reverse("course_family", args=[self.family.slug]))
        self.assertEqual(family_response.status_code, 200)
        self.assertContains(family_response, 'rel="nofollow"')

        leaderboard_url = reverse(
            "cohort_leaderboard",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": self.cohorts[0].identifier,
            },
        )
        leaderboard_response = self.client.get(leaderboard_url)
        self.assertEqual(leaderboard_response.status_code, 200)
        self.assertContains(leaderboard_response, 'rel="nofollow"')

    def test_course_family_does_not_load_full_people_catalogue_or_events(self) -> None:
        self.family.instructors = [{"name": "Ada Lovelace", "url": ""}]
        self.family.save(update_fields=["instructors"])
        url = reverse("course_family", args=[self.family.slug])

        with (
            patch(
                "content.catalogue.people_by_slug",
                side_effect=AssertionError("people_by_slug must not be called"),
            ),
            patch(
                "content.catalogue.people_by_path",
                side_effect=AssertionError("people_by_path must not be called"),
            ),
            patch(
                "content.catalogue._people",
                side_effect=AssertionError("_people must not be called"),
            ),
        ):
            with CaptureQueriesContext(connection) as cold_queries:
                cold = self.client.get(url)
            self.assertEqual(cold.status_code, 200)
            self.assertFalse(
                any("events_event" in q["sql"] for q in cold_queries),
                "Cold /courses/<slug> must not query events_event",
            )

            with CaptureQueriesContext(connection) as warm_queries:
                warm = self.client.get(url)
            self.assertEqual(warm.status_code, 200)
            self.assertLessEqual(
                len(warm_queries),
                12,
                f"Warm anon {url} with instructors ran {len(warm_queries)} queries (budget <= 12): "
                + "; ".join(q["sql"][:120] for q in warm_queries),
            )
            self.assertIn('<meta property="og:image"', warm.content.decode())


def _clear_process_local_ttl_caches() -> None:
    """Forget every per-process TTL cache, keeping the shared (Redis) ones.

    That is what another Gunicorn worker -- or this one after its local TTLs
    lapsed -- sees: the shared entries a previous render stored, nothing else.
    """

    from core.ttl_cache import MonotonicTTLCache, _registered_caches

    for registered in list(_registered_caches):
        if isinstance(registered, MonotonicTTLCache):
            registered.clear()


class FamilyPageSharedCacheTests(WarmRenderQueryBudgetTests):
    """``/courses/<slug>`` reuses viewer-independent reads across workers (intake 894c9572)."""

    def _other_worker_queries(self, url: str) -> list[dict]:
        self.assertEqual(self.client.get(url).status_code, 200)
        _clear_process_local_ttl_caches()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return queries.captured_queries

    @staticmethod
    def _tables(queries: list[dict]) -> list[str]:
        import re

        return [
            match.group(1) if (match := re.search(r'FROM "([a-z0-9_]+)"', q["sql"])) else ""
            for q in queries
        ]

    def test_other_worker_anon_render_reads_family_data_from_shared_cache(self) -> None:
        url = reverse("course_family", args=[self.family.slug])
        tables = self._tables(self._other_worker_queries(url))
        for table in (
            "courses_course_family",
            "courses_course",
            "courses_project",
            "courses_projectsubmission",
            "courses_projectrepoenrichment",
            "courses_enrollment",
            "courses_testimonial",
        ):
            self.assertNotIn(table, tables, tables)

    def test_other_worker_signed_in_render_reads_only_viewer_rows(self) -> None:
        self.client.force_login(self.student)
        url = reverse("course_family", args=[self.family.slug])
        queries = self._other_worker_queries(url)
        tables = self._tables(queries)
        for table in ("courses_course_family", "courses_course", "courses_project"):
            self.assertNotIn(table, tables, tables)
        # The family page draws no viewer submission state, so its public half
        # is built for no viewer and reads none (intake 912defc0).
        self.assertNotIn("courses_projectsubmission", tables, tables)
        # Cross-sell reuses the page's one load of the active campaigns.
        active_campaign_loads = [
            q
            for q in queries
            if 'FROM "courses_registrationcampaign"' in q["sql"]
            and '"courses_registrationcampaign"."is_active"' in q["sql"]
        ]
        self.assertEqual(len(active_campaign_loads), 1, tables)

    def test_family_writes_show_on_the_next_render_from_any_worker(self) -> None:
        url = reverse("course_family", args=[self.family.slug])
        self.assertEqual(self.client.get(url).status_code, 200)
        Project.objects.create(
            course=self.latest_cohort,
            slug="fresh-capstone",
            title="Fresh Capstone Project",
            submission_due_date=timezone.now() + timedelta(days=30),
            peer_review_due_date=timezone.now() + timedelta(days=37),
        )
        self.family.title = "Renamed Budget Zoomcamp"
        self.family.save(update_fields=["title"])
        _clear_process_local_ttl_caches()
        response = self.client.get(url)
        self.assertContains(response, "Fresh Capstone Project")
        self.assertContains(response, "Renamed Budget Zoomcamp")

    def test_hidden_family_is_404_after_cached_render(self) -> None:
        url = reverse("course_family", args=[self.family.slug])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.family.visible = False
        self.family.save(update_fields=["visible"])
        _clear_process_local_ttl_caches()
        self.assertNotEqual(self.client.get(url).status_code, 200)
