"""Edge retention for quiet public pages and permanent redirects (intakes 62054647, a76a3764)."""

from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import resolve

from core.cache_policy import ROUTE_CACHE_CLASSES, SHAREABLE_CACHE_CLASSES
from core.page_cache import QUIET_RESPONSE_ATTR
from deploy.edge_refresh import HTML_DOCUMENT_PATHS
from website import cutover

DAY = 86400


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
        # CloudFront caps every object at the cache policy's max TTL (86400 s,
        # aws-infra main/edge-live/website-cache.tf); s-maxage plus the stale
        # window must never ask for more.
        for view in cutover._QUIET_EDGE_VIEWS:
            cache_class = ROUTE_CACHE_CLASSES.get(view)
            with self.subTest(view=view):
                self.assertIn(cache_class, SHAREABLE_CACHE_CLASSES)
                if cache_class in cutover._EDGE_TTL_BY_CLASS:
                    self.assertLessEqual(cutover._EDGE_TTL_BY_CLASS[cache_class], 3600)
        self.assertEqual(cutover._EDGE_RETENTION_SECONDS, DAY)

    def test_time_critical_views_keep_the_short_window(self):
        for view in (
            "core.views.home",
            "content.public_views.events",
            "content.public_views.event_detail",
            "content.public_views.event_detail_without_slug",
            "content.public_views.event_registration_count",
        ):
            with self.subTest(view=view):
                self.assertNotIn(view, cutover._QUIET_EDGE_VIEWS)

    def _edge_headers(self, path, response=None, *, view_override=None):
        request = RequestFactory().get(path, HTTP_HOST="datatalks.club", secure=True)
        if view_override:
            request.cache_view_override = view_override  # type: ignore[attr-defined]
        result = cutover.ApexCutoverMiddleware(Mock(return_value=response or HttpResponse("")))(
            request
        )
        return _directives(result)

    def test_each_public_page_family_gets_its_edge_window(self):
        # (path, s-maxage, stale-while-revalidate): content-synced editorial
        # families get 1h fresh TTL at every POP, with a day of total retention
        # for the quiet long tail a crawler walks.
        families = (
            ("/blog/some-article.html", 3600, DAY - 3600),
            ("/books/some-book.html", 3600, DAY - 3600),
            ("/podcast/s01/e01-some-episode", 3600, DAY - 3600),
            ("/academy/some-page/", 3600, DAY - 3600),
            ("/wiki/some-topic", 3600, DAY - 3600),
            ("/docs/some-page/", 3600, DAY - 3600),
            ("/people/some-person.html", 3600, DAY - 3600),
            ("/resources", 3600, DAY - 3600),
            ("/resources/data-engineering-roadmap-tracker", 3600, DAY - 3600),
            ("/events/past", 300, DAY - 300),
            ("/books", 300, DAY - 300),
            ("/courses", 300, DAY - 300),
            ("/courses/some-course", 3600, DAY - 3600),
            ("/courses/some-course/2026", 300, DAY - 300),
            ("/courses/some-course/01-intro/01-lesson", 3600, DAY - 3600),
            ("/courses/some-course/01-intro/homework", 3600, DAY - 3600),
            ("/", 300, 300),
            ("/events", 300, 300),
            ("/events/1/upcoming-talk", 300, 300),
        )
        for path, s_maxage, swr in families:
            with self.subTest(path=path):
                directives = self._edge_headers(path)
                self.assertIn("public", directives)
                self.assertIn(f"s-maxage={s_maxage}", directives)
                self.assertIn(f"stale-while-revalidate={swr}", directives)
                self.assertIn("stale-if-error=86400", directives)
                self.assertLessEqual(s_maxage + swr, DAY)

    def test_editorial_pdf_gets_public_edge_window(self):
        response = HttpResponse(b"%PDF-1.4", content_type="application/pdf")
        response["Cache-Control"] = "public, max-age=300"
        directives = self._edge_headers("/academy/ai-engineering/overview.pdf", response)
        for directive in (
            "public",
            "max-age=300",
            "s-maxage=3600",
            f"stale-while-revalidate={DAY - 3600}",
            "stale-if-error=86400",
        ):
            self.assertIn(directive, directives)

    def test_shared_module_override_gets_editorial_edge_window(self):
        directives = self._edge_headers(
            "/courses/some-course/01-intro",
            view_override="courses.views.shared_course.shared_module_view",
        )
        for directive in (
            "public",
            "max-age=0",
            "s-maxage=3600",
            f"stale-while-revalidate={DAY - 3600}",
            "stale-if-error=86400",
        ):
            self.assertIn(directive, directives)

    def test_every_day_retained_family_is_under_a_targeted_purge_path(self):
        # A page kept at the edge for a day must still show a change after its
        # targeted purge: every family that gets the day window resolves to a
        # quiet view and sits under one of edge_refresh's HTML_DOCUMENT_PATHS.
        def purged(path):
            return any(
                path.startswith(entry[:-1]) if entry.endswith("*") else path == entry
                for entry in HTML_DOCUMENT_PATHS
            )

        for path in (
            "/blog/some-article.html",
            "/books/some-book.html",
            "/podcast/s01/e01-some-episode",
            "/academy/some-page/",
            "/academy/ai-engineering/overview.pdf",
            "/wiki/some-topic",
            "/docs/some-page/",
            "/people/some-person.html",
            "/resources",
            "/resources/data-engineering-roadmap-tracker",
            "/events/past",
            "/events/1/past-talk",
            "/books",
            "/courses",
            "/courses/some-course",
        ):
            with self.subTest(path=path):
                self.assertTrue(purged(path), f"{path} has no targeted purge path")
        for path in ("/people/some-person.html", "/books", "/courses"):
            with self.subTest(view_of=path):
                self.assertIn(resolve(path)._func_path, cutover._QUIET_EDGE_VIEWS)

    def test_a_response_marked_quiet_gets_the_day_window(self):
        response = HttpResponse("")
        setattr(response, QUIET_RESPONSE_ATTR, True)
        directives = self._edge_headers("/events/1/past-talk", response)
        self.assertIn("s-maxage=300", directives)
        self.assertIn(f"stale-while-revalidate={DAY - 300}", directives)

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
                    "stale-while-revalidate=85800",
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


@override_settings(
    ALLOWED_HOSTS=["datatalks.club"],
    NOINDEX=True,
    APEX_CUTOVER_ENABLED=True,
    ANONYMOUS_PAGE_CACHE_ENABLED=True,
)
class EventPageRetentionTests(TestCase):
    """A past event page is quiet at the edge; an upcoming one keeps the short window."""

    def setUp(self):
        from core.page_cache import reset_page_cache_state

        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)

    def _swr(self, event):
        from events.identity import canonical_detail_path

        path = canonical_detail_path(event)
        responses = [Client().get(path, HTTP_HOST="datatalks.club", secure=True) for _ in range(2)]
        for response in responses:
            self.assertEqual(response.status_code, 200)
        # The second request is served from the page cache and keeps the mark.
        self.assertEqual(responses[1].get("X-Page-Cache"), "HIT")
        return [
            next(d for d in _directives(r) if d.startswith("stale-while-revalidate="))
            for r in responses
        ]

    def test_past_and_upcoming_event_pages(self):
        from events.tests.cohort_fixtures import make_event

        past = make_event("A finished synthetic talk", days=-30)
        upcoming = make_event("A synthetic talk ahead", days=30)
        self.assertEqual(self._swr(past), [f"stale-while-revalidate={DAY - 300}"] * 2)
        self.assertEqual(self._swr(upcoming), ["stale-while-revalidate=300"] * 2)
