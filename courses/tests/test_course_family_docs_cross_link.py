from unittest import mock

from django.test import TestCase
from django.urls import NoReverseMatch, reverse

from courses.models import Course, Enrollment, ProjectSubmission, User
from courses.views import course_page_context
from courses.views.course_page_context import (
    family_course_docs_links,
    family_docs_path,
    family_general_docs_links,
)
from test_support.course_catalog import make_cohort


class FamilyGeneralDocsLinksTests(TestCase):
    """The general group links only docs pages that still resolve, plus the FAQ hub."""

    def test_only_resolving_logistics_pages_render(self):
        links = family_general_docs_links()
        urls = [link["url"] for link in links]

        self.assertIn("/docs/courses/zoomcamp-logistics/", urls)
        self.assertIn(reverse("faq-home"), urls)
        # Curated pages the synthetic docs tree does not publish are dropped,
        # never dead links.
        self.assertNotIn("/docs/courses/zoomcamp-logistics/homework/", urls)
        self.assertNotIn("/docs/courses/zoomcamp-logistics/slack/", urls)
        for link in links:
            self.assertFalse(link["external"])

    def test_general_links_come_first_with_faq_hub_last(self):
        links = family_general_docs_links()

        self.assertEqual(links[0]["title"], "How Zoomcamps work")
        self.assertEqual(links[-1]["title"], "FAQ hub")


class FamilyDocsHubTests(TestCase):
    """The family landing's docs hub: two link groups, no lone button."""

    def setUp(self):
        self.family = Course.objects.create(
            slug="ai-dev-tools-zoomcamp",
            title="AI Dev Tools Zoomcamp",
            outcome="Build and ship an AI-native application.",
            docs_url="https://datatalks.club/docs/courses/ai-dev-tools-zoomcamp/",
            github_repo_url="https://github.com/DataTalksClub/ai-dev-tools-zoomcamp",
        )
        make_cohort(self.family, 2026, project_count=1)
        self.url = reverse("course_family", args=[self.family.slug])

    def test_family_page_renders_two_link_groups(self):
        response = self.client.get(self.url)

        self.assertContains(response, '<h2 id="docs-heading">Course documentation</h2>', html=True)
        self.assertContains(response, "<h3>Zoomcamp logistics</h3>", html=True)
        self.assertContains(response, "<h3>This course</h3>", html=True)
        self.assertNotContains(response, "Open course docs")
        # General group: the logistics guide home and the FAQ hub.
        self.assertContains(response, 'href="/docs/courses/zoomcamp-logistics/"')
        self.assertContains(response, f'href="{reverse("faq-home")}"')
        # Course group: the per-course FAQ home, the guide's setup page,
        # the front cohort's leaderboard and the repository.
        self.assertContains(response, f'href="{reverse("course_faq", args=[self.family.slug])}"')
        self.assertContains(response, 'href="/docs/courses/ai-dev-tools-zoomcamp/getting-started/"')
        self.assertContains(
            response,
            f'href="{reverse("cohort_leaderboard", args=[self.family.slug, "2026"])}"',
        )
        self.assertContains(
            response, 'href="https://github.com/DataTalksClub/ai-dev-tools-zoomcamp"'
        )

    def test_external_course_links_open_in_a_new_tab(self):
        body = self.client.get(self.url).content.decode()
        docs = body[body.index('id="docs-heading"') :]

        repo_link = docs.index("https://github.com/DataTalksClub/ai-dev-tools-zoomcamp")
        self.assertIn(
            'target="_blank"',
            docs[repo_link : repo_link + 200],
        )

    def test_project_submissions_link_needs_learner_projects(self):
        response = self.client.get(self.url)
        self.assertNotContains(response, "Project submissions")

        cohort = self.family.cohorts.get()
        user = User.objects.create_user(username="docs-hub-learner")
        enrollment = Enrollment.objects.create(student=user, course=cohort)
        ProjectSubmission.objects.create(
            project=cohort.project_set.get(),
            student=user,
            enrollment=enrollment,
            github_link="https://github.com/example/docs-hub-project",
        )

        response = self.client.get(self.url)
        self.assertContains(response, "Project submissions")
        self.assertContains(response, f'href="/courses/projects?course={self.family.slug}"')

    def test_family_without_docs_url_still_links_its_faq_and_leaderboard(self):
        family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")
        make_cohort(family, 2026, project_count=1)

        response = self.client.get(reverse("course_family", args=[family.slug]))

        # No guide pages without a docs URL, but the general group, the
        # per-course FAQ home and the leaderboard still render.
        self.assertContains(response, "<h3>Zoomcamp logistics</h3>", html=True)
        self.assertContains(response, f'href="{reverse("course_faq", args=[family.slug])}"')
        self.assertContains(
            response,
            f'href="{reverse("cohort_leaderboard", args=[family.slug, "2026"])}"',
        )
        self.assertNotContains(response, "getting-started")
        self.assertNotContains(response, "Course repo on GitHub")

    def test_stale_docs_url_drops_guide_links_but_keeps_the_rest(self):
        family = Course.objects.create(
            slug="stale-docs-course",
            title="Stale Docs Course",
            docs_url="https://datatalks.club/docs/courses/does-not-exist/",
        )
        make_cohort(family, 2026, project_count=1)

        self.assertEqual(family_docs_path(family), "")
        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "<h3>Course logistics</h3>", html=True)
        self.assertContains(
            response,
            f'href="{reverse("cohort_leaderboard", args=[family.slug, "2026"])}"',
        )

    def test_non_zoomcamp_family_names_the_general_group_for_its_format(self):
        Course.objects.create(slug="bare-course", title="Bare Course")
        response = self.client.get(reverse("course_family", args=["bare-course"]))

        self.assertContains(response, "<h3>Course logistics</h3>", html=True)
        self.assertNotContains(response, "<h3>Zoomcamp logistics</h3>")

    def test_family_with_no_course_data_renders_only_the_general_group(self):
        family = Course.objects.create(slug="bare-course", title="Bare Course")

        self.assertEqual(family_docs_path(family), "")
        self.assertEqual(
            family_course_docs_links(
                family,
                faq_url="",
                front_cohort=None,
                has_learner_projects=False,
                materials_url="",
            ),
            (),
        )
        response = self.client.get(reverse("course_family", args=[family.slug]))

        self.assertContains(response, "<h3>Course logistics</h3>", html=True)
        self.assertNotContains(response, "<h3>This course</h3>")
        self.assertNotContains(response, "Open course docs")


