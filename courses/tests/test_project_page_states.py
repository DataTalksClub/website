"""The project page: Markdown brief, criteria link, post-deadline state, login ?next=."""

from datetime import timedelta
from urllib.parse import quote

from django.urls import reverse
from django.utils import timezone

from courses.models import ProjectState, ReviewCriteria, ReviewCriteriaTypes
from courses.models.cohort import CurriculumFormat
from courses.models.project import ProjectCriteriaAssignment, project_has_review_criteria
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


class ProjectBriefSectionLinkTests(ProjectViewTestBase):
    """A brief copied from the course repository links its own sections the GitHub way."""

    def brief(self, description):
        self.project.description = description
        self.project.save()
        return self.client.get(self.project_url())

    def test_links_to_the_briefs_own_sections_land_on_them(self):
        response = self.brief(
            "## Two tracks\n\n"
            "Meet the [Standard requirements](#standard-requirements).\n\n"
            "## Standard requirements\n\n"
            "Use **at least 2 GPU media models**.\n\n"
            "## Review\n\n"
            "For Standard capstones, use the [11-area peer-review rubric](#peer-review-rubric).\n\n"
            "## Peer-review rubric\n\n"
            "**Problem description**\n\n"
            "* 0: no description.\n"
        )

        self.assertContains(
            response, '<h2 id="standard-requirements">Standard requirements</h2>', html=True
        )
        self.assertContains(
            response, '<h2 id="peer-review-rubric">Peer-review rubric</h2>', html=True
        )
        # The link is the one that was authored, and it has exactly one target.
        self.assertContains(
            response, '<a href="#peer-review-rubric">11-area peer-review rubric</a>', html=True
        )
        content = response.content.decode()
        self.assertEqual(content.count('id="peer-review-rubric"'), 1)
        self.assertEqual(content.count('id="standard-requirements"'), 1)
        # A heading nothing links to stays as the renderer emitted it.
        self.assertContains(response, "<h2>Review</h2>", html=True)

    def test_headings_stay_plain_when_the_brief_links_to_no_section(self):
        response = self.brief(
            "## Course Project\n\nSee [the criteria](https://datatalks.club/).\n\n## Review\n"
        )

        self.assertContains(response, "<h2>Course Project</h2>", html=True)
        self.assertContains(response, "<h2>Review</h2>", html=True)

    def test_a_link_to_a_section_the_brief_lacks_gets_no_invented_target(self):
        response = self.brief("## Review\n\nUse the [rubric](#peer-review-rubric).\n\n## Records\n")

        self.assertContains(response, '<a href="#peer-review-rubric">rubric</a>', html=True)
        self.assertNotContains(response, 'id="peer-review-rubric"')
        self.assertContains(response, "<h2>Records</h2>", html=True)

    def test_repeated_headings_take_githubs_numbering(self):
        response = self.brief(
            "See [the rubric](#rubric) and [the second](#rubric-1).\n\n"
            "## Rubric\n\n## Rubric\n\n## Rubric\n"
        )

        self.assertContains(response, '<h2 id="rubric">Rubric</h2>', html=True)
        self.assertContains(response, '<h2 id="rubric-1">Rubric</h2>', html=True)
        # The third heading is only reachable as #rubric-2, which nothing links to.
        self.assertEqual(response.content.decode().count("<h2>Rubric</h2>"), 1)

    def test_a_numbered_name_is_never_given_to_two_headings(self):
        response = self.brief(
            "See [the second](#rubric-1).\n\n## Rubric\n\n## Rubric\n\n## Rubric 1\n"
        )

        content = response.content.decode()
        self.assertIn('<h2 id="rubric-1">Rubric</h2>', content)
        self.assertEqual(content.count('id="rubric-1"'), 1)

    def test_a_heading_outside_the_ascii_fragment_alphabet_gets_no_id(self):
        response = self.brief("See [the rubric](#rubrik-übersicht).\n\n## Rubrik – Übersicht\n")

        # The sanitizer percent-encodes the fragment, so no heading can be named by it.
        self.assertContains(response, 'href="#rubrik-%C3%BCbersicht"')
        self.assertContains(response, "<h2>Rubrik – Übersicht</h2>", html=True)


