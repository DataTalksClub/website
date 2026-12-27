from uuid import UUID

from django.test import SimpleTestCase
from django.urls import resolve, reverse

from slack_access.views import vouch


class PageUrlTests(SimpleTestCase):
    def test_slack_announcement_redirect_uses_the_exact_campaign_url(self):
        response = self.client.get("/go/slack-announcement-test-1")

        self.assertEqual(response.status_code, 301)
        self.assertEqual(
            response.headers["Location"],
            "https://aishippinglabs.com/courses/aihero?utm_source=slack"
            "&utm_medium=announcement&utm_campaign=slack_slot_test_2027_01",
        )

    def test_slack_vouch_reverses_without_slash_and_redirects_safe_requests(self):
        key = UUID(int=1)
        path = reverse("slack-access:vouch", args=[key])
        self.assertEqual(path, f"/community/slack/vouch/{key}")
        query = "x=a%2Fb&x=&q=A+B&q=A%20B"

        for method in ("get", "head"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(f"{path}/?{query}")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], f"{path}?{query}")
                self.assertIn("no-store", response.headers["Cache-Control"])

        # A form opened before the migration still reaches the vouch guard.
        response = self.client.post(f"{path}/", {"acknowledge": "on"})
        self.assertEqual(response.status_code, 403)
        self.assertIs(resolve(path).func, vouch)

    def test_machine_and_post_only_routes_keep_their_path(self):
        cases = {
            "health-index": ((), "/health/"),
            "site-feed": ((), "/feed.xml"),
            "content-sync-ci": ((), "/api/content-sync/ci/"),
            "google_callback": ((), "/accounts/google/login/callback/"),
            "mcp-course-catalog": (("list",), "/api/mcp/courses/list"),
            "academy:api_signup": ((), "/academy/api/signup"),
            "wrapped_share_create": ((2026,), "/courses/wrapped/2026/share/create/"),
            "surveys:request-certificate": (("survey",), "/surveys/survey/certificate-request/"),
        }
        for name, (args, path) in cases.items():
            with self.subTest(name=name):
                self.assertEqual(reverse(name, args=args), path)
                self.assertEqual(resolve(path).view_name, name)

    def test_wrapped_and_tools_redirect_without_resolving_a_generic_course(self):
        for name, args, expected in (
            ("wrapped", (2026,), "/courses/wrapped/2026"),
            ("parquet-viewer", (), "/tools/parquet-viewer"),
            ("mlops-maturity-scan", (), "/tools/mlops-maturity-scan"),
            ("agent-eval-tool-finder", (), "/tools/agent-evaluation-tool-finder"),
        ):
            with self.subTest(name=name):
                self.assertEqual(reverse(name, args=args), expected)
                self.assertEqual(resolve(expected).url_name, name)
                response = self.client.get(f"{expected}/?utm_source=url-test")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response.headers["Location"], f"{expected}?utm_source=url-test")
