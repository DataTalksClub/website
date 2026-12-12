from datetime import datetime, timedelta

from django.contrib.auth.base_user import AbstractBaseUser
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from courses.models import (
    Cohort,
    Course,
    Enrollment,
    Project,
    ProjectSubmission,
    User,
)


class FamilyProjectGalleryTestBase(TestCase):
    due: datetime
    family: Course
    cohort_2022: Cohort
    cohort_2023: Cohort
    cohort_2024: Cohort
    cohort_2025: Cohort
    cohort_hidden: Cohort
    project_2023: Project
    project_2024: Project
    project_2025_a: Project
    project_2025_b: Project
    project_hidden: Project
    user: AbstractBaseUser
    enrollment: Enrollment
    enrollment_2023: Enrollment
    enrollment_hidden: Enrollment
    submission: ProjectSubmission
    submission_2023: ProjectSubmission
    volunteer_only_submission: ProjectSubmission
    hidden_submission: ProjectSubmission

    @classmethod
    def setUpTestData(cls):
        cls.due = timezone.now() + timedelta(days=7)
        cls.family = Course.objects.create(slug="dtc-zoomcamp", title="DTC Zoomcamp")

        cls.cohort_2022 = cls._cohort(2022)
        cls.cohort_2023 = cls._cohort(2023)
        cls.cohort_2024 = cls._cohort(2024)
        cls.cohort_2025 = cls._cohort(2025)
        cls.cohort_hidden = cls._cohort(2026, visible=False)

        cls.project_2023 = cls._project(cls.cohort_2023, "midterm-2023")
        cls.project_2024 = cls._project(cls.cohort_2024, "midterm-2024")
        cls.project_2025_a = cls._project(cls.cohort_2025, "midterm-2025")
        cls.project_2025_b = cls._project(cls.cohort_2025, "capstone-2025")
        cls.project_hidden = cls._project(cls.cohort_hidden, "hidden-project")
        # cohort_2022 stays projectless: it must not add an empty entry.

        cls.user = User.objects.create_user(
            username="learner", email="learner@example.com", password="x"
        )
        cls.enrollment = Enrollment.objects.create(student=cls.user, course=cls.cohort_2025)
        # The site-wide gallery this template also serves only lists
        # submissions that passed (see project_gallery_groups.py); these
        # family-gallery fixtures pass by default so both galleries share
        # working fixtures without every test having to set it.
        cls.submission = ProjectSubmission.objects.create(
            project=cls.project_2025_a,
            student=cls.user,
            enrollment=cls.enrollment,
            github_link="https://github.com/example/repo",
            passed=True,
        )
        cls.volunteer_only_submission = ProjectSubmission.objects.create(
            project=cls.project_2025_b,
            student=cls.user,
            enrollment=cls.enrollment,
            github_link="https://github.com/example/repo2",
            volunteer_review_only=True,
            passed=True,
        )

        cls.enrollment_2023 = Enrollment.objects.create(student=cls.user, course=cls.cohort_2023)
        cls.submission_2023 = ProjectSubmission.objects.create(
            project=cls.project_2023,
            student=cls.user,
            enrollment=cls.enrollment_2023,
            github_link="https://github.com/example/repo-2023",
            passed=True,
        )

        cls.enrollment_hidden = Enrollment.objects.create(
            student=cls.user, course=cls.cohort_hidden
        )
        cls.hidden_submission = ProjectSubmission.objects.create(
            project=cls.project_hidden,
            student=cls.user,
            enrollment=cls.enrollment_hidden,
            github_link="https://github.com/example/hidden-repo",
            passed=True,
        )

    @classmethod
    def _cohort(cls, year, visible=True):
        return Cohort.objects.create(
            course=cls.family,
            slug=f"dtc-zoomcamp-{year}",
            identifier=str(year),
            year=year,
            title=f"DTC Zoomcamp {year}",
            description="",
            visible=visible,
        )

    @classmethod
    def _project(cls, cohort, slug):
        return Project.objects.create(
            course=cohort,
            slug=slug,
            title=slug.replace("-", " ").title(),
            submission_due_date=cls.due,
            peer_review_due_date=cls.due,
        )

    def gallery_url(self):
        """The one gallery, filtered to this course (no per-course page)."""
        return f"{reverse('all_projects')}?course={self.family.slug}"

    def get_gallery(self, **params):
        return self.client.get(reverse("all_projects"), {"course": self.family.slug, **params})


