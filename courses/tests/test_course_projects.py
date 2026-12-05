from django.urls import reverse

from courses.models import ProjectState
from courses.tests.course_view_base import (
    CourseDetailViewTestBase,
    ProjectFixtureData,
    credentials,
)


class CourseProjectDisplayTest(CourseDetailViewTestBase):
    def test_course_view_with_completed_projects(self):
        self.client.login(**credentials)
        course_url = self.course_url()
        response = self.client.get(course_url)

        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "courses/course.html")
        self.assertTrue(response.context["has_completed_projects"])
        self.assertContains(response, "See all submitted projects")

    def test_course_view_without_completed_projects(self):
        self.completed_project.state = (
            ProjectState.COLLECTING_SUBMISSIONS.value
        )
        self.completed_project.save()

        self.client.login(**credentials)
        course_url = self.course_url()
        response = self.client.get(course_url)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_completed_projects"])
        self.assertNotContains(response, "See all submitted projects")

    def test_project_deadline_display_for_peer_review_state(self):
        pr_project = self.create_peer_review_project()
        self.create_project_submitter(pr_project)

        self.assert_course_page_contains_deadline(
            pr_project.submission_due_date
        )
        self.client.login(**credentials)
        self.assert_course_page_contains_deadline(
            pr_project.submission_due_date
        )
        self.client.logout()
        self.client.login(username="submitted@test.com", password="12345")
        self.assert_course_page_contains_deadline(
            pr_project.peer_review_due_date
        )


class CourseProjectOrderingTest(CourseDetailViewTestBase):
    """Mirrors CMP 1fb16f5: the cohort page lists projects by deadline."""

    def create_capstone(self, slug, days, state=None):
        return self.create_project(
            ProjectFixtureData(
                title=f"Capstone {slug}",
                slug=slug,
                state=state or ProjectState.COLLECTING_SUBMISSIONS.value,
                submission_days=days,
            )
        )

    def displayed_slugs(self, response):
        return [
            p.slug
            for p in response.context["projects"]
            if p.slug.startswith("cap-")
        ]

    def test_projects_sorted_by_submission_deadline_not_insertion(self):
        self.create_capstone("cap-1", 30)
        self.create_capstone("cap-2", 60)
        self.create_capstone("cap-0", 10)

        expected = ["cap-0", "cap-1", "cap-2"]
        response = self.client.get(self.course_url())
        self.assertEqual(self.displayed_slugs(response), expected)

        content = response.content.decode()
        positions = [
            content.index(f"Capstone {slug}") for slug in expected
        ]
        self.assertEqual(positions, sorted(positions))

        self.client.login(**credentials)
        response = self.client.get(self.course_url())
        self.assertEqual(self.displayed_slugs(response), expected)

    def test_equal_deadlines_fall_back_to_id(self):
        first = self.create_capstone("cap-b", 20)
        second = self.create_capstone("cap-a", 20)
        second.submission_due_date = first.submission_due_date
        second.save()

        response = self.client.get(self.course_url())
        self.assertEqual(
            self.displayed_slugs(response), ["cap-b", "cap-a"]
        )
