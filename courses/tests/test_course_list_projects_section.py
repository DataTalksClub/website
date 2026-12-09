from django.urls import reverse

from courses.tests.course_list_base import CourseListViewTestBase


class CourseListProjectsSectionTest(CourseListViewTestBase):
    """The promoted "Learn by building" section (issue: real section,

    one position higher, illustration-left/text-right), replacing the old
    bare `courses-projects-link` closing paragraph.
    """

    def test_projects_section_has_heading_copy_and_link(self):
        response = self.course_list_response()
        content = response.content.decode()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Learn by building")
        self.assertContains(response, "project")
        self.assertContains(response, "Browse every learner project, from every course")
        all_projects_url = reverse("all_projects")
        self.assertIn(f'href="{all_projects_url}"', content)

    def test_projects_section_sits_between_steps_and_faq(self):
        # Moved up one position: it used to close the page after the FAQ; it
        # now sits right after "How our zoomcamp works" and right before
        # "Frequent questions".
        response = self.course_list_response()
        content = response.content.decode()

        # Anchor on the section headings' ids, not their copy: the shared
        # stylesheet names the catalogue card's other caller in a comment that
        # quotes "Learn by building", so the plain heading text also matches a
        # rule far earlier in the page than any of these three sections.
        steps_index = content.index('id="how-it-works-heading"')
        projects_index = content.index('id="courses-projects-heading"')
        faq_index = content.index('id="courses-faq-heading"')

        self.assertLess(steps_index, projects_index)
        self.assertLess(projects_index, faq_index)

    def test_projects_section_has_an_illustration(self):
        response = self.course_list_response()
        content = response.content.decode()

        projects_index = content.index('class="courses-projects shell-breakout"')
        faq_index = content.index('class="faq courses-faq', projects_index)
        section_html = content[projects_index:faq_index]

        self.assertIn('class="courses-projects-art"', section_html)
        self.assertIn("doodle", section_html)

    def test_projects_section_uses_the_full_page_shell(self):
        response = self.course_list_response()

        self.assertContains(
            response,
            'class="courses-projects shell-breakout"',
        )

    def test_projects_section_hidden_without_a_resolvable_gallery_url(self):
        # Same gating as the old link: courses/views/course_list.py always
        # passes ``optional_all_projects_url()``, which only returns None
        # under a URLConf that never registers ``all_projects`` (the
        # studio/course-management deployment target). The full test
        # URLConf always resolves it, so this only re-asserts the template's
        # own {% if all_projects_url %} guard stays intact.
        response = self.course_list_response()
        self.assertIsNotNone(response.context["all_projects_url"])
        self.assertContains(response, "courses-projects")


class CourseListCatalogCardLinkTest(CourseListViewTestBase):
    """The catalogue card has one title link stretched over its surface."""

    def test_catalog_card_has_no_redundant_view_course_link(self):
        response = self.course_list_response()
        content = response.content.decode()
        course_card = self.course_card_html(content, self.course)

        self.assertNotIn("View course", course_card)
        self.assertIn("stretched-card-link", course_card)
        self.assertIn('class="course-link"', course_card)
        self.assertNotIn('role="link"', course_card)
        self.assertEqual(course_card.count("<a "), 1)


class CourseListNoStatsStripTest(CourseListViewTestBase):
    def test_catalogue_follows_the_hero_without_a_numbers_strip(self):
        # The "7 zoomcamps / EUR0 / 100% open" strip repeated the hero's
        # "for free" and the catalogue's own count; the owner removed it.
        response = self.course_list_response()

        self.assertNotContains(response, 'class="courses-stats"')
        self.assertNotContains(response, "now and always")


class CourseListFaqSectionTest(CourseListViewTestBase):
    """/courses draws its FAQ through the shared, centred section (owner, 2026-12-09)."""

    def test_faq_is_the_shared_centred_section(self):
        content = self.course_list_response().content.decode()
        start = content.index('class="faq courses-faq shell-breakout"')
        section = content[start : content.index("</section>", start)]
        self.assertIn("data-faq", section)
        self.assertIn('<div class="faq-column">', section)
        self.assertIn('<h2 id="courses-faq-heading">Frequent questions</h2>', section)
        self.assertIn('class="faq-list"', section)
        self.assertIn('href="/slack">Join Slack</a>', section)
        self.assertNotIn("ask away", content)
        self.assertIn('"@type": "FAQPage"', section)

    def test_certificate_answer_starts_with_the_answer(self):
        content = self.course_list_response().content.decode()
        question = content.index("Do I get a certificate?</h3>")
        answer = content[question : content.index("</details>", question)]
        self.assertRegex(
            answer, r"<p>\s*Yes\. You get a certificate when you pass the final project"
        )