class FamilyProjectGallerySubmissionListTests(FamilyProjectGalleryTestBase):
    def test_the_old_family_path_redirects_to_the_canonical_gallery(self):
        response = self.client.get(
            reverse("family_projects_all", kwargs={"course_slug": self.family.slug})
        )

        self.assertRedirects(
            response, self.gallery_url(), status_code=301, fetch_redirect_response=False
        )

    def test_a_course_query_on_the_site_gallery_filters_in_place(self):
        response = self.client.get(reverse("all_projects"), {"course": self.family.slug})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["PATH_INFO"], reverse("all_projects"))
        self.assertEqual(
            [row.id for row in response.context["submissions"]],
            [self.submission.id, self.submission_2023.id],
        )

    def test_the_course_path_301s_to_the_gallery_filtered_by_course(self):
        response = self.client.get(
            reverse("family_projects", kwargs={"course_slug": self.family.slug})
        )

        self.assertRedirects(
            response, self.gallery_url(), status_code=301, fetch_redirect_response=False
        )

    def test_the_course_path_redirect_keeps_the_query_and_renames_old_keys(self):
        response = self.client.get(
            reverse("family_projects", kwargs={"course_slug": self.family.slug}),
            {"year": "2025", "assignment": "midterm-2025", "sort": "votes", "page": "2", "x": "1"},
        )

        self.assertRedirects(
            response,
            f"{self.gallery_url()}&cohort=2025&project=midterm-2025&page=2",
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_old_filter_keys_on_the_gallery_301_to_the_new_ones(self):
        response = self.client.get(
            reverse("all_projects"), {"course": self.family.slug, "year": "2025"}
        )

        self.assertRedirects(
            response,
            f"{self.gallery_url()}&cohort=2025",
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_a_cohort_slug_path_redirects_to_the_gallery_filtered_by_cohort(self):
        response = self.client.get(
            reverse("family_projects", kwargs={"course_slug": self.cohort_2025.slug})
        )

        self.assertRedirects(
            response,
            f"{self.gallery_url()}&cohort=2025",
            status_code=301,
            fetch_redirect_response=False,
        )

    def test_a_hidden_cohorts_slug_path_404s_and_its_year_is_dropped(self):
        hidden_slug = reverse("family_projects", kwargs={"course_slug": self.cohort_hidden.slug})
        self.assertEqual(self.client.get(hidden_slug).status_code, 404)
        # Owner, 2026-12-11 (spec 02): a hidden cohort's year names nothing on
        # the gallery, so the filter is dropped silently; its projects stay
        # out of the list.
        response = self.get_gallery(cohort="2026")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["gallery_filters"].errors)
        self.assertContains(response, "https://github.com/example/repo")
        self.assertNotContains(response, "hidden-repo")

    def test_the_removed_cohort_gallery_path_404s(self):
        response = self.client.get(f"/courses/{self.family.slug}/2025/projects")

        self.assertEqual(response.status_code, 404)

    def test_a_picked_cohort_narrows_the_list_and_keeps_consistent_columns(self):
        response = self.get_gallery(cohort="2023")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row.id for row in response.context["submissions"]], [self.submission_2023.id]
        )
        # Table columns stay consistent regardless of active filters.
        for header in ("Course", "Cohort", "Project", "Author", "Result"):
            self.assertContains(response, f"{header}</th>")
        self.assertNotContains(response, "Reviews</th>")

    def test_lists_individual_submissions_newest_cohort_first(self):
        response = self.get_gallery()

        submission_ids = [submission.id for submission in response.context["submissions"]]
        # The volunteer-only 2025 submission and the hidden cohort's
        # submission are both excluded; only two real submissions remain.
        self.assertEqual(submission_ids, [self.submission.id, self.submission_2023.id])

    def test_each_submission_is_tagged_with_its_own_cohort(self):
        response = self.get_gallery()

        cohorts_by_id = {
            submission.id: submission.cohort.identifier
            for submission in response.context["submissions"]
        }

        self.assertEqual(cohorts_by_id[self.submission.id], "2025")
        self.assertEqual(cohorts_by_id[self.submission_2023.id], "2023")
        self.assertContains(response, "2025")
        self.assertContains(response, "2023")

    def test_excludes_the_hidden_cohorts_submission(self):
        response = self.get_gallery()

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.hidden_submission.id, submission_ids)
        self.assertNotContains(response, "hidden-repo")

    def test_excludes_volunteer_review_only_submissions(self):
        response = self.get_gallery()

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.volunteer_only_submission.id, submission_ids)
        self.assertNotContains(response, "repo2")

    def test_shows_the_submitters_name_and_repository_link(self):
        response = self.get_gallery()

        self.assertContains(response, self.enrollment.display_name)
        self.assertContains(response, "https://github.com/example/repo")

    def test_the_page_shows_no_per_cohort_fold(self):
        response = self.get_gallery()

        self.assertNotContains(response, "data-gallery-cohort")


