import json
from datetime import datetime, timedelta
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from django.core.paginator import Paginator
from django.db import connection
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from core.accessibility_registry import template_readability_issues
from courses.models import (
    Cohort,
    Course,
    Enrollment,
    PeerReview,
    PeerReviewState,
    Project,
    ProjectState,
    ProjectSubmission,
    ProjectVote,
    User,
)


class SiteProjectGalleryTestBase(TestCase):
    due: datetime
    de_family: Course
    de_2023: Cohort
    de_2024: Cohort
    de_project_2023: Project
    de_project_2024: Project
    ml_family: Course
    ml_2025: Cohort
    ml_project_2025: Project
    empty_family: Course
    hidden_family: Course
    hidden_family_cohort: Cohort
    hidden_family_project: Project
    hidden_cohort: Cohort
    hidden_cohort_project: Project
    submission_de_2023: ProjectSubmission
    submission_de_2024: ProjectSubmission
    submission_ml_2025: ProjectSubmission
    volunteer_only_submission: ProjectSubmission
    hidden_family_submission: ProjectSubmission
    hidden_cohort_submission: ProjectSubmission

    @classmethod
    def setUpTestData(cls):
        cls.due = timezone.now() + timedelta(days=7)

        cls.de_family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        cls.de_2023 = cls._cohort(cls.de_family, 2023)
        cls.de_2024 = cls._cohort(cls.de_family, 2024)
        cls.de_project_2023 = cls._project(cls.de_2023, "pipeline-2023")
        cls.de_project_2024 = cls._project(cls.de_2024, "pipeline-2024")

        cls.ml_family = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp")
        cls.ml_2025 = cls._cohort(cls.ml_family, 2025)
        cls.ml_project_2025 = cls._project(cls.ml_2025, "capstone-2025")

        cls.empty_family = Course.objects.create(slug="empty-zoomcamp", title="Empty Zoomcamp")
        cls._cohort(cls.empty_family, 2025)

        cls.hidden_family = Course.objects.create(
            slug="secret-zoomcamp", title="Secret Zoomcamp", visible=False
        )
        cls.hidden_family_cohort = cls._cohort(cls.hidden_family, 2025)
        cls.hidden_family_project = cls._project(cls.hidden_family_cohort, "hidden-family-capstone")

        cls.hidden_cohort = cls._cohort(cls.ml_family, 2026, visible=False)
        cls.hidden_cohort_project = cls._project(cls.hidden_cohort, "hidden-capstone")

        cls.submission_de_2024 = cls._submission(
            cls.de_project_2024, cls.de_2024, "https://github.com/example/pipeline-2024"
        )
        cls.submission_de_2023 = cls._submission(
            cls.de_project_2023, cls.de_2023, "https://github.com/example/pipeline-2023"
        )
        cls.submission_ml_2025 = cls._submission(
            cls.ml_project_2025, cls.ml_2025, "https://github.com/example/capstone-2025"
        )
        cls.volunteer_only_submission = cls._submission(
            cls.ml_project_2025,
            cls.ml_2025,
            "https://github.com/example/volunteer",
            volunteer_review_only=True,
        )
        cls.hidden_family_submission = cls._submission(
            cls.hidden_family_project,
            cls.hidden_family_cohort,
            "https://github.com/example/hidden-family",
        )
        cls.hidden_cohort_submission = cls._submission(
            cls.hidden_cohort_project,
            cls.hidden_cohort,
            "https://github.com/example/hidden-cohort",
        )

    @classmethod
    def _cohort(cls, family, year, visible=True):
        return Cohort.objects.create(
            course=family,
            slug=f"{family.slug}-{year}",
            identifier=str(year),
            year=year,
            title=f"{family.title} {year}",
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

    @classmethod
    def _submission(cls, project, cohort, github_link, **kwargs):
        # The gallery now only lists submissions that passed (issue: remove
        # the "Passed"/"Not passed" badge by filtering to passed submissions
        # instead), so every fixture submission passes by default; a test
        # exercising the ungraded/not-passed case overrides it explicitly.
        kwargs.setdefault("passed", True)
        user = User.objects.create_user(
            username=f"learner-{ProjectSubmission.objects.count()}-{project.slug}",
            email=f"learner-{ProjectSubmission.objects.count()}-{project.slug}@example.com",
            password="x",
        )
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        return ProjectSubmission.objects.create(
            project=project,
            student=user,
            enrollment=enrollment,
            github_link=github_link,
            **kwargs,
        )

    def gallery_url(self):
        return reverse("all_projects")


class SiteProjectGallerySubmissionListTests(SiteProjectGalleryTestBase):
    def test_route_renders_the_gallery_template(self):
        response = self.client.get(self.gallery_url())

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "projects/site_gallery.html")
        self.assertContains(
            response,
            '<link rel="canonical" href="https://datatalks.club/courses/projects">',
        )

    def test_retired_legacy_listing_routes_have_no_compatibility_names(self):
        for route_name in ("list_all_project_submissions", "project_list"):
            with self.subTest(route_name=route_name), self.assertRaises(NoReverseMatch):
                reverse(route_name, args=["legacy"])

    def test_lists_individual_submissions_newest_cohort_first(self):
        response = self.client.get(self.gallery_url())

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertEqual(
            submission_ids,
            [
                self.submission_ml_2025.id,
                self.submission_de_2024.id,
                self.submission_de_2023.id,
            ],
        )

    def test_each_submission_is_tagged_with_its_own_family_and_cohort(self):
        response = self.client.get(self.gallery_url())

        tags_by_id = {
            submission.id: (submission.family.slug, submission.cohort.identifier)
            for submission in response.context["submissions"]
        }

        self.assertEqual(tags_by_id[self.submission_ml_2025.id], ("ml-zoomcamp", "2025"))
        self.assertEqual(tags_by_id[self.submission_de_2024.id], ("de-zoomcamp", "2024"))
        self.assertContains(response, "ML Zoomcamp")
        self.assertContains(response, "Data Engineering Zoomcamp")

    def test_excludes_a_family_with_no_submissions_anywhere(self):
        response = self.client.get(self.gallery_url())
        families = {submission.family.slug for submission in response.context["submissions"]}

        self.assertNotIn("empty-zoomcamp", families)

    def test_excludes_submissions_from_a_hidden_family(self):
        response = self.client.get(self.gallery_url())

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.hidden_family_submission.id, submission_ids)
        self.assertNotContains(response, "hidden-family")

    def test_excludes_submissions_from_a_hidden_cohort(self):
        response = self.client.get(self.gallery_url())

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.hidden_cohort_submission.id, submission_ids)
        self.assertNotContains(response, "hidden-cohort")

    def test_excludes_volunteer_review_only_submissions(self):
        response = self.client.get(self.gallery_url())

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.volunteer_only_submission.id, submission_ids)
        self.assertNotContains(response, "volunteer")


