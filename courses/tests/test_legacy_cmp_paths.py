"""The course-management platform's root-level URLs still reach their pages.

``courses.datatalks.club`` served ``/<cohort>/leaderboard``, ``/<cohort>/homework/<slug>``,
``/register/<campaign>/`` and ``/wrapped/<year>/``.  Learners hold links in that shape (homework
reminders, registration confirmations, Wrapped pages), and a form started there before the move
posts to it.  Each answers with one permanent hop to the page that now serves it, keeps the query,
and is a 404 -- never a guess -- when nothing here serves the target.
"""

from django.test import Client, TestCase, override_settings

from courses.models import Cohort


class LegacyCmpPathTests(TestCase):
    cohort: Cohort

    @classmethod
    def setUpTestData(cls) -> None:
        cls.cohort = Cohort.objects.create(
            title="Slash Camp 2026",
            slug="slash-camp-2026",
            description="Legacy path fixture",
            visible=True,
        )

    def assertMovedTo(self, path: str, target: str, *, status: int = 301) -> None:
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, path)
        self.assertEqual(response.headers["Location"], target, path)

    def test_a_cohort_page_keeps_its_name_behind_the_courses_prefix(self) -> None:
        for legacy, canonical in {
            "/slash-camp-2026/leaderboard": "/courses/slash-camp-2026/leaderboard",
            "/slash-camp-2026/dashboard": "/courses/slash-camp-2026/dashboard",
            "/slash-camp-2026/enrollment": "/courses/slash-camp-2026/enrollment",
            "/slash-camp-2026/homework/hw1": "/courses/slash-camp-2026/homework/hw1",
            "/slash-camp-2026/homework/hw1/stats": "/courses/slash-camp-2026/homework/hw1/stats",
            "/slash-camp-2026/project/capstone": "/courses/slash-camp-2026/project/capstone",
            "/slash-camp-2026/calendar.ics": "/courses/slash-camp-2026/calendar.ics",
        }.items():
            with self.subTest(legacy=legacy):
                self.assertMovedTo(legacy, canonical)

    def test_the_family_qualified_spelling_reaches_the_same_pages(self) -> None:
        self.assertMovedTo("/slash-camp/2026/leaderboard", "/courses/slash-camp/2026/leaderboard")
        self.assertMovedTo("/slash-camp/2026/homework/hw1", "/courses/slash-camp/2026/homework/hw1")

    def test_the_query_string_survives_the_hop_byte_for_byte(self) -> None:
        self.assertMovedTo(
            "/slash-camp-2026/leaderboard?utm_source=mail&next=%2Fa%3Fb%3D1",
            "/courses/slash-camp-2026/leaderboard?utm_source=mail&next=%2Fa%3Fb%3D1",
        )

    def test_a_form_posted_to_the_old_address_is_replayed_with_its_method(self) -> None:
        """308, not 301: a 301 turns the submission into a GET and drops it."""

        client = Client(enforce_csrf_checks=True)
        response = client.post("/slash-camp-2026/homework/hw1?x=1", {"answer": "42"})

        self.assertEqual(response.status_code, 308)
        self.assertEqual(response.headers["Location"], "/courses/slash-camp-2026/homework/hw1?x=1")

    def test_a_hop_lands_on_the_page_without_a_second_redirect(self) -> None:
        response = self.client.get("/slash-camp-2026/leaderboard", follow=True)

        self.assertEqual(response.redirect_chain, [("/courses/slash-camp-2026/leaderboard", 301)])

    def test_registration_and_wrapped_move_under_courses(self) -> None:
        for legacy, canonical in {
            "/register/de-zoomcamp/": "/courses/register/de-zoomcamp/",
            "/register/de-zoomcamp/?utm_campaign=x": (
                "/courses/register/de-zoomcamp/?utm_campaign=x"
            ),
            "/register/confirm/abc123/": "/courses/register/confirm/abc123/",
            "/wrapped/2025/": "/courses/wrapped/2025/",
            "/wrapped/2025/42/": "/courses/wrapped/2025/42/",
        }.items():
            with self.subTest(legacy=legacy):
                self.assertMovedTo(legacy, canonical)

    def test_nothing_is_inferred_for_a_name_this_site_does_not_serve(self) -> None:
        for path in (
            "/no-such-cohort/leaderboard",
            "/slash-camp-2026/no-such-page",
            "/slash-camp/2099/leaderboard",
            "/register/",
            "/wrapped/not-a-year/",
            # Reserved prefixes and test-only fixture paths must never be captured.
            "/studio/_fixtures/high-risk/",
            "/api/v1/admin/_fixtures/bulk",
            "/studio/leaderboard",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404, path)

    def test_only_get_head_and_post_are_answered(self) -> None:
        self.assertEqual(self.client.put("/slash-camp-2026/leaderboard").status_code, 405)
        self.assertEqual(self.client.head("/slash-camp-2026/leaderboard").status_code, 301)

    def test_a_request_on_the_old_courses_host_is_sent_to_the_canonical_origin(self) -> None:
        """Added as a domain, ``courses.datatalks.club`` must not keep the learner there."""

        with override_settings(
            ALLOWED_HOSTS=["courses.datatalks.club"],
            CMP_BASE_URL="https://courses.datatalks.club",
            ACCOUNT_CANONICAL_ORIGIN="https://datatalks.club",
        ):
            for path, target in {
                "/slash-camp-2026/leaderboard?x=1": (
                    "https://datatalks.club/courses/slash-camp-2026/leaderboard?x=1"
                ),
                "/slash-camp-2026/": "https://datatalks.club/courses/slash-camp/2026",
                "/register/de-zoomcamp/": "https://datatalks.club/courses/register/de-zoomcamp/",
            }.items():
                with self.subTest(path=path):
                    response = self.client.get(path, HTTP_HOST="courses.datatalks.club")
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response.headers["Location"], target)
