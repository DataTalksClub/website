"""Gallery rendering of ProjectRepoEnrichment (issue #416 experiment).

The enrichment table is repository-side data ingested out-of-band; the
gallery must annotate submission rows by repo slug (case-insensitively),
fall back to plain rendering when a repository has no row, route moved
repositories to their effective URL, keep gone repositories unlinked but
visible, and exclude them only when the visitor asks for it.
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


class RepoEnrichmentGalleryTests(TestCase):
    family: Course
    cohort: Cohort
    project: Project
    rich: ProjectRepoEnrichment
    rich_submission: ProjectSubmission
    low_submission: ProjectSubmission
    gone_submission: ProjectSubmission
    coursework_submission: ProjectSubmission
    unknown_submission: ProjectSubmission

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
        cls.rich = cls._enrichment(
            repo="Learner/rich-project",
            card_summary="Streaming pipeline for city bike trips with dbt models.",
            topics="dbt,kafka,streaming",
            confidence="high",
            effective_url="https://github.com/learner/renamed-project",
            improvements="Documents throughput but never states the cluster size.",
        )
        cls._enrichment(
            repo="learner/low-project",
            card_summary="A write-up the analysts could not ground.",
            confidence="low",
        )
        cls._enrichment(
            repo="learner/gone-project",
            is_unavailable=True,
            availability="repo no longer exists (404)",
        )
        cls._enrichment(
            repo="learner/homework-dumps",
            card_summary="Collection of homework notebooks.",
            confidence="medium",
            is_coursework=True,
        )
        cls.rich_submission = cls._submission("https://github.com/LEARNER/RICH-PROJECT/tree/main")
        cls.low_submission = cls._submission("https://github.com/learner/low-project")
        cls.gone_submission = cls._submission("https://github.com/learner/gone-project")
        cls.coursework_submission = cls._submission("https://github.com/learner/homework-dumps")
        cls.unknown_submission = cls._submission("https://github.com/learner/never-analyzed")

    @classmethod
    def _enrichment(cls, repo, **fields):
        fields.setdefault("confidence", "")
        return ProjectRepoEnrichment.objects.create(repo=repo, repo_lower=repo.lower(), **fields)

    @classmethod
    def _submission(cls, github_link):
        count = ProjectSubmission.objects.count()
        user = User.objects.create_user(
            username=f"learner-{count}",
            email=f"learner-{count}@example.com",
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

    def gallery(self, query=""):
        return self.client.get(f"{reverse('all_projects')}{query}")

    def submission_by_repo(self, response, submission):
        for row in response.context["submissions"]:
            if row.id == submission.id:
                return row
        self.fail("submission missing from the gallery page")

    def test_high_confidence_row_renders_summary_topics_and_rename(self):
        response = self.gallery()
        row = self.submission_by_repo(response, self.rich_submission)

        self.assertEqual(row.repo_enrichment, self.rich)
        self.assertContains(response, "Streaming pipeline for city bike trips")
        self.assertContains(response, "dbt")
        # The repository moved after submission; the link follows the rename.
        self.assertContains(response, "github.com/learner/renamed-project")

    def test_low_confidence_row_stays_silent(self):
        response = self.gallery()

        self.assertNotContains(response, "A write-up the analysts could not ground")

    def test_gone_repo_is_unlinked_but_kept_visible(self):
        response = self.gallery()
        row = self.submission_by_repo(response, self.gone_submission)

        self.assertTrue(row.repo_enrichment.is_unavailable)
        self.assertContains(response, "The author deleted this repository or made it private.")
        self.assertNotContains(response, "The entry stays as part of the cohort record.")
        self.assertNotContains(response, "Repository unavailable")
        self.assertNotContains(response, "github.com/learner/gone-project")

    def test_coursework_repo_has_no_pill_and_no_summary(self):
        response = self.gallery()

        # Owner, 2026-12-09: no "coursework" pill. The flag still hides the
        # summary and keeps the repository out of the showcase.
        self.assertNotContains(response, '<span class="chip">coursework</span>')
        self.assertNotContains(response, "Collection of homework notebooks")

    def test_unmatched_repo_renders_plainly(self):
        response = self.gallery()
        row = self.submission_by_repo(response, self.unknown_submission)

        self.assertIsNone(row.repo_enrichment)

    def listed_ids(self, response):
        return [row.id for row in response.context["submissions"]]

    def test_gone_repos_are_listed_last_in_every_sort(self):
        # The gone submission was created third, so only the internal mark
        # can move it to the end of each order.
        for query in ("", "?sort=recent", "?sort=votes"):
            with self.subTest(query=query):
                listed = self.listed_ids(self.gallery(query))
                self.assertEqual(len(listed), 5)
                self.assertEqual(listed[-1], self.gone_submission.id)

    def test_the_available_rows_keep_the_default_order(self):
        listed = self.listed_ids(self.gallery())

        self.assertEqual(
            listed[:-1],
            [
                self.rich_submission.id,
                self.low_submission.id,
                self.coursework_submission.id,
                self.unknown_submission.id,
            ],
        )

    def test_branch_submission_link_is_preserved_not_stripped_to_repo_root(self):
        branch_url = (
            "https://github.com/rafabuc/data-engineer-final-project/tree/001-transaction-pipeline"
        )
        self._enrichment(
            repo="rafabuc/data-engineer-final-project",
            effective_url="https://github.com/rafabuc/data-engineer-final-project",
            confidence="high",
        )
        submission = self._submission(branch_url)

        response = self.gallery()
        row = self.submission_by_repo(response, submission)

        self.assertEqual(row.repository_url, branch_url)
        self.assertContains(response, f'href="{branch_url}"')

    def test_the_retired_hide_gone_parameter_is_ignored(self):
        response = self.gallery("?hide_unavailable=True")

        self.assertEqual(response.status_code, 200)
        self.assertIn(self.gone_submission.id, self.listed_ids(response))
        self.assertNotContains(response, "hide_unavailable")
        self.assertNotContains(response, "Hide gone repositories")

    def test_a_clone_url_joins_the_enrichment_of_its_repository(self):
        clone = self._submission("https://github.com/Learner/Rich-Project.git")
        gone_clone = self._submission("https://github.com/learner/gone-project.git/")

        response = self.gallery("?sort=recent")
        row = self.submission_by_repo(response, clone)

        self.assertEqual(row.repo_enrichment, self.rich)
        listed = self.listed_ids(response)
        self.assertEqual(set(listed[-2:]), {self.gone_submission.id, gone_clone.id})

    def test_a_repository_named_like_a_domain_keeps_its_name(self):
        pages = self._enrichment(
            repo="learner/learner.github.io", card_summary="Personal site.", confidence="high"
        )
        submission = self._submission("https://github.com/learner/learner.github.io")

        row = self.submission_by_repo(self.gallery(), submission)

        self.assertEqual(row.repo_enrichment, pages)

    def test_a_tree_path_url_is_labelled_by_its_owner_name_slug(self):
        submission = self._submission(
            "https://github.com/Learner/deep_project/tree/main/projects/capstone"
        )

        response = self.gallery()
        row = self.submission_by_repo(response, submission)

        self.assertEqual(row.repository_label, "Learner/\u200bdeep_\u200bproject")
        self.assertEqual(row.repository_name, "deep_project")
        self.assertContains(response, "Learner/\u200bdeep_\u200bproject ↗")
        self.assertNotContains(response, "tree/\u200bmain")

    def test_a_titled_row_links_its_title_without_redundant_repo_slug(self):
        self.rich.title, self.rich.title_source = "City Bike Streaming Pipeline", "model"
        self.rich.save()

        response = self.gallery()

        self.assertContains(response, "City Bike Streaming Pipeline ↗")
        self.assertNotContains(response, 'class="repo-slug"')
        self.assertNotContains(response, "LEARNER/\u200bRICH-PROJECT")

    def test_an_untitled_row_falls_back_to_its_humanised_repository_name(self):
        city = self._enrichment(repo="learner/ml-zoomcamp-cityBikeTrips-2025", confidence="high")
        self._submission("https://github.com/learner/ml-zoomcamp-cityBikeTrips-2025")

        response = self.gallery()

        self.assertEqual(city.display_title, "City Bike Trips")
        self.assertContains(response, "City Bike Trips ↗")
        # "low-project" humanises to one word, too thin for a title: the slug stays.
        self.assertContains(response, "learner/\u200blow-project ↗")

    def test_an_unscored_project_shows_in_review_not_not_passed(self):
        ProjectSubmission.objects.filter(pk=self.low_submission.pk).update(passed=False)

        # The cohort gallery lists not-passed rows; wider discovery is passed-only.
        url = reverse("all_projects") + f"?course={self.family.slug}&cohort=2026"

        pending = self.client.get(url)
        self.assertContains(pending, "In review")
        self.assertNotContains(pending, "Not passed")

        Project.objects.filter(pk=self.project.pk).update(state="CO")
        scored = self.client.get(url)
        self.assertContains(scored, "Not passed")
        self.assertNotContains(scored, "In review")

    def test_an_assessment_line_is_never_shown_as_a_summary(self):
        self.rich.card_summary = "Capstone (21, pass) with no README documentation."
        self.rich.save()

        self.assertNotContains(self.gallery(), "(21, pass)")

    def test_the_internal_review_note_is_never_shown(self):
        self.assertNotContains(self.gallery(), "Documents throughput but never states")

        self.client.force_login(
            User.objects.create_user(
                username="reviewer",
                email="reviewer@example.com",
                password="x",
                is_staff=True,
            )
        )
        staff = self.gallery()
        self.assertNotContains(staff, "Documents throughput but never states")
        self.assertNotContains(staff, "Review:")

    # -- ProjectSubmission.repo_status (the availability checker's verdict) --

    def test_a_checked_removed_repo_shows_the_badge_without_a_github_link(self):
        removed = self._submission("https://github.com/IBRHASHEM/IT-Infrastructure--RAG-Assistant")
        ProjectSubmission.objects.filter(pk=removed.pk).update(repo_status="not_found")

        response = self.gallery()
        row = self.submission_by_repo(response, removed)
        html = response.content.decode()

        self.assertTrue(row.repo_unavailable)
        self.assertEqual(row.repository_url, "")
        self.assertNotIn('href="https://github.com/IBRHASHEM', html)
        self.assertIn('data-repo-available="false"', html)
        self.assertNotIn("repo-unavailable-badge", html)
        self.assertIn("The author deleted this repository or made it private.", html)
        self.assertNotIn("The entry stays as part of the cohort record.", html)
        # The record stays: its author and status are still on the page.
        self.assertContains(response, removed.enrollment.display_name)
        # Listed after every available repository.
        self.assertEqual(set(self.listed_ids(response)[-2:]), {removed.id, self.gone_submission.id})

    def test_a_private_repo_is_unavailable_too(self):
        private = self._submission("https://github.com/learner/private-now")
        ProjectSubmission.objects.filter(pk=private.pk).update(repo_status="private")

        row = self.submission_by_repo(self.gallery(), private)

        self.assertTrue(row.repo_unavailable)

    def test_the_checker_verdict_overrides_the_enrichment_flag(self):
        ProjectSubmission.objects.filter(pk=self.gone_submission.pk).update(repo_status="available")

        response = self.gallery()
        row = self.submission_by_repo(response, self.gone_submission)

        self.assertFalse(row.repo_unavailable)
        self.assertContains(response, "github.com/learner/gone-project")

    def test_hide_unavailable_filter_is_off_by_default(self):
        removed = self._submission("https://github.com/learner/removed")
        ProjectSubmission.objects.filter(pk=removed.pk).update(repo_status="not_found")

        shown = self.listed_ids(self.gallery())
        hidden = self.listed_ids(self.gallery("?repos=available"))

        self.assertIn(removed.id, shown)
        self.assertIn(self.gone_submission.id, shown)
        self.assertNotIn(removed.id, hidden)
        self.assertNotIn(self.gone_submission.id, hidden)
        self.assertIn(self.rich_submission.id, hidden)
        unchecked = self.gallery().content.decode()
        self.assertNotIn("Hide unavailable repositories", unchecked)