class SiteProjectGalleryLinkTests(SiteProjectGalleryTestBase):
    def test_links_to_the_submitters_leaderboard_breakdown(self):
        response = self.client.get(self.gallery_url())
        breakdown_url = reverse(
            "cohort_leaderboard_score_breakdown",
            kwargs={
                "course_slug": "ml-zoomcamp",
                "cohort_identifier": "2025",
                "enrollment_id": self.submission_ml_2025.enrollment_id,
            },
        )

        self.assertContains(response, breakdown_url)

    def test_courses_list_page_links_here(self):
        response = self.client.get(reverse("course_list"))

        self.assertContains(response, self.gallery_url())


class ProjectGalleryCanonicalRouteTests(SiteProjectGalleryTestBase):
    """One gallery per course; filters are GET params on the same path, never a redirect."""

    def family_url(self, family=None):
        return reverse("family_projects", args=[(family or self.de_family).slug])

    def test_the_gallery_paths(self):
        self.assertEqual(self.gallery_url(), "/courses/projects")
        self.assertEqual(self.family_url(), "/courses/de-zoomcamp/projects")
        with self.assertRaises(NoReverseMatch):
            reverse("cohort_projects", args=["de-zoomcamp", "2024"])

    def test_the_removed_cohort_path_is_a_404(self):
        response = self.client.get("/courses/de-zoomcamp/2024/projects")

        self.assertEqual(response.status_code, 404)

    def test_each_scope_renders_at_its_own_path(self):
        for url, query, total in (
            (self.gallery_url(), {}, 3),
            (self.family_url(), {}, 2),
            (self.family_url(), {"year": self.de_2024.identifier}, 1),
        ):
            with self.subTest(url=url, query=query):
                response = self.client.get(url, query)
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "projects/site_gallery.html")
                self.assertEqual(response.context["gallery_total"], total)

    def test_filters_render_in_place_and_ignore_unknown_params(self):
        response = self.client.get(
            self.gallery_url(),
            {
                "course": self.de_family.slug,
                "year": self.de_2024.identifier,
                "assignment": self.de_project_2024.slug,
                "sort": "votes",
                "page": "02",
                "hide_unavailable": "True",
                "unknown": "discarded",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row.id for row in response.context["submissions"]], [self.submission_de_2024.id]
        )
        self.assertEqual(
            parse_qs(response.context["pagination_querystring"].lstrip("&")),
            {
                "course": ["de-zoomcamp"],
                "year": ["2024"],
                "assignment": ["pipeline-2024"],
                "sort": ["votes"],
            },
        )

    def test_the_old_cohort_and_project_params_are_unknown_and_ignored(self):
        response = self.client.get(
            self.family_url(), {"cohort": "2024", "project": "pipeline-2024"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["gallery_total"], 2)
        self.assertFalse(response.context["gallery_filters"].errors)

    def test_a_course_query_filters_the_site_gallery_in_place(self):
        response = self.client.get(self.gallery_url(), {"course": "de-zoomcamp", "sort": "recent"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {row.id for row in response.context["submissions"]},
            {self.submission_de_2023.id, self.submission_de_2024.id},
        )
        self.assertContains(response, '<option value="de-zoomcamp" selected>')

    def test_the_old_family_path_and_cohort_slug_path_redirect(self):
        for old, target in (
            (reverse("family_projects_all", args=["de-zoomcamp"]), self.family_url()),
            ("/courses/de-zoomcamp-2024/projects", f"{self.family_url()}?year=2024"),
            (
                reverse("family_projects_all", args=["de-zoomcamp"])
                + "?year=2024&assignment=pipeline-2024&sort=votes",
                f"{self.family_url()}?year=2024&assignment=pipeline-2024&sort=votes",
            ),
        ):
            with self.subTest(old=old):
                response = self.client.get(old)
                self.assertRedirects(
                    response, target, status_code=301, fetch_redirect_response=False
                )

    def test_redirect_head_has_same_location_and_no_body(self):
        old_url = "/courses/de-zoomcamp-2024/projects"
        get_response = self.client.get(old_url)
        head_response = self.client.head(old_url)

        self.assertEqual(head_response.status_code, 301)
        self.assertEqual(head_response.headers["Location"], get_response.headers["Location"])
        self.assertEqual(head_response.content, b"")

    def test_a_course_param_contradicting_the_course_page_is_a_404(self):
        response = self.client.get(
            self.family_url(),
            {"course": "ml-zoomcamp", "year": "2024", "assignment": "pipeline-2024"},
        )

        self.assertEqual(response.status_code, 404)

    def test_the_page_own_course_param_is_accepted(self):
        response = self.client.get(self.family_url(), {"course": "de-zoomcamp", "year": "2024"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["gallery_total"], 1)

    def test_unknown_or_duplicated_scope_is_rejected(self):
        for query in (
            {"year": self.de_2023.identifier + "-missing"},
            {"year": self.ml_2025.identifier},
            [("year", "2024"), ("year", "2023")],
        ):
            with self.subTest(query=query):
                response = self.client.get(self.family_url(), query)
                self.assertEqual(response.status_code, 404)

    def test_invalid_or_duplicated_sort_shows_an_error_and_no_rows(self):
        for query in (
            [("year", "2024"), ("sort", "votes"), ("sort", "recent")],
            {"sort": "score", "year": self.de_2024.identifier},
        ):
            with self.subTest(query=query):
                response = self.client.get(self.family_url(), query)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["gallery_filters"].errors)
                self.assertEqual(list(response.context["submissions"]), [])

    def test_canonical_link_is_the_unfiltered_path_and_filters_are_noindex(self):
        canonical = (
            '<link rel="canonical" href="https://datatalks.club/courses/de-zoomcamp/projects">'
        )
        family = self.client.get(self.family_url())
        self.assertContains(family, canonical)
        self.assertNotContains(family, 'name="robots" content="noindex"')

        for query in ({"sort": "recent"}, {"year": "2024"}):
            with self.subTest(query=query):
                filtered = self.client.get(self.family_url(), query)
                self.assertContains(filtered, canonical)
                self.assertContains(filtered, '<meta name="robots" content="noindex">')

        site = self.client.get(self.gallery_url(), {"course": "de-zoomcamp"})
        self.assertContains(
            site, '<link rel="canonical" href="https://datatalks.club/courses/projects">'
        )
        self.assertContains(site, '<meta name="robots" content="noindex">')

    def test_breadcrumbs_end_with_the_page_and_match_the_json_ld(self):
        response = self.client.get(self.family_url(), {"year": "2024"})
        body = response.content.decode()
        start = body.index('breadcrumbs" aria-label="Breadcrumb">')
        trail = body[start : body.index("</nav>", start)]

        self.assertIn('href="/courses/de-zoomcamp"', trail)
        self.assertNotIn('href="/courses/de-zoomcamp/2024"', trail)
        self.assertIn('aria-current="page"', trail)
        self.assertIn(">Projects<", trail)
        self.assertContains(response, "<h1>Data Engineering Zoomcamp projects</h1>")
        names = [
            item["name"]
            for item in json.loads(response.context["breadcrumb_json_ld"])["itemListElement"]
        ]
        self.assertEqual(names, ["Home", "Courses", "Data Engineering Zoomcamp", "Projects"])

    def test_generated_links_use_the_course_gallery_path(self):
        cohort_page = self.client.get(reverse("cohort", args=["de-zoomcamp", "2024"]))
        self.assertContains(cohort_page, f'href="{self.family_url()}?year=2024"')
        self.assertNotContains(cohort_page, "/courses/de-zoomcamp/2024/projects")
        self.assertNotContains(cohort_page, "/courses/projects?course=")

        family_page = self.client.get(reverse("course_family", args=["de-zoomcamp"]))
        self.assertContains(family_page, f'href="{self.family_url()}"')

    def test_the_filter_form_submits_to_the_current_gallery_path(self):
        family = self.client.get(self.family_url())
        self.assertContains(family, 'action="/courses/de-zoomcamp/projects"')
        self.assertNotContains(family, 'name="course"')
        self.assertNotContains(family, "data-course-url")
        self.assertNotContains(family, "data-cohort-url")

        site = self.client.get(self.gallery_url())
        self.assertContains(site, 'action="/courses/projects"')
        self.assertContains(site, 'name="course"')


class SiteProjectGalleryPaginationTests(SiteProjectGalleryTestBase):
    def test_paginates_submissions_like_the_family_gallery(self):
        bulk_family = Course.objects.create(slug="bulk-zoomcamp", title="Bulk Zoomcamp")
        bulk_cohort = self._cohort(bulk_family, 2030)
        bulk_project = self._project(bulk_cohort, "capstone-2030")
        for index in range(30):
            self._submission(
                bulk_project,
                bulk_cohort,
                f"https://github.com/example/bulk-{index}",
            )

        response = self.client.get(self.gallery_url())

        self.assertEqual(len(response.context["submissions"]), 25)
        self.assertGreaterEqual(response.context["submissions_page"].paginator.count, 33)
        self.assertContains(response, "Project submission pages")


class SiteProjectGalleryEmptyCaseTests(TestCase):
    def test_no_submissions_anywhere_shows_the_empty_state(self):
        Course.objects.create(slug="quiet-zoomcamp", title="Quiet Zoomcamp")

        response = self.client.get(reverse("all_projects"))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["submissions"]), [])
        self.assertContains(response, "No project submissions yet")


