from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import resolve

from website.cutover import ApexCutoverMiddleware, _public_success


@override_settings(
    ALLOWED_HOSTS=[
        "datatalks.club",
        "www.datatalks.club",
        "prod.datatalks.club",
        "dev.datatalks.club",
    ],
    NOINDEX=True,
    APEX_CUTOVER_ENABLED=True,
)
class ApexCutoverTests(TestCase):
    def get(self, path, host="datatalks.club"):
        return self.client.get(path, HTTP_HOST=host, secure=True)

    def test_only_apex_public_success_can_be_indexed(self):
        response = self.get("/courses")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Robots-Tag", response)
        for host in ("prod.datatalks.club", "dev.datatalks.club"):
            self.assertEqual(self.get("/courses", host)["X-Robots-Tag"], "noindex, nofollow")

    @override_settings(APEX_CUTOVER_ENABLED=False)
    def test_default_is_still_noindex_and_robots_disallow(self):
        self.assertEqual(self.get("/courses")["X-Robots-Tag"], "noindex, nofollow")
        self.assertContains(self.get("/robots.txt"), "Disallow: /")

    def test_robots_body_changes_on_apex_only_and_retains_security(self):
        response = self.get("/robots.txt")
        self.assertContains(response, "Sitemap: https://datatalks.club/sitemap.xml")
        self.assertNotContains(response, "Disallow: /\n")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertContains(self.get("/robots.txt", "prod.datatalks.club"), "Disallow: /")

    def test_private_errors_and_sensitive_query_keep_noindex(self):
        for path in ("/accounts/login/", "/missing-page", "/courses?token=opaque"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path)["X-Robots-Tag"], "noindex, nofollow")

    @override_settings(APEX_CUTOVER_ENABLED=False)
    def test_www_redirect_is_ready_before_indexing_switch(self):
        response = self.get("/courses?source=archive", "www.datatalks.club")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], "https://datatalks.club/courses?source=archive")

    def test_www_never_replays_bodies_or_reflects_sensitive_query(self):
        response = self.client.post("/courses", {"value": "opaque"}, HTTP_HOST="www.datatalks.club")
        self.assertEqual(response.status_code, 405)
        self.assertNotIn("Location", response)
        response = self.get("/courses?token=opaque", "www.datatalks.club")
        self.assertEqual(response.status_code, 400)
        self.assertNotIn("Location", response)

    def test_untrusted_host_cannot_activate_switch(self):
        self.assertEqual(self.get("/courses", "untrusted.invalid").status_code, 400)

    @override_settings(SECURE_HSTS_SECONDS=31536000)
    def test_www_preserves_security_and_never_calls_unsafe_view(self):
        downstream = Mock()
        middleware = ApexCutoverMiddleware(downstream)
        request = RequestFactory().post("/courses", HTTP_HOST="www.datatalks.club", secure=True)
        response = middleware(request)
        downstream.assert_not_called()
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertIn("max-age=31536000", response["Strict-Transport-Security"])

    def test_private_or_cookie_response_never_becomes_indexable(self):
        request = RequestFactory().get("/courses", HTTP_HOST="datatalks.club")
        request.resolver_match = resolve("/courses")
        for directive in ("private", "no-store"):
            response = HttpResponse("", headers={"Cache-Control": directive})
            self.assertFalse(_public_success(request, response))
        response = HttpResponse("", headers={"Cache-Control": "public, max-age=0"})
        response.set_cookie("sessionid", "opaque")
        self.assertFalse(_public_success(request, response))

    def test_only_secure_apex_public_pages_opt_in_to_shared_cache(self):
        for method in (self.client.get, self.client.head):
            response = method("/courses", HTTP_HOST="datatalks.club", secure=True)
            self.assertEqual(response.status_code, 200)
            for directive in ("public", "max-age=0", "s-maxage=60"):
                self.assertIn(directive, response["Cache-Control"].split(", "))
            self.assertIn("Authorization", response["Vary"])

        for path, host in (
            ("/courses", "www.datatalks.club"),
            ("/courses", "prod.datatalks.club"),
            ("/courses", "dev.datatalks.club"),
            ("/courses?preview=opaque", "datatalks.club"),
            ("/courses?unknown=1", "datatalks.club"),
            ("/events?filter=past", "datatalks.club"),
            ("/accounts/login/", "datatalks.club"),
            ("/missing", "datatalks.club"),
        ):
            with self.subTest(path=path, host=host):
                self.assertNotIn("s-maxage=60", self.get(path, host).get("Cache-Control", ""))

    def test_authenticated_and_credential_bearing_requests_are_private(self):
        for header in (
            {"Authorization": "Bearer opaque"},
            {"X-Preview-Token": "opaque"},
            {"Cookie": "sessionid=opaque"},
            {"Cookie": "csrftoken=opaque"},
            {"Cookie": "unknown=opaque"},
        ):
            with self.subTest(header=header):
                response = Client().get(
                    "/courses", HTTP_HOST="datatalks.club", secure=True, headers=header
                )
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn("s-maxage", response["Cache-Control"])

        user = get_user_model().objects.create_user(username="member", password=None)
        self.client.force_login(user)
        response = self.get("/courses")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn("s-maxage", response["Cache-Control"])

    def test_vetoes_on_final_response_are_respected(self):
        request = RequestFactory().get("/courses", HTTP_HOST="datatalks.club", secure=True)
        for headers in (
            {"Cache-Control": "private, max-age=30"},
            {"Cache-Control": "no-store"},
            {"Cache-Control": "no-cache"},
            {"Cache-Control": "s-maxage=0"},
            {"Set-Cookie": "opaque=value; Secure"},
            {"Vary": "*"},
            {"Vary": "Accept-Language"},
            {"Content-Type": "application/json"},
        ):
            with self.subTest(headers=headers):
                response = HttpResponse("", headers=headers)
                result = ApexCutoverMiddleware(Mock(return_value=response))(request)
                self.assertEqual(result.get("Cache-Control"), headers.get("Cache-Control"))

        response = HttpResponse("")
        response.set_cookie("opaque", "value")
        result = ApexCutoverMiddleware(Mock(return_value=response))(request)
        self.assertNotIn("Cache-Control", result)

    def test_mixed_family_and_cohort_route_stays_outside_shared_cache(self):
        request = RequestFactory().get(
            "/courses/data-engineering-zoomcamp", HTTP_HOST="datatalks.club", secure=True
        )
        self.assertEqual(resolve(request.path_info).url_name, "course_family")
        response = ApexCutoverMiddleware(Mock(return_value=HttpResponse("")))(request)
        self.assertNotIn("Cache-Control", response)

    def test_only_image_content_on_stable_image_view_opts_in(self):
        request = RequestFactory().get("/images/test.webp", HTTP_HOST="datatalks.club", secure=True)
        for content_type, expected in (("image/webp", True), ("text/html", False)):
            response = HttpResponse(b"", content_type=content_type)
            result = ApexCutoverMiddleware(Mock(return_value=response))(request)
            self.assertEqual("s-maxage=60" in result.get("Cache-Control", ""), expected)

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_cached_public_page_is_indexable_on_apex_only(self):
        """A page-cache hit skips URL resolution; the apex exception must still apply."""
        from core import page_cache

        page_cache.reset_page_cache_state()
        self.addCleanup(page_cache.reset_page_cache_state)
        cold = self.get("/")
        self.assertEqual(cold.status_code, 200)
        self.assertIn("s-maxage=60", cold["Cache-Control"])
        self.assertNotIn("X-Page-Cache", cold)
        real = page_cache.cached_response
        hits = []

        def recording(key):
            response = real(key)
            hits.append(response is not None)
            return response

        with patch.object(page_cache, "cached_response", recording):
            apex = self.get("/")
            prod = self.get("/", "prod.datatalks.club")
        self.assertEqual(hits, [True, True])
        self.assertEqual(apex.status_code, 200)
        self.assertNotIn("X-Robots-Tag", apex)
        self.assertEqual(apex["Cache-Control"], cold["Cache-Control"])
        self.assertEqual(prod["X-Robots-Tag"], "noindex, nofollow")
        self.assertNotIn("s-maxage", prod.get("Cache-Control", ""))
