"""Worker boot warms each visible course family page (intake f74583be)."""

from unittest.mock import patch

from django.template import loader
from django.test import TestCase

from courses.models import Course
from courses.views import course_page_context
from courses.views.course_page_context import warm_course_family_pages
from test_support.course_catalog import make_cohort


class CourseFamilyWarmupTests(TestCase):
    def setUp(self):
        self.family = Course.objects.create(slug="warm-course", title="Warm Course")
        make_cohort(self.family, 2026, project_count=1)
        Course.objects.create(slug="hidden-course", title="Hidden", visible=False)

    def test_builds_the_anonymous_context_for_visible_families_only(self):
        real = course_page_context.course_family_page_context
        with patch.object(
            course_page_context, "course_family_page_context", side_effect=real
        ) as build:
            self.assertEqual(warm_course_family_pages(), 1)

        build.assert_called_once()
        family, user = build.call_args.args
        self.assertEqual(family.slug, "warm-course")
        self.assertFalse(user.is_authenticated)

    def test_compiles_nested_course_and_registration_templates_at_boot(self):
        with patch.object(loader, "get_template", wraps=loader.get_template) as load:
            self.assertEqual(warm_course_family_pages(), 1)

        compiled = {call.args[0] for call in load.call_args_list}
        self.assertTrue(
            {
                "core/content_page.html",
                "courses/_family_primary_action.html",
                "courses/_registration_panel.html",
                "forms/_signup_form.html",
            }.issubset(compiled),
            compiled,
        )

    def test_a_failing_family_is_skipped_without_raising(self):
        Course.objects.create(slug="another-course", title="Another")
        with (
            patch.object(
                course_page_context,
                "course_family_page_context",
                side_effect=[RuntimeError("broken family"), {}],
            ),
            self.assertLogs(course_page_context.logger, level="WARNING") as logs,
        ):
            self.assertEqual(warm_course_family_pages(), 1)

        self.assertEqual(
            logs.output, [f"WARNING:{course_page_context.__name__}:course_family_warmup_failed"]
        )
