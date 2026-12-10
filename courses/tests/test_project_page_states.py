"""The project page: Markdown brief, criteria link, post-deadline state, login ?next=."""

from datetime import timedelta
from urllib.parse import quote

from django.urls import reverse
from django.utils import timezone

from courses.models import ProjectState
from courses.services.project_description import resolve_relative_links
from courses.tests.project_view_base import ProjectViewTestBase

PROJECT_MARKDOWN = """## Course Project

The goal of this project is to build an end-to-end data pipeline.

### Submitting

Submit on [DataTalks.Club](https://datatalks.club/).

> **Important**: keep the certificate name in your course profile up to date.

### Evaluation criteria

See [here](../../projects/README.md#evaluation-criteria)
"""

INSTRUCTIONS_URL = (
    "https://github.com/DataTalksClub/data-engineering-zoomcamp/blob/main/cohorts/2027/project.md"
)


class ProjectDescriptionMarkdownTests(ProjectViewTestBase):
    def test_description_renders_headings_links_and_blockquote(self):
        self.project.description = PROJECT_MARKDOWN
        self.project.instructions_url = INSTRUCTIONS_URL
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<h2>Course Project</h2>", html=True)
        self.assertContains(response, "<h3>Submitting</h3>", html=True)
        self.assertContains(response, "<blockquote>")
        self.assertContains(response, "<strong>Important</strong>")
        self.assertContains(response, 'href="https://datatalks.club/"')
        self.assertNotContains(response, "## Course Project")
        self.assertNotContains(response, "](https://")
        # The repository-relative link lands on the upstream file, not a 404 here.
        self.assertContains(
            response,
            'href="https://github.com/DataTalksClub/data-engineering-zoomcamp/blob/main/'
            'projects/README.md#evaluation-criteria"',
        )
        self.assertNotContains(response, "../../projects")

    def test_relative_link_without_a_base_keeps_only_its_label(self):
        self.assertEqual(
            resolve_relative_links("See [here](../../projects/README.md).", None),
            "See here.",
        )
        self.assertEqual(
            resolve_relative_links("[Top](#top) and [site](/courses/)", None),
            "[Top](#top) and [site](/courses/)",
        )

    def test_description_sits_on_the_content_ground_not_the_header(self):
        self.project.description = PROJECT_MARKDOWN
        self.project.save()

        content = self.client.get(self.project_url()).content.decode()

        header_end = content.index("</section>", content.index("content-page-header"))
        self.assertGreater(content.index("Course Project</h2>"), header_end)


class ProjectCriteriaLinkTests(ProjectViewTestBase):
    def criteria_url(self):
        return reverse(
            "cohort_project_criteria",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
                "project_slug": self.project.slug,
            },
        )

    def test_criteria_link_hidden_when_project_has_no_criteria(self):
        response = self.client.get(self.project_url())

        self.assertNotContains(response, "Evaluation criteria")
        self.assertNotContains(response, self.criteria_url())

    def test_criteria_page_without_criteria_is_a_friendly_empty_state(self):
        response = self.client.get(self.criteria_url())

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not published yet")
        self.assertContains(response, 'content="noindex"')
        self.assertContains(response, f'href="{self.project_url()}"')

    def test_criteria_page_of_a_not_yet_open_project_shows_its_rubric(self):
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.evaluation_criteria = [
            {
                "id": "problem",
                "title": "Problem description",
                "type": "scale",
                "options": [{"points": 0, "text": "None"}, {"points": 2, "text": "Clear"}],
            }
        ]
        self.project.save()

        page = self.client.get(self.project_url())
        self.assertContains(page, f'href="{self.criteria_url()}"')

        response = self.client.get(self.criteria_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-criterion="problem"')


class ProjectDeadlineStateTests(ProjectViewTestBase):
    def test_peer_review_project_says_submissions_closed_to_anonymous_visitors(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertContains(response, "Submissions closed on")
        self.assertNotContains(response, "Log in to submit")
        self.assertNotContains(response, "preview the requirements")

    def test_not_yet_open_project_says_so(self):
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertContains(response, "Submissions are not open yet")
        self.assertNotContains(response, "Submissions closed on")
        self.assertNotContains(response, "Log in to submit")

    def test_open_project_offers_login_that_returns_to_the_page(self):
        project_url = self.project_url()
        response = self.client.get(project_url)

        login_url = f"{reverse('login')}?next={quote(project_url, safe='/')}"
        self.assertContains(response, "Log in to submit")
        self.assertContains(response, f'href="{login_url}"')

    def test_closed_project_login_link_returns_to_the_page(self):
        self.project.state = ProjectState.COMPLETED.value
        self.project.save()
        project_url = self.project_url()

        response = self.client.get(project_url)

        self.assertContains(response, f'href="{reverse("login")}?next={project_url}"')

    def test_instructions_fall_back_to_the_cohort_repository_folder(self):
        family = self.course.course
        family.github_repo_url = "https://github.com/DataTalksClub/machine-learning-zoomcamp"
        family.save()
        self.project.instructions_url = ""
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertContains(
            response,
            "https://github.com/DataTalksClub/machine-learning-zoomcamp/tree/HEAD/cohorts/"
            f"{self.course.identifier}",
        )
        self.assertContains(response, "Course materials on GitHub")

    def test_new_format_project_hides_github_instructions_and_leads_with_brief(self):
        family = self.course.course
        family.github_repo_url = "https://github.com/DataTalksClub/machine-learning-zoomcamp"
        family.save()
        self.course.curriculum_format = "shared"
        self.course.save(update_fields=["curriculum_format"])
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.instructions_url = "https://github.com/DataTalksClub/machine-learning-zoomcamp/blob/main/projects/README.md"
        self.project.description = "# Projects\n\n## Deliverables\n\nShip a model in Docker."
        self.project.save()

        response = self.client.get(self.project_url())
        content = response.content.decode()

        self.assertEqual(response.status_code, 200)
        # No external GitHub Instructions button for new-format courses.
        self.assertNotContains(response, ">Instructions<")
        self.assertNotContains(response, "Course materials on GitHub")
        # Actual instructions render on-site, with no duplicate h1.
        self.assertContains(response, "<h2>Projects</h2>", html=True)
        self.assertContains(response, "<h2>Deliverables</h2>", html=True)
        self.assertNotContains(response, "<h1>Projects</h1>", html=True)
        # Instructions appear before the "Submissions are not open yet" notice.
        self.assertLess(
            content.index("<h2>Projects</h2>"),
            content.index("Submissions are not open yet"),
        )

    def test_new_format_project_without_instructions_url_never_falls_back_to_github(self):
        family = self.course.course
        family.github_repo_url = "https://github.com/DataTalksClub/machine-learning-zoomcamp"
        family.save()
        self.course.curriculum_format = "shared"
        self.course.save(update_fields=["curriculum_format"])
        self.project.instructions_url = ""
        self.project.description = "## Capstone\n\nBuild an end-to-end system."
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Course materials on GitHub")
        self.assertNotContains(response, "tree/HEAD/cohorts/")
        self.assertContains(response, "<h2>Capstone</h2>", html=True)

    def test_cohort_page_links_closed_project_with_onsite_instructions(self):
        self.course.curriculum_format = "shared"
        self.course.save(update_fields=["curriculum_format"])
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.description = "## Capstone\n\nBuild an end-to-end system."
        self.project.save()

        cohort_url = reverse(
            "cohort",
            kwargs={
                "course_slug": self.course.course.slug,
                "cohort_identifier": self.course.identifier,
            },
        )
        response = self.client.get(cohort_url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{self.project_url()}"')
