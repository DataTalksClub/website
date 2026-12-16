from datetime import timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.studio_test_support import make_studio_user
from courses.models.cohort import Cohort, Course
from courses.models.project import CourseReviewCriteriaSet, Project, ProjectState
from courses.services.attempt_flow import criteria_url, submit_url

CRITERIA_YAML = """- id: comparison
  title: Comparison
  type: scale
  options:
    - points: 0
      text: No results
    - points: 4
      text: Results compared
"""


class StudioProjectCriteriaTests(TestCase):
    def setUp(self):
        self.course = Course.objects.create(slug="test-family", title="Test Family")
        self.cohort = Cohort.objects.create(
            course=self.course, identifier="2026", slug="test-2026", title="Test 2026"
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="project",
            title="Project",
            submission_due_date=timezone.now() + timedelta(days=1),
            peer_review_due_date=timezone.now() + timedelta(days=5),
        )
        self.url = reverse("studio_courses_project_criteria", args=[self.cohort.slug])
        self.client.force_login(make_studio_user(username="operator", roles=("course_operator",)))

    def create_set(self, slug, url=None):
        self.assertRedirects(
            self.client.post(
                url or self.url,
                {
                    "action": "create",
                    "title": slug.title(),
                    "slug": slug,
                    "criteria": CRITERIA_YAML,
                },
            ),
            url or self.url,
        )

    def test_operator_creates_two_sets_and_selects_one_for_the_project(self):
        self.create_set("standard")
        self.create_set("research")
        research = CourseReviewCriteriaSet.objects.get(course=self.course, slug="research")
        self.assertContains(self.client.get(self.url), "Standard")
        self.assertContains(self.client.get(self.url), "Research")
        self.assertRedirects(
            self.client.post(
                self.url,
                {
                    "action": "assign",
                    "project": self.project.pk,
                    "criteria_set": research.criteria_set_id,
                },
            ),
            self.url,
        )
        self.project.refresh_from_db()
        self.assertEqual(self.project.criteria_set_id, research.criteria_set_id)
        self.assertTrue(self.project.criteria_set_operator_managed)

    def test_other_course_choices_and_changes_after_review_are_rejected(self):
        other_course = Course.objects.create(slug="other-family", title="Other Family")
        other = Cohort.objects.create(
            course=other_course, identifier="2026", slug="other-2026", title="Other 2026"
        )
        self.create_set("other", reverse("studio_courses_project_criteria", args=[other.slug]))
        foreign = CourseReviewCriteriaSet.objects.get(course=other_course, slug="other")
        self.assertNotContains(self.client.get(self.url), ">Other</option>")
        self.assertEqual(
            self.client.post(
                self.url,
                {
                    "action": "assign",
                    "project": self.project.pk,
                    "criteria_set": foreign.criteria_set_id,
                },
            ).status_code,
            404,
        )

        self.create_set("research")
        research = CourseReviewCriteriaSet.objects.get(course=self.course, slug="research")
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save(update_fields=["state"])
        self.assertContains(self.client.get(self.url), "Locked after peer review starts.")
        self.assertRedirects(
            self.client.post(
                self.url,
                {
                    "action": "assign",
                    "project": self.project.pk,
                    "criteria_set": research.criteria_set_id,
                },
            ),
            self.url,
        )
        self.project.refresh_from_db()
        self.assertIsNone(self.project.criteria_set_id)

    def test_non_operator_cannot_open_or_post_to_settings(self):
        self.client.force_login(make_studio_user(username="other-staff"))
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "create"}).status_code, 403)

    def test_operator_selected_set_has_its_own_public_criteria_link(self):
        self.course.slug = "production-ai-agents-generative-media"
        self.course.save(update_fields=["slug"])
        self.create_set("custom")
        selected = CourseReviewCriteriaSet.objects.get(course=self.course, slug="custom")
        self.assertRedirects(
            self.client.post(
                self.url,
                {
                    "action": "assign",
                    "project": self.project.pk,
                    "criteria_set": selected.criteria_set_id,
                },
            ),
            self.url,
        )
        self.client.logout()
        self.project.refresh_from_db()
        self.assertContains(
            self.client.get(submit_url(self.project)), f'href="{criteria_url(self.project)}"'
        )
        self.assertContains(
            self.client.get(criteria_url(self.project)), 'data-criterion="comparison"'
        )
