"""Studio pages render under production's URL shape, where loginas is unmounted.

Production sets ``ADMIN_BREAK_GLASS=False``, so ``website/urls.py`` does not
mount ``loginas.urls``. Test settings default it to True, which hid a
``NoReverseMatch`` on ``{% url 'loginas-user-login' %}`` in the project
submissions and enrollment edit pages: every staff request for them was a 500
in production (ml-zoomcamp-2021 project-capstone, 2026-12-09).
"""

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

from django.template.base import Lexer, TokenType
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import NoReverseMatch, reverse

from accounts.studio_test_support import grant_studio_role
from courses.models import (
    Cohort,
    Enrollment,
    Project,
    ProjectState,
    ProjectSubmission,
    User,
)
from courses.models.cohort import CurriculumFormat


def _production_urlconf():
    """``website/urls.py`` evaluated with break-glass admin off, as in production."""
    with override_settings(ADMIN_BREAK_GLASS=False):
        spec = importlib.util.spec_from_file_location(
            "website.urls_production_shape",
            str(Path("website/urls.py")),
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


PRODUCTION_URLCONF = _production_urlconf()


@override_settings(ADMIN_BREAK_GLASS=False, ROOT_URLCONF=PRODUCTION_URLCONF)
class StudioPagesWithoutLoginAsRoutesTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.staff = User.objects.create_user(
            username="staff@test.com",
            email="staff@test.com",
            password="staff123",
            is_staff=True,
        )
        grant_studio_role(self.staff, "course_operator")
        # Shaped like the migrated ml-zoomcamp-2021 cohort: legacy curriculum,
        # a completed capstone with no criteria set, scored submissions.
        self.cohort = Cohort.objects.create(
            slug="ml-zoomcamp-2021",
            title="Machine Learning Zoomcamp 2021",
            year=2021,
            curriculum_format=CurriculumFormat.LEGACY,
        )
        self.project = Project.objects.create(
            course=self.cohort,
            slug="project-capstone",
            title="Capstone",
            submission_due_date=datetime(2021, 12, 20, tzinfo=UTC),
            peer_review_due_date=datetime(2021, 12, 27, tzinfo=UTC),
            state=ProjectState.COMPLETED.value,
        )
        self.student = User.objects.create_user(username="student-1", email="", password="x")
        self.enrollment = Enrollment.objects.create(student=self.student, course=self.cohort)
        ProjectSubmission.objects.create(
            project=self.project,
            student=self.student,
            enrollment=self.enrollment,
            github_link="https://github.com/example/capstone",
            commit_id="",
            total_score=17,
            passed=True,
        )
        self.client.force_login(self.staff)

    def test_loginas_route_is_unmounted(self):
        with self.assertRaises(NoReverseMatch):
            reverse("loginas-user-login", kwargs={"user_id": self.student.id})

    def test_legacy_cohort_project_submissions_page_renders(self):
        url = reverse(
            "studio_courses_project_submissions",
            kwargs={
                "course_slug": self.cohort.slug,
                "project_slug": self.project.slug,
            },
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "student-1")
        self.assertNotContains(response, "Log in as")

    def test_enrollment_edit_page_renders(self):
        url = reverse(
            "studio_courses_enrollment_edit",
            kwargs={
                "course_slug": self.cohort.slug,
                "enrollment_id": self.enrollment.id,
            },
        )

        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Log in as student")


REPO_ROOT = Path(__file__).resolve().parents[2]
SKIPPED_DIRS = {".git", ".venv", "node_modules", "staticfiles"}


def _repo_templates():
    for path in sorted(REPO_ROOT.rglob("*.html")):
        if SKIPPED_DIRS.isdisjoint(path.relative_to(REPO_ROOT).parts):
            yield path


def _ungated_loginas_reverses(source):
    """Lines that reverse a loginas route outside an ``if login_as_enabled`` block."""
    open_blocks: list[str] = []
    ungated = []
    for token in Lexer(source).tokenize():
        if token.token_type != TokenType.BLOCK:
            continue
        tag, _, _ = token.contents.partition(" ")
        if tag == "if":
            open_blocks.append(token.contents)
        elif tag == "endif" and open_blocks:
            open_blocks.pop()
        elif tag == "url" and "loginas-" in token.contents:
            if "if login_as_enabled" not in open_blocks:
                ungated.append(token.lineno)
    return ungated


class LoginAsTemplateGuardTests(SimpleTestCase):
    """Every template ``{% url 'loginas-...' %}`` sits inside ``{% if login_as_enabled %}``.

    loginas is mounted only in break-glass mode, so an ungated reverse is a
    production 500 that test settings (break-glass on) cannot show.
    """

    def test_detector_flags_an_ungated_reverse(self):
        ungated = "{% if x %}{% endif %}\n{% url 'loginas-user-login' 1 %}"
        gated = "{% if login_as_enabled %}{% url 'loginas-user-login' 1 %}{% endif %}"

        self.assertEqual(_ungated_loginas_reverses(ungated), [2])
        self.assertEqual(_ungated_loginas_reverses(gated), [])

    def test_every_loginas_reverse_is_gated(self):
        templates = list(_repo_templates())
        self.assertTrue(templates)
        offenders = [
            f"{path.relative_to(REPO_ROOT)}:{line}"
            for path in templates
            for line in _ungated_loginas_reverses(path.read_text(encoding="utf-8"))
        ]

        self.assertEqual(offenders, [])