class FamilyProjectGalleryLinkTests(FamilyProjectGalleryTestBase):
    def test_links_to_the_submitters_leaderboard_breakdown(self):
        response = self.get_gallery()
        breakdown_url = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": self.family.slug,
                "cohort_identifier": "2025",
                "enrollment_id": self.enrollment.id,
            },
        )

        self.assertContains(response, breakdown_url)

    def test_links_to_the_site_wide_gallery(self):
        response = self.get_gallery()

        self.assertContains(response, reverse("all_projects"))

    def test_family_page_links_to_this_gallery(self):
        response = self.client.get(
            reverse("course_family", kwargs={"course_slug": self.family.slug})
        )

        self.assertContains(response, self.gallery_url())


class FamilyProjectGalleryPaginationTests(FamilyProjectGalleryTestBase):
    def test_paginates_submissions_like_the_per_cohort_catalogue(self):
        cohort = self._cohort(2030)
        project = self._project(cohort, "capstone-2030")
        for index in range(30):
            user = User.objects.create_user(
                username=f"bulk-learner-{index}",
                email=f"bulk-learner-{index}@example.com",
                password="x",
            )
            enrollment = Enrollment.objects.create(student=user, course=cohort)
            ProjectSubmission.objects.create(
                project=project,
                student=user,
                enrollment=enrollment,
                github_link=f"https://github.com/example/bulk-{index}",
                passed=True,
            )

        response = self.get_gallery()

        self.assertEqual(len(response.context["submissions"]), 25)
        self.assertEqual(response.context["submissions_page"].paginator.count, 32)
        self.assertContains(response, "Project submission pages")


class FamilyProjectGalleryEmptyCaseTests(TestCase):
    def test_a_course_with_no_submissions_shows_the_filtered_empty_state(self):
        family = Course.objects.create(slug="empty-zoomcamp", title="Empty Zoomcamp")
        Cohort.objects.create(
            course=family,
            slug="empty-zoomcamp-2025",
            identifier="2025",
            year=2025,
            title="Empty Zoomcamp 2025",
            description="",
        )

        response = self.client.get(reverse("all_projects"), {"course": family.slug})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No submissions match these filters")
        # The picked course stays selected even with nothing listed for it.
        self.assertContains(response, f'<option value="{family.slug}" selected>')
        self.assertFalse(response.context["gallery_filters"].errors)

    def test_an_unknown_family_404s(self):
        response = self.client.get(
            reverse("family_projects", kwargs={"course_slug": "does-not-exist"})
        )

        self.assertEqual(response.status_code, 404)

    def test_a_non_visible_family_404s(self):
        Course.objects.create(slug="secret-zoomcamp", title="Secret Zoomcamp", visible=False)

        response = self.client.get(
            reverse("family_projects", kwargs={"course_slug": "secret-zoomcamp"})
        )

        self.assertEqual(response.status_code, 404)


