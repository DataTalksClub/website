"""Edge retention for quiet public pages and permanent redirects (intake 62054647)."""

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from core.cache_policy import ROUTE_CACHE_CLASSES, SHAREABLE_CACHE_CLASSES
from website import cutover


def _directives(response):
    return [d.strip() for d in response.get("Cache-Control", "").split(",") if d.strip()]


@override_settings(
    ALLOWED_HOSTS=["datatalks.club", "dev.datatalks.club"],
    NOINDEX=True,
    APEX_CUTOVER_ENABLED=True,
)
class EdgeRetentionTests(TestCase):
    def get(self, path, host="datatalks.club", client=None, **extra):
        return (client or self.client).get(path, HTTP_HOST=host, secure=True, **extra)

    def test_quiet_views_stay_within_the_edge_max_ttl(self):
        # CloudFront caps every object at the cache policy's max TTL (3600 s);
        # s-maxage plus the stale window must never ask for more.
        for view in cutover._QUIET_EDGE_VIEWS:
            cache_class = ROUTE_CACHE_CLASSES.get(view)
            with self.subTest(view=view):
                self.assertIn(cache_class, SHAREABLE_CACHE_CLASSES)
                if cache_class in cutover._EDGE_TTL_BY_CLASS:
                    self.assertLess(cutover._EDGE_TTL_BY_CLASS[cache_class], 3600)
        self.assertLessEqual(cutover._EDGE_RETENTION_SECONDS, 3600)

    def test_time_critical_views_keep_the_short_window(self):
        for view in (
            "core.views.home",
            "content.public_views.events",
            "content.public_views.event_detail",
            "content.public_views.event_detail_without_slug",
            "content.public_views.event_registration_count",
            "content.public_views.person_detail",
        ):
            with self.subTest(view=view):
                self.assertNotIn(view, cutover._QUIET_EDGE_VIEWS)

    def test_clean_anonymous_permanent_redirect_gets_edge_lifetime(self):
        for path, target in (("/slack.html", "/slack"), ("/podcast/", "/podcast")):
            with self.subTest(path=path):
                response = self.get(path)
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], target)
                directives = _directives(response)
                for directive in (
                    "public",
                    "max-age=300",
                    "s-maxage=600",
                    "stale-while-revalidate=3000",
                    "stale-if-error=86400",
                ):
                    self.assertIn(directive, directives)
                self.assertIn("Authorization", response["Vary"])
                self.assertFalse(response.cookies)

    def test_redirect_with_query_or_credentials_never_gets_a_shared_entry(self):
        user = get_user_model().objects.create_user(username="edge-member", password=None)
        logged_in = Client()
        logged_in.force_login(user)
        cases: tuple[tuple[str, str, dict[str, str], Client | None], ...] = (
            ("query ref invite", "/slack.html?ref=invite-code", {}, None),
            ("tracking query at origin", "/slack.html?utm_source=x", {}, None),
            ("sessionid cookie", "/slack.html", {"HTTP_COOKIE": "sessionid=opaque"}, None),
            ("authorization", "/slack.html", {"HTTP_AUTHORIZATION": "Bearer opaque"}, None),
            ("csrf header", "/slack.html", {"HTTP_X_CSRFTOKEN": "a" * 32}, None),
            ("unknown cookie", "/slack.html", {"HTTP_COOKIE": "other=opaque"}, None),
            ("logged in", "/slack.html", {}, logged_in),
        )
        for label, path, extra, client in cases:
            with self.subTest(label):
                response = self.get(path, client=client or Client(), **extra)
                self.assertNotIn("s-maxage", response.get("Cache-Control", ""))
                self.assertNotIn("stale-while-revalidate", response.get("Cache-Control", ""))

        dev = self.get("/slack.html", host="dev.datatalks.club")
        self.assertEqual(dev.status_code, 301)
        self.assertNotIn("s-maxage", dev.get("Cache-Control", ""))

    def test_credential_bearing_page_requests_never_get_the_long_window(self):
        user = get_user_model().objects.create_user(username="edge-reader", password=None)
        logged_in = Client()
        logged_in.force_login(user)
        for label, extra, client in (
            ("sessionid cookie", {"HTTP_COOKIE": "sessionid=opaque"}, None),
            ("authorization", {"HTTP_AUTHORIZATION": "Bearer opaque"}, None),
            ("csrf header", {"HTTP_X_CSRFTOKEN": "a" * 32}, None),
            ("logged in", {}, logged_in),
        ):
            with self.subTest(label):
                response = self.get("/courses", client=client or Client(), **extra)
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn("s-maxage", response["Cache-Control"])
        invite = self.get("/courses?ref=invite-code", client=Client())
        self.assertNotIn("s-maxage", invite.get("Cache-Control", ""))
        self.assertNotIn("stale-while-revalidate", invite.get("Cache-Control", ""))