class ProjectCriteriaLinkTests(ProjectViewTestBase):
    def create_criterion(self, title, *, checkbox=False):
        return ReviewCriteria.objects.create(
            course=self.course,
            description=title,
            review_criteria_type=(
                ReviewCriteriaTypes.CHECKBOXES.value
                if checkbox
                else ReviewCriteriaTypes.RADIO_BUTTONS.value
            ),
            options=[{"criteria": "Documented", "score": 1}, {"criteria": "Tested", "score": 2}],
        )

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
        cohort_criterion = self.create_criterion("Cohort criterion")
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
        self.assertNotContains(response, cohort_criterion.description)

    def test_future_project_links_to_its_cohort_review_criteria(self):
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.save()
        self.assertNotContains(self.client.get(self.project_url()), self.criteria_url())
        first = self.create_criterion("Reproducibility")
        second = self.create_criterion("Automation", checkbox=True)
        second.options.append({"criteria": "Manual setup required", "score": -1})
        second.save(update_fields=["options"])

        page = self.client.get(self.project_url())
        self.assertContains(page, f'href="{self.criteria_url()}">Evaluation criteria</a>')
        response = self.client.get(self.criteria_url())
        self.assertEqual(
            [row["id"] for row in response.context["project_criteria"]["criteria"]],
            [str(first.pk), str(second.pk)],
        )
        self.assertContains(response, "up to 5 points")
        self.assertContains(response, "Select all that apply")
        self.assertContains(response, "Documented")
        self.assertNotContains(response, 'content="noindex"')
        self.assertNotContains(response, "(bonus)")

    def test_assigned_review_criteria_take_precedence_over_cohort_rows(self):
        self.create_criterion("Cohort criterion")
        assigned = self.create_criterion("Assigned criterion")
        ProjectCriteriaAssignment.objects.create(
            project=self.project, criteria=assigned, position=0
        )

        response = self.client.get(self.criteria_url())
        self.assertContains(response, "Assigned criterion")
        self.assertNotContains(response, "Cohort criterion")

    def test_project_shows_cohort_preview_without_enabling_peer_review(self):
        self.create_criterion("Problem description")
        self.create_criterion("Model deployment")

        for curriculum_format in (CurriculumFormat.MODULES, CurriculumFormat.SHARED):
            with self.subTest(curriculum_format=curriculum_format):
                self.course.curriculum_format = curriculum_format
                self.course.save(update_fields=["curriculum_format"])

                page = self.client.get(self.project_url())
                self.assertContains(page, f'href="{self.criteria_url()}">Evaluation criteria</a>')
                response = self.client.get(self.criteria_url())
                self.assertContains(response, "the cohort's evaluation criteria as a reference")
                self.assertContains(response, "Problem description")
                self.assertContains(response, "Model deployment")
                self.assertNotContains(response, "Your peers score each project attempt")
                self.project.refresh_from_db()
                self.assertFalse(project_has_review_criteria(self.project))


class ProjectDeadlineStateTests(ProjectViewTestBase):
    def test_peer_review_project_says_submissions_closed_to_anonymous_visitors(self):
        self.project.state = ProjectState.PEER_REVIEWING.value
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertContains(response, "Peer review is in progress")
        self.assertNotContains(response, "Log in to submit")
        self.assertNotContains(response, "preview the requirements")

    def test_not_yet_open_project_says_so(self):
        self.project.state = ProjectState.CLOSED.value
        self.project.submission_due_date = timezone.now() + timedelta(days=30)
        self.project.save()

        response = self.client.get(self.project_url())

        self.assertContains(response, "Submissions are not open yet")
        self.assertNotContains(response, "Submissions closed on")
        self.assertNotContains(response, "Submissions are closed")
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