class ProjectGalleryFilterBarTests(FamilyProjectGalleryTestBase):
    """The filter bar applies on change; there is no per-course page or Apply button."""

    def test_the_filter_bar_shows_the_active_filter_and_clear_link(self):
        response = self.get_gallery(cohort="2025")

        self.assertContains(response, f'<option value="{self.family.slug}" selected>')
        self.assertContains(response, '<option value="2025" selected>')
        self.assertContains(response, "Clear filters")
        self.assertNotContains(response, "Apply filters")
        # Without JavaScript a <noscript> button submits the same form.
        self.assertRegex(response.content.decode(), r"<noscript>\s*<div[^>]*>\s*<button")

    def test_the_project_filter_is_labelled_project_with_short_options(self):
        Project.objects.filter(pk=self.project_2025_a.pk).update(title="Project Attempt 1")

        response = self.get_gallery(cohort="2025")

        self.assertContains(response, '<label class="field-label" for="id_project">Project</label>')
        self.assertContains(response, ">All projects</option>")
        self.assertContains(response, ">Attempt 1</option>")
        self.assertNotContains(response, "Assignment</label>")
        self.assertNotContains(response, "All assignments")

    def test_a_submission_without_a_repository_link_is_left_out_of_rows_and_counts(self):
        user = User.objects.create_user(username="nolink", email="nolink@example.com", password="x")
        enrollment = Enrollment.objects.create(student=user, course=self.cohort_2025)
        no_link = ProjectSubmission.objects.create(
            project=self.project_2025_a,
            student=user,
            enrollment=enrollment,
            github_link="",
            passed=True,
        )

        response = self.get_gallery()

        self.assertNotIn(no_link.id, [row.id for row in response.context["submissions"]])
        self.assertEqual(response.context["gallery_total"], 2)
        self.assertNotContains(response, "Repository link unavailable")

    def test_a_coursework_repository_shows_no_coursework_pill(self):
        from courses.models.project_repo_enrichment import ProjectRepoEnrichment

        ProjectRepoEnrichment.objects.create(
            repo="example/repo", repo_lower="example/repo", is_coursework=True
        )

        response = self.get_gallery()

        self.assertNotContains(response, '<span class="chip">coursework</span>')


class ProjectGalleryScoreTests(FamilyProjectGalleryTestBase):
    """Each row shows its final project score; "Highest score" sorts by it."""

    def _score(self):
        from courses.models import ReviewCriteria
        from courses.models.project import ReviewCriteriaTypes

        for cohort in (self.cohort_2023, self.cohort_2025):
            for description in ("Code quality", "Reproducibility"):
                ReviewCriteria.objects.create(
                    course=cohort,
                    description=description,
                    options=[
                        {"criteria": "Poor", "score": 0},
                        {"criteria": "Excellent", "score": 3},
                    ],
                    review_criteria_type=ReviewCriteriaTypes.RADIO_BUTTONS.value,
                )
        Project.objects.filter(pk__in=[self.project_2023.pk, self.project_2025_a.pk]).update(
            state="CO"
        )
        ProjectSubmission.objects.filter(pk=self.submission.pk).update(project_score=4)
        ProjectSubmission.objects.filter(pk=self.submission_2023.pk).update(project_score=5)

    def test_a_scored_row_shows_score_over_rubric_max(self):
        self._score()

        response = self.get_gallery()

        self.assertContains(response, '<span class="gallery-score">4 / 6</span>', html=False)
        self.assertContains(response, '<span class="gallery-score">5 / 6</span>', html=False)

    def test_an_unscored_row_shows_no_score(self):
        response = self.get_gallery()

        self.assertNotContains(response, 'class="gallery-score"')

    def test_score_without_rubric_max_shows_pts_label(self):
        Project.objects.filter(pk=self.project_2025_a.pk).update(state="CO")
        ProjectSubmission.objects.filter(pk=self.submission.pk).update(project_score=27)

        response = self.get_gallery()

        self.assertContains(response, '<span class="gallery-score">27 pts</span>', html=False)


class ProjectGalleryTotalsTests(FamilyProjectGalleryTestBase):
    def test_a_course_filter_drops_the_course_count_from_the_totals(self):
        filtered = self.get_gallery()
        unfiltered = self.client.get(reverse("all_projects"))

        self.assertNotContains(filtered, "across <strong>")
        self.assertContains(unfiltered, "across <strong>")