class SiteProjectGalleryDiscoveryTests(SiteProjectGalleryTestBase):
    def test_facets_and_totals_use_only_public_submissions_without_vote_join_duplicates(self):
        for index in range(2):
            voter = User.objects.create_user(username=f"voter-{index}")
            ProjectVote.objects.create(submission=self.submission_ml_2025, voter=voter)

        response = self.client.get(self.gallery_url())
        filters = response.context["gallery_filters"]

        self.assertEqual(response.context["gallery_total"], 3)
        self.assertEqual(response.context["gallery_course_count"], 2)
        self.assertEqual(
            list(filters.fields["course"].choices),
            [
                ("", "All courses"),
                ("de-zoomcamp", "Data Engineering Zoomcamp"),
                ("ml-zoomcamp", "ML Zoomcamp"),
            ],
        )
        self.assertEqual(list(filters.fields["year"].choices), [("", "All cohorts")])
        self.assertEqual(list(filters.fields["assignment"].choices), [("", "All assignments")])

    def test_course_year_and_assignment_filters_combine(self):
        response = self.client.get(
            self.gallery_url(),
            {
                "course": "de-zoomcamp",
                "year": self.de_2024.identifier,
                "assignment": self.de_project_2024.slug,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.request["PATH_INFO"], self.gallery_url())
        self.assertEqual(
            [row.id for row in response.context["submissions"]], [self.submission_de_2024.id]
        )
        self.assertContains(response, '<option value="de-zoomcamp" selected>')
        self.assertContains(response, f'<option value="{self.de_2024.identifier}" selected>')
        self.assertContains(response, f'<option value="{self.de_project_2024.slug}" selected>')
        self.assertContains(response, "Clear filters")

    def test_cohort_choices_narrow_to_the_selected_course(self):
        # Owner feedback: "if I select a course I want to see only cohorts
        # of this course" -- picking a course must not still offer every
        # other course's cohorts.
        response = self.client.get(self.gallery_url(), {"course": "de-zoomcamp"})
        filters = response.context["gallery_filters"]

        self.assertEqual(
            list(filters.fields["year"].choices),
            [
                ("", "All cohorts"),
                (self.de_2024.identifier, self.de_2024.identifier),
                (self.de_2023.identifier, self.de_2023.identifier),
            ],
        )

    def test_assignment_choices_narrow_to_the_selected_course_and_cohort(self):
        # Owner follow-up: "same here" -- Assignment must narrow the same way.
        by_course = self.client.get(self.gallery_url(), {"course": "de-zoomcamp"})
        self.assertEqual(
            list(by_course.context["gallery_filters"].fields["assignment"].choices),
            [("", "All assignments")],
        )

        by_cohort = self.client.get(
            self.gallery_url(),
            {"course": "de-zoomcamp", "year": self.de_2024.identifier},
        )
        self.assertEqual(
            list(by_cohort.context["gallery_filters"].fields["assignment"].choices),
            [
                ("", "All assignments"),
                (
                    self.de_project_2024.slug,
                    self.de_project_2024.title,
                ),
            ],
        )

    def test_cohort_and_assignment_are_disabled_until_their_prerequisite_is_chosen(self):
        # Progressive disclosure: Cohort/Assignment are noise until a course
        # (and, for Assignment, a cohort) narrows them, so each stays
        # disabled -- with a hint explaining why -- until then.
        none_selected = self.client.get(self.gallery_url())
        none_filters = none_selected.context["gallery_filters"]
        self.assertTrue(none_filters.fields["year"].widget.attrs.get("disabled"))
        self.assertTrue(none_filters.fields["assignment"].widget.attrs.get("disabled"))
        self.assertContains(none_selected, '<span id="id_year-help">')
        self.assertContains(none_selected, '<span id="id_assignment-help">')
        self.assertContains(none_selected, "Pick a course to see its cohorts.")
        self.assertContains(none_selected, "Pick a cohort to see its assignments.")

        course_selected = self.client.get(self.gallery_url(), {"course": "de-zoomcamp"})
        course_filters = course_selected.context["gallery_filters"]
        self.assertNotIn("disabled", course_filters.fields["year"].widget.attrs)
        self.assertTrue(course_filters.fields["assignment"].widget.attrs.get("disabled"))

        cohort_selected = self.client.get(
            self.gallery_url(),
            {"course": "de-zoomcamp", "year": self.de_2024.identifier},
        )
        self.assertNotIn(
            "disabled",
            cohort_selected.context["gallery_filters"].fields["assignment"].widget.attrs,
        )

    def test_the_course_query_filters_in_place_without_a_redirect(self):
        response = self.client.get(self.gallery_url(), {"course": "de-zoomcamp"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["gallery_total"], 2)
        self.assertEqual(
            {row.family.slug for row in response.context["submissions"]}, {"de-zoomcamp"}
        )

    def test_no_course_selected_does_not_disclose_downstream_facets(self):
        response = self.client.get(self.gallery_url())
        filters = response.context["gallery_filters"]

        self.assertEqual(list(filters.fields["year"].choices), [("", "All cohorts")])
        self.assertEqual(list(filters.fields["assignment"].choices), [("", "All assignments")])

    def test_applying_a_narrowed_cohort_choice_still_filters_correctly(self):
        response = self.client.get(
            self.gallery_url(),
            {"course": "de-zoomcamp", "year": self.de_2024.identifier},
        )

        self.assertEqual(
            [row.id for row in response.context["submissions"]], [self.submission_de_2024.id]
        )
        self.assertFalse(response.context["gallery_filters"].errors)

    def test_free_text_repository_search_is_removed(self):
        response = self.client.get(self.gallery_url())

        self.assertNotIn("q", response.context["gallery_filters"].fields)
        self.assertNotContains(response, "Repository or assignment")

    def test_an_unknown_or_hidden_course_is_a_404_not_a_wider_gallery(self):
        for query in ({"course": "secret-zoomcamp"}, {"course": "unknown"}):
            with self.subTest(query=query):
                response = self.client.get(self.gallery_url(), query)
                self.assertEqual(response.status_code, 404)
                self.assertNotContains(response, "Secret Zoomcamp", status_code=404)

    def test_a_year_without_a_course_names_no_scope_and_is_ignored(self):
        for query in (
            {"year": "999999"},
            {"year": "not-a-cohort"},
            {"year": "2024", "assignment": "pipeline-2024"},
        ):
            with self.subTest(query=query):
                response = self.client.get(self.gallery_url(), query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.context["gallery_total"], 3)
                self.assertFalse(response.context["gallery_filters"].errors)
                self.assertEqual(response.context["pagination_querystring"], "")

    def test_an_assignment_without_a_year_is_dropped(self):
        response = self.client.get(
            self.gallery_url(), {"course": "de-zoomcamp", "assignment": "pipeline-2024"}
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["gallery_total"], 2)
        self.assertEqual(response.context["pagination_querystring"], "&course=de-zoomcamp")

    def test_a_hidden_or_foreign_year_on_the_site_page_is_a_404(self):
        for query in (
            {"course": "ml-zoomcamp", "year": self.hidden_cohort.identifier},
            {"course": "ml-zoomcamp", "year": self.de_2024.identifier},
        ):
            with self.subTest(query=query):
                response = self.client.get(self.gallery_url(), query)
                self.assertEqual(response.status_code, 404)

    def test_invalid_filters_do_not_widen_results_or_reveal_hidden_facet_names(self):
        for query in (
            {"course": "de-zoomcamp", "year": "2024", "assignment": "999999"},
            {"sort": "score"},
        ):
            with self.subTest(query=query):
                response = self.client.get(self.gallery_url(), query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(list(response.context["submissions"]), [])
                self.assertTrue(response.context["gallery_filters"].errors)
                self.assertContains(response, 'role="alert"')
                self.assertNotContains(response, "Secret Zoomcamp")

    def test_recent_and_most_voted_orders_are_explicit_and_stable(self):
        ProjectSubmission.objects.filter(pk=self.submission_de_2023.pk).update(
            submitted_at=timezone.now() + timedelta(days=1)
        )
        voter = User.objects.create_user(username="discovery-voter")
        ProjectVote.objects.create(submission=self.submission_de_2024, voter=voter)

        recent = self.client.get(self.gallery_url(), {"sort": "recent"})
        votes = self.client.get(self.gallery_url(), {"sort": "votes"})

        self.assertEqual(recent.context["submissions"][0].pk, self.submission_de_2023.pk)
        self.assertEqual(votes.context["submissions"][0].pk, self.submission_de_2024.pk)
        self.assertEqual(votes.context["submissions"][1].pk, self.submission_de_2023.pk)

    def test_default_order_has_a_submission_identity_tiebreaker(self):
        other = self._submission(
            self.ml_project_2025, self.ml_2025, "https://github.com/example/another-capstone"
        )
        ProjectSubmission.objects.filter(pk=other.pk).update(
            submitted_at=self.submission_ml_2025.submitted_at
        )

        response = self.client.get(self.gallery_url(), {"course": "ml-zoomcamp"})

        self.assertEqual(
            [row.pk for row in response.context["submissions"]],
            [self.submission_ml_2025.pk, other.pk],
        )

    def test_repository_address_is_not_an_invented_title_and_original_destination_survives(self):
        destination = "https://github.com/example/repository/tree/main/capstone#readme"
        self.submission_ml_2025.github_link = destination
        self.submission_ml_2025.save(update_fields=["github_link"])

        response = self.client.get(self.gallery_url())

        self.assertContains(response, "github.com/example/repository/tree/main/capstone")
        self.assertContains(
            response, f'href="{destination}" target="_blank" rel="noopener noreferrer"'
        )
        self.assertContains(response, reverse("cohort", args=["ml-zoomcamp", "2025"]))

    def test_missing_or_unsafe_repository_link_is_not_clickable(self):
        for destination in (
            "",
            "javascript:alert(1)",
            "https://secret:password@example.com/repo",
            "http://[invalid",
        ):
            with self.subTest(destination=destination):
                self.submission_ml_2025.github_link = destination
                self.submission_ml_2025.save(update_fields=["github_link"])

                response = self.client.get(self.gallery_url())

                self.assertContains(response, "Repository link unavailable")
                self.assertNotContains(response, 'href="javascript:')
                self.assertNotContains(response, "secret:password")

    def test_only_passed_submissions_appear(self):
        # Owner feedback: don't show a "Passed"/"Not passed" badge -- only
        # show submissions that passed at all. A not-yet-graded or failed
        # submission is excluded from the gallery entirely rather than
        # shown with a badge saying so.
        self.submission_ml_2025.passed = False
        self.submission_ml_2025.save(update_fields=["passed"])

        response = self.client.get(self.gallery_url(), {"course": "ml-zoomcamp"})

        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertNotIn(self.submission_ml_2025.id, submission_ids)

        self.submission_ml_2025.passed = True
        self.submission_ml_2025.save(update_fields=["passed"])

        response = self.client.get(self.gallery_url(), {"course": "ml-zoomcamp"})
        submission_ids = [submission.id for submission in response.context["submissions"]]
        self.assertIn(self.submission_ml_2025.id, submission_ids)

    def test_a_picked_year_also_shows_submissions_that_have_not_passed(self):
        # Without a year the galleries list passed work only. A picked year
        # (one cohort) lists its passed and not-passed rows, with a status.
        self.submission_ml_2025.passed = False
        self.submission_ml_2025.save(update_fields=["passed"])
        # The site page offers only cohorts with passed work, so the cohort
        # keeps one passed row to stay pickable there.
        passed = self._submission(
            self.ml_project_2025, self.ml_2025, "https://github.com/example/passed-capstone"
        )
        family_url = reverse("family_projects", kwargs={"course_slug": "ml-zoomcamp"})

        unfiltered = self.client.get(family_url)
        self.assertNotIn(
            self.submission_ml_2025.id, [row.id for row in unfiltered.context["submissions"]]
        )

        for url, query in (
            (family_url, {"year": "2025"}),
            (self.gallery_url(), {"course": "ml-zoomcamp", "year": "2025"}),
        ):
            with self.subTest(url=url):
                response = self.client.get(url, query)
                self.assertEqual(response.status_code, 200)
                submission_ids = [row.id for row in response.context["submissions"]]
                self.assertCountEqual(submission_ids, [self.submission_ml_2025.id, passed.id])
                self.assertContains(response, ">In review<")
                self.assertContains(response, ">Passed<")

        # Once scoring has run, the same row reads "Not passed". (A new sort
        # keeps this request off the shared one-minute page cache.)
        Project.objects.filter(pk=self.ml_project_2025.pk).update(
            state=ProjectState.COMPLETED.value
        )
        scored = self.client.get(family_url, {"year": "2025", "sort": "recent"})
        self.assertContains(scored, ">Not passed<")

    def test_gallery_shows_an_explicit_pass_state_and_no_reviews_column(self):
        self.submission_ml_2025.project_score = 99
        self.submission_ml_2025.passed = True
        self.submission_ml_2025.save(update_fields=["project_score", "passed"])
        self.ml_project_2025.state = ProjectState.COMPLETED.value
        self.ml_project_2025.save(update_fields=["state"])
        reviewer = self._submission(
            self.ml_project_2025,
            self.ml_2025,
            "https://github.com/example/reviewer",
        )
        PeerReview.objects.create(
            submission_under_evaluation=self.submission_ml_2025,
            reviewer=reviewer,
            note_to_peer="",
            state=PeerReviewState.SUBMITTED.value,
        )

        response = self.client.get(self.gallery_url(), {"course": "ml-zoomcamp"})

        # Owner feedback: the Reviews column is gone; the status stays.
        self.assertNotContains(response, '<th scope="col">Reviews</th>')
        self.assertContains(response, '<th scope="col">Status</th>')
        submission = next(
            row for row in response.context["submissions"] if row.pk == self.submission_ml_2025.pk
        )
        self.assertEqual(submission.review_count, 1)
        self.assertContains(response, ">Passed<")

    def test_gallery_shows_no_vote_count(self):
        voter = User.objects.create_user(username="gallery-vote-count-voter")
        ProjectVote.objects.create(submission=self.submission_ml_2025, voter=voter)

        response = self.client.get(self.gallery_url(), {"course": "ml-zoomcamp"})

        self.assertNotContains(response, "vote</span>")
        self.assertNotContains(response, "votes</span>")
        self.assertNotContains(response, "project-vote-count")

    def test_gallery_does_not_link_to_the_cohort(self):
        # Owner feedback: "view cohort - remove." -- the cohort is already
        # named as plain text elsewhere in the row (the course/cohort line).
        response = self.client.get(self.gallery_url())

        self.assertNotContains(response, "View cohort")

    def test_page_links_preserve_only_valid_gallery_filters(self):
        for index in range(27):
            self._submission(
                self.ml_project_2025, self.ml_2025, f"https://github.com/example/capstone-{index}"
            )
        family_url = reverse("family_projects", args=["ml-zoomcamp"])
        response = self.client.get(
            family_url,
            {
                "year": self.ml_2025.identifier,
                "assignment": self.ml_project_2025.slug,
                "sort": "votes",
                "unrelated": "discard-me",
            },
        )
        querystring = response.context["pagination_querystring"]
        # The path carries the course; a page link carries the year, the
        # assignment and the sort, in that order.
        self.assertEqual(
            querystring,
            f"&year={self.ml_2025.identifier}&assignment={self.ml_project_2025.slug}&sort=votes",
        )
        self.assertEqual(
            parse_qs(urlsplit("?page=2" + unescape(querystring)).query),
            {
                "page": ["2"],
                "year": [self.ml_2025.identifier],
                "assignment": [self.ml_project_2025.slug],
                "sort": ["votes"],
            },
        )
        self.assertNotContains(response, "discard-me")
        page_two = self.client.get(family_url + "?page=2" + unescape(querystring))
        self.assertEqual(len(page_two.context["submissions"]), 3)

    def test_site_page_links_carry_the_course_first(self):
        for index in range(27):
            self._submission(
                self.ml_project_2025, self.ml_2025, f"https://github.com/example/capstone-{index}"
            )

        response = self.client.get(
            self.gallery_url(), {"sort": "recent", "year": "2025", "course": "ml-zoomcamp"}
        )

        self.assertEqual(
            response.context["pagination_querystring"],
            "&course=ml-zoomcamp&year=2025&sort=recent",
        )

    def test_card_count_does_not_add_per_submission_database_queries(self):
        self.client.get(self.gallery_url())
        with CaptureQueriesContext(connection) as small:
            self.client.get(self.gallery_url())
        for index in range(24):
            self._submission(
                self.ml_project_2025, self.ml_2025, f"https://github.com/example/project-{index}"
            )
        with CaptureQueriesContext(connection) as full:
            self.client.get(self.gallery_url())
        self.assertLessEqual(len(full), len(small))

    def test_gallery_uses_a_real_table_not_cards_or_rows(self):
        # Owner feedback: "let's not use cards - use rows", later refined to
        # a real <table> with real columns (repository, author, cohort,
        # assignment) instead of the row-list/list-row primitive.
        response = self.client.get(self.gallery_url())

        self.assertContains(response, 'class="gallery-table"')
        self.assertContains(response, 'class="gallery-submission-row"')
        for header in ("Course", "Cohort", "Project", "Author", "Status"):
            self.assertContains(response, f'<th scope="col">{header}</th>')
        self.assertNotContains(response, '<th scope="col">Repository</th>')
        self.assertNotContains(response, '<th scope="col">Reviews</th>')
        self.assertNotContains(response, '<th scope="col">Actions</th>')
        self.assertNotContains(response, "Review:")
        # ".card-grid"/".card"/".row-list"/".list-row" are legitimately
        # defined once in every page's shared inline stylesheet, so this
        # checks the class attribute the gallery grid/rows carry, not the
        # CSS definitions.
        self.assertNotContains(response, 'class="card-grid card-grid-2 gallery-grid"')
        self.assertNotContains(response, 'class="card gallery-card"')
        self.assertNotContains(response, 'class="row-list gallery-grid"')
        self.assertNotContains(response, 'class="list-row gallery-row"')

    def test_project_cell_is_a_title_link_then_a_meta_line(self):
        response = self.client.get(self.gallery_url())
        body = response.content.decode()
        start = body.index('<td class="gallery-cell-repository" data-label="Project">')
        cell = body[start : body.index("</td>", start)]

        self.assertIn('<a class="repo-title" href="https://github.com/example/', cell)
        self.assertIn('<p class="repo-meta">', cell)
        self.assertIn('<span class="repo-assignment">', cell)
        self.assertLess(cell.index('class="repo-title"'), cell.index('class="repo-meta"'))

    def test_gallery_table_drops_the_redundant_repository_label(self):
        # The "Submitted repository" caption duplicated the table's own
        # "Repository" column header once the entries became a real table.
        response = self.client.get(self.gallery_url())

        self.assertNotContains(response, "gallery-repository-label")
        self.assertNotContains(response, "Submitted repository")

    def test_gallery_template_keeps_the_shared_readability_contract(self):
        template = Path(__file__).resolve().parents[1] / "templates/projects/site_gallery.html"
        self.assertEqual(template_readability_issues(template.read_text()), [])


class GalleryPaginationSemanticsTests(SimpleTestCase):
    """The gallery draws the site's one paginator, with no rules of its own."""

    template = Path(__file__).resolve().parents[1] / "templates/projects/site_gallery.html"

    def test_the_gallery_includes_the_shared_pagination_partial(self):
        source = self.template.read_text()

        self.assertIn("{% include 'include/pagination.html' with", source)
        self.assertFalse(
            (self.template.parent / "_gallery_pagination.html").exists(),
            "the page-specific paginator was retired",
        )

    def test_the_gallery_carries_no_pagination_styles_of_its_own(self):
        source = self.template.read_text()

        self.assertNotIn("gallery-page", source)
        self.assertNotIn("gallery-pagination", source)

    def test_the_current_page_is_the_shared_ink_filled_pill(self):
        paginator = Paginator(range(51), 25)
        markup = render_to_string(
            "include/pagination.html",
            {
                "pagination_page": paginator.page(2),
                "pagination_range": paginator.get_elided_page_range(2, on_each_side=1),
                "pagination_querystring": "&course=example",
                "pagination_label": "Project submission pages",
            },
        )

        self.assertIn('class="pagination filter-pills pagination-pills"', markup)
        self.assertInHTML(
            '<span class="filter-pill pagination-number" aria-current="page">2</span>', markup
        )
        self.assertIn('href="?page=3&amp;course=example"', markup)
