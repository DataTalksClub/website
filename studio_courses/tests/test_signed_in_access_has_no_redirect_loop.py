"""A signed-in account never loops between a Studio page and the login page.

Regression: the staff application digest links to
``/studio/courses/registrations/<campaign>/?status=pending``.  The Studio
Courses gate used ``user_passes_test(login_url=...)``, which sends *any*
failing request to sign in, and the login view forwards a signed-in user
straight back to ``next``: a superuser without a course Studio role got
"redirected you too many times".  An account that may see the page sees it;
one that may not gets a 403; only anonymous visitors are sent to sign in.
"""

from __future__ import annotations

from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from accounts.navigation import COURSE_STUDIO_DENIED_MESSAGE
from accounts.studio_test_support import grant_studio_role
from courses.models import Cohort, RegistrationCampaign

MAX_HOPS = 6
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def follow(client: Client, url: str) -> list[tuple[int, str]]:
    """Follow redirects by hand, at most ``MAX_HOPS`` requests."""

    chain: list[tuple[int, str]] = []
    for _ in range(MAX_HOPS):
        response = client.get(url)
        chain.append((response.status_code, url))
        if response.status_code not in REDIRECT_STATUSES:
            return chain
        url = response.headers["Location"]
    return chain


class SignedInStudioCoursesAccessTests(TestCase):
    url: str

    @classmethod
    def setUpTestData(cls) -> None:
        course = Cohort.objects.create(slug="loop-course", title="Loop Course", description="")
        RegistrationCampaign.objects.create(
            slug="production-ai-agents-generative-media",
            title="Production AI Agents",
            current_course=course,
            marketing_markdown="Apply",
        )
        cls.url = (
            reverse(
                "studio_courses_campaign_registrations",
                kwargs={"campaign_slug": "production-ai-agents-generative-media"},
            )
            + "?status=pending"
        )

    def _user(self, username: str, **flags):
        user = get_user_model().objects.create_user(
            username=username,
            email=f"{username}@example.invalid",
            **flags,
        )
        user.set_unusable_password()
        user.save()
        return user

    def _social_only(self, username: str, **flags):
        user = self._user(username, **flags)
        SocialAccount.objects.create(user=user, provider="google", uid=f"uid-{username}")
        return user

    def _client(self, user, *, keep_staff_session: bool = True) -> Client:
        client = Client()
        client.force_login(user)
        if not keep_staff_session:
            session = client.session
            session.pop("studio_staff_session_id", None)
            session.save()
        return client

    def assert_no_loop(self, chain: list[tuple[int, str]]) -> None:
        self.assertLess(len(chain), MAX_HOPS, f"redirect loop: {chain}")

    def test_accounts_with_a_course_studio_role_see_the_page(self) -> None:
        site_admin = grant_studio_role(self._user("site-admin", is_staff=True), "site_admin")
        operator = grant_studio_role(self._user("operator", is_staff=True), "course_operator")
        social_site_admin = grant_studio_role(
            self._social_only("social-admin", is_staff=True, is_superuser=True), "site_admin"
        )
        for name, user, keep in (
            ("site_admin", site_admin, True),
            ("course_operator", operator, True),
            ("social-only superuser with site_admin", social_site_admin, True),
            ("site_admin without staff-session evidence", site_admin, False),
        ):
            with self.subTest(name):
                chain = follow(self._client(user, keep_staff_session=keep), self.url)
                self.assertEqual(chain, [(200, self.url)])

    def test_signed_in_accounts_without_the_role_get_403_not_a_loop(self) -> None:
        for name, user, keep in (
            ("superuser without a role", self._user("su", is_staff=True, is_superuser=True), True),
            ("superuser, not staff", self._user("su-ns", is_superuser=True), True),
            (
                "social-only superuser without a role",
                self._social_only("social-su", is_staff=True, is_superuser=True),
                True,
            ),
            ("staff without a role", self._user("staff", is_staff=True), True),
            (
                "role without is_staff",
                grant_studio_role(self._user("role-not-staff"), "course_operator"),
                True,
            ),
            ("learner", self._user("learner"), True),
            ("social-only learner", self._social_only("social-learner"), True),
            (
                "superuser without staff-session evidence",
                self._user("su-nosess", is_staff=True, is_superuser=True),
                False,
            ),
        ):
            with self.subTest(name):
                client = self._client(user, keep_staff_session=keep)
                chain = follow(client, self.url)
                self.assert_no_loop(chain)
                self.assertEqual(chain, [(403, self.url)])
                response = client.get(self.url)
                self.assertEqual(response.content.decode(), COURSE_STUDIO_DENIED_MESSAGE)

    def test_anonymous_visitor_is_sent_to_sign_in_once(self) -> None:
        chain = follow(Client(), self.url)
        self.assert_no_loop(chain)
        self.assertEqual(chain[0][0], 302)
        self.assertTrue(chain[1][1].startswith("/accounts/login/?next="))
        self.assertIn("status%3Dpending", chain[1][1])
        self.assertEqual(chain[1][0], 200)
        self.assertEqual(len(chain), 2)

    def test_surveys_studio_gate_has_the_same_contract(self) -> None:
        url = reverse("studio:survey-list")
        signed_in = self._client(self._user("survey-su", is_staff=True, is_superuser=True))
        self.assertEqual(follow(signed_in, url), [(403, url)])
        operator = grant_studio_role(self._user("survey-op", is_staff=True), "course_operator")
        self.assertEqual(follow(self._client(operator), url), [(200, url)])
        anonymous = follow(Client(), url)
        self.assertEqual([status for status, _ in anonymous], [302, 200])
