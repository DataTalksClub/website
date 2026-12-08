"""The registration page is cut into partials both course pages share (design review D6).

``courses/_course_hero.html``, ``courses/_course_sections.html``,
``courses/_registration_panel.html`` (the frame: callout plus one state include)
and the ``course-registration`` feature sheet
(``core/static/core/css/course-registration.css``).  No monospace in them: pills are the
plain ``.chip`` and schedule dates a plain ``dd``.
"""

from pathlib import Path

from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from courses.course_page_content import registration_course_hero
from courses.models import RegistrationCampaign
from courses.tests.registration_campaign_base import RegistrationCampaignBase

TEMPLATES = Path(__file__).resolve().parents[1] / "templates" / "courses"
REGISTRATION_SHEET = (
    Path(__file__).resolve().parents[2] / "core/static/core/css/course-registration.css"
)
PARTIALS = (
    "_course_hero.html",
    "_course_sections.html",
    "_registration_panel.html",
    "_registration_form.html",
)


class CoursePagePartialSourceTests(SimpleTestCase):
    def test_register_page_is_assembled_from_the_shared_partials(self):
        page = (TEMPLATES / "register.html").read_text()

        for include in (
            '{% design_system_css "course-registration" %}',
            '{% include "courses/_course_hero.html" with hero=course_hero',
            '{% include "courses/_course_sections.html"',
            '{% include "courses/_registration_panel.html" %}',
        ):
            self.assertIn(include, page)

    def test_the_partials_draw_no_monospace(self):
        for name in PARTIALS:
            source = (TEMPLATES / name).read_text()
            with self.subTest(partial=name):
                self.assertNotIn("status-pill", source)
                self.assertNotIn("mono-note", source)
                self.assertNotIn("mono-label", source)

    def test_the_panel_frame_switches_between_state_includes(self):
        panel = (TEMPLATES / "_registration_panel.html").read_text()

        for state in (
            "_registration_done.html",
            "_registration_state_new_visitor.html",
            "_registration_state_check_email.html",
            "_registration_state_member.html",
            "_registration_form.html",
        ):
            self.assertIn(f'{{% include "courses/{state}"', panel)

    def test_registration_panel_grid_items_may_shrink_and_wrap(self):
        # Restored from d0f47067 (dropped by merge 1898de07): both the panel/about
        # grid items and the single-column form must shrink and wrap under WCAG
        # 1.4.12 text spacing on 320px/360px screens.
        styles = REGISTRATION_SHEET.read_text()
        self.assertIn(
            ".registration-panel > *,\n.registration-form,\n.registration-about {\n  min-width: 0;",
            styles,
        )
        self.assertIn("grid-template-columns: minmax(0, 1fr);", styles)
        self.assertIn("overflow-wrap: anywhere;", styles)


class RegistrationCourseHeroTests(SimpleTestCase):
    def campaign(self, **fields):
        return RegistrationCampaign(
            slug="x", title="X Course", edition_label="2027 cohort", **fields
        )

    def test_pills_count_and_state(self):
        hero = registration_course_hero(
            self.campaign(requires_approval=True),
            signup_count=890,
            has_course=True,
            course_is_open=False,
            start_course_url="/courses/x/2027",
        )

        self.assertEqual(hero.pills, ("2027 cohort", "application · limited seats"))
        self.assertEqual(hero.count_line, "890 already registered for 2027 cohort")
        self.assertEqual(hero.state_title, "Registration is open.")
        self.assertEqual(hero.heading_id, "registration-heading")


class RegistrationPageRenderTests(RegistrationCampaignBase, TestCase):
    def test_hero_pills_are_chips_and_the_panel_keeps_its_heading(self):
        response = self.client.get(
            reverse("registration_campaign", kwargs={"campaign_slug": self.campaign.slug})
        )

        self.assertContains(response, '<span class="chip">2026 cohort</span>', html=True)
        self.assertNotContains(response, 'class="status-pill')
        self.assertContains(response, 'id="registration-heading"')
        self.assertContains(response, 'aria-labelledby="registration-form-heading"')
