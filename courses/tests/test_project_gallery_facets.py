"""Gallery facet filters: options, coverage, application and card chips."""

from __future__ import annotations

from django.test import SimpleTestCase, TestCase

from courses.models import ProjectRepoEnrichment, ProjectRepoFacet
from courses.services import project_gallery_facets as gallery


class GalleryFacetPureTests(SimpleTestCase):
    def test_candidate_params_by_scope(self) -> None:
        self.assertNotIn("warehouse", gallery.candidate_params(""))
        self.assertIn("warehouse", gallery.candidate_params("de"))
        self.assertNotIn("vector_store", gallery.candidate_params("de"))
        self.assertIn("ai_tools", gallery.candidate_params("adt"))

    def test_valid_values(self) -> None:
        self.assertTrue(gallery.valid_value("cloud", "gcp", ""))
        self.assertFalse(gallery.valid_value("cloud", "none", ""))
        self.assertFalse(gallery.valid_value("deployment", "live", ""))
        self.assertFalse(gallery.valid_value("deployment", "local-only", ""))
        self.assertTrue(gallery.valid_value("practice", "docker", ""))
        self.assertFalse(gallery.valid_value("warehouse", "bigquery", ""))
        self.assertTrue(gallery.valid_value("warehouse", "bigquery", "de"))

    def test_cache_allowlist_names_every_facet_param(self) -> None:
        from core.cache_policy import GALLERY_FACET_PARAMS

        self.assertEqual(GALLERY_FACET_PARAMS, gallery.FACET_PARAMS)

    def test_card_chips_follow_the_fixed_order(self) -> None:
        rows = [
            ("warehouse", "bigquery"),
            ("cloud", "none"),
            ("cloud", "gcp"),
            ("orchestrator", "kestra"),
            ("domain", "sports"),
        ]
        self.assertEqual(gallery.card_chips(rows), ["GCP", "BigQuery", "Kestra"])


class GalleryFacetQueryTests(TestCase):
    def test_options_hide_low_coverage_and_count_repos(self) -> None:
        slugs = {f"o/r{i}" for i in range(8)}
        rows = {
            slug: ProjectRepoEnrichment.objects.create(repo=slug, repo_lower=slug)
            for slug in sorted(slugs)
        }
        # cloud on 3 of 8 repos (37.5%): shown; app_type on 1 of 8: hidden.
        for slug, value in (("o/r0", "gcp"), ("o/r1", "gcp"), ("o/r2", "aws")):
            ProjectRepoFacet.objects.create(
                enrichment=rows[slug], key="cloud", value=value, confidence="high"
            )
        ProjectRepoFacet.objects.create(
            enrichment=rows["o/r3"], key="app_type", value="api", confidence="high"
        )
        filters = {item.param: item for item in gallery.facet_filters(slugs, "")}
        self.assertEqual(set(filters), {"cloud"})
        self.assertEqual(filters["cloud"].choices, [("gcp", "GCP (2)"), ("aws", "AWS (1)")])


class GalleryFacetPageTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from courses.models import Cohort, Course, Enrollment, Project, ProjectSubmission, User

        family = Course.objects.create(slug="de-zoomcamp", title="DE Zoomcamp", visible=True)
        cohort = Cohort.objects.create(
            course=family,
            slug="de-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="DE 2025",
            visible=True,
        )
        due = timezone.now() + timedelta(days=7)
        project = Project.objects.create(
            course=cohort,
            slug="capstone",
            title="Capstone",
            submission_due_date=due,
            peer_review_due_date=due,
        )
        for index, cloud in enumerate(("gcp", "gcp", "aws")):
            slug = f"learner/pipeline-{index}"
            link = f"https://github.com/{slug}"
            user = User.objects.create_user(
                username=f"u{index}", email=f"u{index}@example.com", password="x"
            )
            ProjectSubmission.objects.create(
                project=project,
                student=user,
                enrollment=Enrollment.objects.create(student=user, course=cohort),
                github_link=link,
                passed=True,
            )
            row = ProjectRepoEnrichment.objects.create(
                repo=slug,
                repo_lower=slug,
                card_summary=f"Batch pipeline number {index} for city data.",
                confidence="high",
                facets_version="project-facets-v1",
            )
            facts = [("cloud", cloud), ("warehouse", "bigquery")]
            for key, value in facts:
                ProjectRepoFacet.objects.create(
                    enrichment=row, key=key, value=value, confidence="high"
                )

        # A folder inside learner/pipeline-0 (a gcp repo): its own key, no facets.
        user = User.objects.create_user(username="uf", email="uf@example.com", password="x")
        ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=Enrollment.objects.create(student=user, course=cohort),
            github_link="https://github.com/learner/pipeline-0/tree/main/side-project",
            passed=True,
        )

    def test_facet_filter_narrows_and_shows_clickable_chips_without_dropdowns(self) -> None:
        from django.urls import reverse

        url = reverse("all_projects")
        course = {"course": "de-zoomcamp"}
        everything = self.client.get(url, course)
        self.assertEqual(everything.status_code, 200)
        # Facet dropdowns are removed from the filter form, while clickable
        # facet pills stay rendered and filter via query params.
        self.assertNotContains(everything, "data-facet")
        self.assertNotContains(everything, "Live demo")
        self.assertContains(everything, 'class="chip chip-plain gallery-facet-chip"')
        self.assertContains(everything, "cloud=gcp")
        self.assertContains(everything, "warehouse=bigquery")
        self.assertContains(everything, ">BigQuery</a>")

        gcp = self.client.get(url, {**course, "cloud": "gcp"})
        # The folder inside learner/pipeline-0 does not inherit its repo's facets.
        repos = {row.project_key for row in gcp.context["submissions"]}
        self.assertEqual(repos, {"learner/pipeline-0", "learner/pipeline-1"})
        # Active filter pill appears in the filter bar and can be dismissed.
        self.assertContains(gcp, 'aria-label="Remove GCP filter"')
        self.assertContains(gcp, 'class="chip chip-plain gallery-facet-chip is-active"')

    def test_unknown_facet_value_is_ignored(self) -> None:
        from django.urls import reverse

        response = self.client.get(
            reverse("all_projects"), {"course": "de-zoomcamp", "cloud": "mars"}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["submissions"]), 4)
