"""The Studio family answers without a trailing slash (canonical-urls.md)."""

from django.test import SimpleTestCase, TestCase
from django.urls import URLPattern, URLResolver, get_resolver, resolve, reverse

from accounts.studio_test_support import authenticated_studio_client, make_studio_user

SLASHLESS = (
    "/studio",
    "/studio/slack/destination",
    "/studio/surveys",
    "/studio/content-sync",
    "/studio/mail/mail",
    "/studio/users",
    "/studio/courses/campaigns/new",
)


class StudioRouteTableTests(SimpleTestCase):
    def test_no_studio_page_is_served_only_at_a_slashed_path(self) -> None:
        routes: list[str] = []

        def walk(patterns, prefix="") -> None:
            for entry in patterns:
                route = prefix + str(entry.pattern)
                if isinstance(entry, URLResolver):
                    walk(entry.url_patterns, route)
                elif isinstance(entry, URLPattern) and route.startswith("studio"):
                    routes.append(route)

        walk(get_resolver().url_patterns)
        missing = [r for r in routes if r.endswith("/") and r.removesuffix("/") not in routes]
        self.assertEqual(missing, [])

    def test_names_reverse_to_the_slashless_path(self) -> None:
        self.assertEqual(reverse("studio:home"), "/studio")
        self.assertEqual(reverse("studio:slack-destination"), "/studio/slack/destination")
        self.assertEqual(reverse("studio_user_list"), "/studio/users")

    def test_slashless_paths_resolve(self) -> None:
        for path in SLASHLESS:
            with self.subTest(path=path):
                resolve(path)


class StudioSlashRedirectTests(TestCase):
    def test_slashed_spelling_redirects_once_and_keeps_the_query(self) -> None:
        for path in SLASHLESS:
            with self.subTest(path=path):
                response = self.client.get(f"{path}/?next=a&next=b%20c")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], f"{path}?next=a&next=b%20c")
                self.assertIn("no-store", response["Cache-Control"])

    def test_staff_reach_the_slashless_page(self) -> None:
        staff = make_studio_user(username="studio-urls", roles=("site_admin",))
        self.client = authenticated_studio_client(staff)
        self.assertEqual(self.client.get("/studio/slack/destination").status_code, 200)

    def test_anonymous_sign_in_returns_to_the_slashless_path(self) -> None:
        response = self.client.get("/studio")
        self.assertEqual(response["Location"], "/accounts/login/?next=%2Fstudio")