class FamilyCourseDocsLinksUnitTests(TestCase):
    """Branches that need data the synthetic fixtures do not carry."""

    def test_slack_channel_links_the_join_page(self):
        family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")

        with mock.patch.object(
            course_page_context,
            "faq_course_for_family_slug",
            return_value={
                "slug": "data-engineering-zoomcamp",
                "slack_channel": "course-data-engineering",
            },
        ):
            (faq_link, *_, slack_link) = family_course_docs_links(
                family,
                faq_url="/courses/de-zoomcamp/faq",
                front_cohort=None,
                has_learner_projects=False,
                materials_url="",
            )

        self.assertEqual(faq_link["title"], "Course FAQ")
        self.assertFalse(faq_link["external"])
        self.assertEqual(slack_link["title"], "#course-data-engineering")
        self.assertEqual(slack_link["url"], reverse("slack"))
        self.assertFalse(slack_link["external"])

    def test_legacy_faq_url_renders_as_an_external_link(self):
        family = Course.objects.create(
            slug="legacy-course",
            title="Legacy Course",
            faq_document_url="https://example.invalid/legacy-course-faq",
        )

        with mock.patch.object(
            course_page_context, "faq_course_for_family_slug", return_value=None
        ):
            (link,) = family_course_docs_links(
                family,
                faq_url="https://example.invalid/legacy-course-faq",
                front_cohort=None,
                has_learner_projects=False,
                materials_url="",
            )

        self.assertEqual(link["title"], "Course FAQ")
        self.assertEqual(link["url"], "https://example.invalid/legacy-course-faq")
        self.assertTrue(link["external"])

    def test_faq_home_falls_back_when_its_route_is_missing(self):
        family = Course.objects.create(slug="de-zoomcamp", title="Data Engineering Zoomcamp")

        with (
            mock.patch.object(
                course_page_context,
                "faq_course_for_family_slug",
                return_value={"slug": "data-engineering-zoomcamp"},
            ),
            mock.patch.object(
                course_page_context, "reverse", side_effect=NoReverseMatch("no route")
            ),
        ):
            (link,) = family_course_docs_links(
                family,
                faq_url="/courses/de-zoomcamp/faq",
                front_cohort=None,
                has_learner_projects=False,
                materials_url="",
            )

        self.assertEqual(link["url"], "/courses/de-zoomcamp/faq")
        self.assertFalse(link["external"])
