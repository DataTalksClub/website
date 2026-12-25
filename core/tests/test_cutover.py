from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import resolve

from core.middleware import apply_private_no_store
from core.page_cache import PAGE_TRANSITION_AT_ATTR, _response_from_entry
from courses.models import Cohort, Course, RegistrationCampaign
from website.cutover import ApexCutoverMiddleware, _enable_public_edge_cache, _public_success


@override_settings(
    ALLOWED_HOSTS=[
        "datatalks.club",
        "www.datatalks.club",
        "courses.datatalks.club",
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
        self.assertEqual(
            self.get("/courses", "dev.datatalks.club")["X-Robots-Tag"], "noindex, nofollow"
        )

    @override_settings(APEX_CUTOVER_ENABLED=False)
    def test_default_is_still_noindex_and_robots_disallow(self):
        self.assertEqual(self.get("/courses")["X-Robots-Tag"], "noindex, nofollow")
        self.assertContains(self.get("/robots.txt"), "Disallow: /")

    @override_settings(ENVIRONMENT="production")
    def test_robots_body_is_scoped_to_apex_and_dev_hosts(self):
        response = self.get("/robots.txt")
        self.assertContains(response, "Sitemap: https://datatalks.club/sitemap.xml")
        self.assertNotContains(response, "Disallow: /\n")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        dev = self.get("/robots.txt", "dev.datatalks.club")
        self.assertEqual(dev.content, b"User-agent: *\nAllow: /\n")
        self.assertEqual(dev["X-Robots-Tag"], "noindex, nofollow")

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

    def test_edge_refill_from_origin_cache_expires_at_the_coursework_transition(self):
        entry = {
            "body": b"<p>Late submissions are accepted until 11:59 UTC</p>",
            "status": 200,
            "content_type": "text/html",
            "transition_at": 1_000.0,
        }
        with patch("core.page_cache._clock", return_value=980.0):
            response = _response_from_entry(entry, "HIT")
        assert response is not None
        self.assertEqual(getattr(response, PAGE_TRANSITION_AT_ATTR), 1_000.0)
        request = RequestFactory().get("/courses", HTTP_HOST="datatalks.club", secure=True)
        with patch("website.cutover.time.time", return_value=992.0):
            _enable_public_edge_cache(request, response, "courses.views.course_list.course_list")
        self.assertIn("s-maxage=8", response["Cache-Control"])
        self.assertIn("stale-while-revalidate=0", response["Cache-Control"])
        self.assertIn("stale-if-error=0", response["Cache-Control"])
        with patch("core.page_cache._clock", return_value=1_000.0):
            self.assertIsNone(_response_from_entry(entry, "HIT"))

    def test_only_secure_apex_public_pages_opt_in_to_shared_cache(self):
        # Quiet pages keep the edge copy up to a day in total (intakes
        # 62054647, a76a3764); home and events carry live registration state
        # and keep the short window.
        for path, stale in (
            ("/", 300),
            ("/events", 300),
            ("/blog", 86100),
            ("/courses", 86100),
            ("/podcast", 86100),
            ("/wiki", 86100),
        ):
            expected_directives = (
                "public",
                "max-age=0",
                "s-maxage=300",
                f"stale-while-revalidate={stale}",
                "stale-if-error=86400",
            )
            for method in (self.client.get, self.client.head):
                with self.subTest(path=path, method=method.__name__):
                    response = method(path, HTTP_HOST="datatalks.club", secure=True)
                    self.assertEqual(response.status_code, 200)
                    directives = response["Cache-Control"].split(", ")
                    for directive in expected_directives:
                        self.assertIn(directive, directives)
                    self.assertIn("Authorization", response["Vary"])

        cohort = Cohort.objects.create(
            slug="test-zoomcamp-2026", title="Test Zoomcamp 2026", visible=True
        )
        RegistrationCampaign.objects.create(
            slug="test-campaign",
            title="Test Campaign",
            current_course=cohort,
        )

        for path, host in (
            ("/courses", "www.datatalks.club"),
            ("/courses", "dev.datatalks.club"),
            ("/courses?preview=opaque", "datatalks.club"),
            ("/courses?unknown=1", "datatalks.club"),
            ("/events?filter=past", "datatalks.club"),
            ("/accounts/login/", "datatalks.club"),
            ("/admin/login/", "datatalks.club"),
            ("/studio/", "datatalks.club"),
            ("/courses/register/test-campaign/", "datatalks.club"),
            ("/courses/register/test-campaign/providers/", "datatalks.club"),
            ("/missing", "datatalks.club"),
        ):
            with self.subTest(path=path, host=host):
                response = self.get(path, host)
                if path in {
                    "/accounts/login/",
                    "/courses/register/test-campaign/",
                    "/courses/register/test-campaign/providers/",
                }:
                    self.assertIn("no-store", response.get("Cache-Control", ""))
                cache_control = response.get("Cache-Control", "")
                self.assertNotIn("s-maxage", cache_control)
                self.assertNotIn("stale-while-revalidate", cache_control)
                self.assertNotIn("stale-if-error", cache_control)

        post_response = self.client.post("/courses", HTTP_HOST="datatalks.club", secure=True)
        post_cc = post_response.get("Cache-Control", "")
        self.assertNotIn("s-maxage", post_cc)
        self.assertNotIn("stale-while-revalidate", post_cc)
        self.assertNotIn("stale-if-error", post_cc)

    def test_authenticated_and_credential_bearing_requests_are_private(self):
        for header in (
            {"Authorization": "Bearer opaque"},
            {"X-Preview-Token": "opaque"},
            {"Cookie": "sessionid=opaque"},
            {"Cookie": "unknown=opaque"},
        ):
            with self.subTest(header=header):
                response = Client().get(
                    "/courses", HTTP_HOST="datatalks.club", secure=True, headers=header
                )
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn("s-maxage", response["Cache-Control"])
                self.assertNotIn("stale-while-revalidate", response["Cache-Control"])
                self.assertNotIn("stale-if-error", response["Cache-Control"])

        csrf_only = Client().get(
            "/courses",
            HTTP_HOST="datatalks.club",
            secure=True,
            headers={"Cookie": "csrftoken=" + ("a" * 32)},
        )
        self.assertNotIn("no-store", csrf_only["Cache-Control"])
        self.assertIn("s-maxage=300", csrf_only["Cache-Control"])

        user = get_user_model().objects.create_user(username="member", password=None)
        self.client.force_login(user)
        response = self.get("/courses")
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn("s-maxage", response["Cache-Control"])
        self.assertNotIn("stale-while-revalidate", response["Cache-Control"])
        self.assertNotIn("stale-if-error", response["Cache-Control"])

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
                self.assertNotIn("stale-while-revalidate", result.get("Cache-Control", ""))
                self.assertNotIn("stale-if-error", result.get("Cache-Control", ""))

        for cookie_name in ("opaque", "csrftoken"):
            with self.subTest(cookie_name=cookie_name):
                response = HttpResponse("")
                response.set_cookie(cookie_name, "value")
                result = ApexCutoverMiddleware(Mock(return_value=response))(request)
                self.assertNotIn("Cache-Control", result)

        private_response = HttpResponse(
            "",
            headers={
                "Cache-Control": (
                    "max-age=0, public, s-maxage=60, "
                    "stale-while-revalidate=300, stale-if-error=86400"
                )
            },
        )
        apply_private_no_store(private_response)
        self.assertEqual(private_response["Cache-Control"], "private, no-store, max-age=0")

    def test_course_family_and_cohort_opt_into_shared_cache_while_logged_in_stays_private(self):
        request = RequestFactory().get(
            "/courses/de-zoomcamp", HTTP_HOST="datatalks.club", secure=True
        )
        self.assertEqual(resolve(request.path_info).url_name, "course_family")
        response = ApexCutoverMiddleware(Mock(return_value=HttpResponse("")))(request)
        for directive in (
            "public",
            "max-age=0",
            "s-maxage=3600",
            "stale-while-revalidate=82800",
            "stale-if-error=86400",
        ):
            self.assertIn(directive, response["Cache-Control"].split(", "))

        course = Course.objects.create(slug="de-zoomcamp", title="DE Zoomcamp", visible=True)
        Cohort.objects.create(
            course=course,
            slug="de-zoomcamp-2026",
            identifier="2026",
            title="DE Zoomcamp 2026",
            visible=True,
        )
        cohort_path = "/courses/de-zoomcamp/2026"
        cohort = self.get(cohort_path)
        self.assertEqual(cohort.status_code, 200)
        for directive in (
            "public",
            "max-age=0",
            "s-maxage=300",
            "stale-while-revalidate=86100",
            "stale-if-error=86400",
        ):
            self.assertIn(directive, cohort["Cache-Control"].split(", "))
        self.assertFalse(cohort.cookies)

        # Authenticated/session requests stay private and uncached.
        session_req = self.client.get(
            cohort_path,
            HTTP_HOST="datatalks.club",
            secure=True,
            HTTP_COOKIE="sessionid=opaque",
        )
        self.assertIn("private", session_req["Cache-Control"])
        self.assertIn("no-store", session_req["Cache-Control"])

    def test_only_image_content_on_stable_image_view_opts_in(self):
        request = RequestFactory().get("/images/test.webp", HTTP_HOST="datatalks.club", secure=True)
        for content_type, expected in (("image/webp", True), ("text/html", False)):
            response = HttpResponse(b"", content_type=content_type)
            result = ApexCutoverMiddleware(Mock(return_value=response))(request)
            cache_control = result.get("Cache-Control", "")
            self.assertEqual("max-age=86400" in cache_control, expected)
            self.assertEqual("s-maxage=86400" in cache_control, expected)
            self.assertEqual("stale-while-revalidate=604800" in cache_control, expected)
            self.assertEqual("stale-if-error=86400" in cache_control, expected)
            self.assertNotIn("Cookie", result.get("Vary", ""))

    def test_root_favicon_assets_served_by_whitenoise_with_public_day_ttl(self):
        with override_settings(
            MIDDLEWARE=[
                "website.cutover.ApexCutoverMiddleware",
                "core.middleware.ResponsePolicyMiddleware",
                "whitenoise.middleware.WhiteNoiseMiddleware",
            ]
        ):
            for path, content_type_prefix in (
                ("/favicon.ico", "image/"),
                ("/favicon.svg", "image/"),
                ("/favicon-16x16.png", "image/png"),
                ("/favicon-32x32.png", "image/png"),
                ("/apple-touch-icon.png", "image/png"),
                ("/apple-touch-icon-precomposed.png", "image/png"),
                ("/icon-192.png", "image/png"),
                ("/icon-512.png", "image/png"),
                ("/site.webmanifest", "application/"),
            ):
                with self.subTest(path=path):
                    response = self.get(path)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response["Content-Type"].startswith(content_type_prefix))
                    cache_control = response.get("Cache-Control", "")
                    self.assertIn("public", cache_control)
                    self.assertIn("max-age=86400", cache_control)

    def test_immutable_image_keeps_its_long_edge_ttl(self):
        """A digest-named image (social card) is cached a year at the edge too."""
        request = RequestFactory().get(
            "/social/home/0123456789abcdef0123.png", HTTP_HOST="datatalks.club", secure=True
        )
        response = HttpResponse(b"", content_type="image/png")
        response["Cache-Control"] = "public, max-age=31536000, immutable"
        result = ApexCutoverMiddleware(Mock(return_value=response))(request)
        self.assertEqual(result["Cache-Control"], "public, max-age=31536000, immutable")

    def test_podcast_episode_and_transcript_omit_must_revalidate_and_stay_private_when_logged_in(
        self,
    ):
        episode_path = "/podcast/s24/e06-how-to-build-ai-that-actually-ships-in-production"
        user_model = get_user_model()
        user, _ = user_model.objects.get_or_create(username="podcast-viewer")
        authed_client = Client()
        authed_client.force_login(user)

        for path in (episode_path, f"{episode_path}/transcript"):
            with self.subTest(path=path):
                anon = Client().get(path, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(anon.status_code, 200)
                directives = [d.strip() for d in anon["Cache-Control"].split(",")]
                self.assertNotIn("must-revalidate", directives)
                for directive in (
                    "max-age=0",
                    "public",
                    "s-maxage=3600",
                    "stale-while-revalidate=82800",
                    "stale-if-error=86400",
                ):
                    self.assertIn(directive, directives)

                session_req = Client().get(
                    path,
                    HTTP_HOST="datatalks.club",
                    secure=True,
                    HTTP_COOKIE="sessionid=opaque",
                )
                self.assertEqual(session_req.status_code, 200)
                self.assertEqual(session_req["Cache-Control"], "private, no-store, max-age=0")

                authed = authed_client.get(path, HTTP_HOST="datatalks.club", secure=True)
                self.assertEqual(authed.status_code, 200)
                self.assertEqual(authed["Cache-Control"], "private, no-store, max-age=0")

    @override_settings(ANONYMOUS_PAGE_CACHE_ENABLED=True)
    def test_cached_public_page_is_indexable_on_apex_only(self):
        """A page-cache hit skips URL resolution; the apex exception must still apply."""
        from core import page_cache

        page_cache.reset_page_cache_state()
        self.addCleanup(page_cache.reset_page_cache_state)
        cold = self.get("/")
        self.assertEqual(cold.status_code, 200)
        self.assertIn("s-maxage=300", cold["Cache-Control"])
        self.assertIn("stale-while-revalidate=300", cold["Cache-Control"])
        self.assertIn("stale-if-error=86400", cold["Cache-Control"])
        self.assertNotIn("X-Page-Cache", cold)
        real = page_cache.cached_response_for_candidates
        hits = []

        def recording(*args, **kwargs):
            response = real(*args, **kwargs)
            hits.append(response is not None)
            return response

        with patch.object(page_cache, "cached_response_for_candidates", recording):
            apex = self.get("/")
            dev = self.get("/", "dev.datatalks.club")
        self.assertEqual(hits, [True, True])
        self.assertEqual(apex.status_code, 200)
        self.assertNotIn("X-Robots-Tag", apex)
        self.assertEqual(apex["Cache-Control"], cold["Cache-Control"])
        self.assertEqual(dev["X-Robots-Tag"], "noindex, nofollow")
        self.assertNotIn("s-maxage", dev.get("Cache-Control", ""))
        self.assertNotIn("stale-while-revalidate", dev.get("Cache-Control", ""))
        self.assertNotIn("stale-if-error", dev.get("Cache-Control", ""))

    def test_3xx_redirects_omit_x_robots_tag_on_production_hosts(self):
        course = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp", visible=True)
        Cohort.objects.create(
            course=course, slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026", visible=True
        )
        for path in ("/slack.html", "/podwiki/guides/machine-learning-zoomcamp/"):
            with self.subTest(host="datatalks.club", path=path):
                response = self.get(path, "datatalks.club")
                self.assertEqual(response.status_code, 301)
                self.assertNotIn("X-Robots-Tag", response)

        for path in ("/ml-zoomcamp-2026/", "/register/ml-zoomcamp/"):
            with self.subTest(host="courses.datatalks.club", path=path):
                response = self.get(path, "courses.datatalks.club")
                self.assertEqual(response.status_code, 301)
                self.assertNotIn("X-Robots-Tag", response)

        www_redirect = self.get("/courses?source=archive", "www.datatalks.club")
        self.assertEqual(www_redirect.status_code, 301)
        self.assertNotIn("X-Robots-Tag", www_redirect)
        www_method = self.client.post(
            "/courses", {"value": "opaque"}, HTTP_HOST="www.datatalks.club"
        )
        self.assertEqual(www_method.status_code, 405)
        self.assertEqual(www_method["X-Robots-Tag"], "noindex, nofollow")
        www_sensitive = self.get("/courses?token=opaque", "www.datatalks.club")
        self.assertEqual(www_sensitive.status_code, 400)
        self.assertEqual(www_sensitive["X-Robots-Tag"], "noindex, nofollow")

        for status in (301, 302, 307, 308):
            for host in ("datatalks.club", "courses.datatalks.club"):
                with self.subTest(host=host, status=status):
                    request = RequestFactory().get("/old", HTTP_HOST=host, secure=True)
                    downstream = HttpResponse("", status=status)
                    downstream["Location"] = "https://datatalks.club/new"
                    downstream["X-Robots-Tag"] = "noindex, nofollow"
                    result = ApexCutoverMiddleware(Mock(return_value=downstream))(request)
                    self.assertNotIn("X-Robots-Tag", result)

        dev_redirect = self.get("/slack.html", "dev.datatalks.club")
        self.assertEqual(dev_redirect.status_code, 301)
        self.assertEqual(dev_redirect["X-Robots-Tag"], "noindex, nofollow")

    @override_settings(
        CMP_BASE_URL="https://courses.datatalks.club",
        ACCOUNT_CANONICAL_ORIGIN="https://datatalks.club",
    )
    def test_17_courses_host_cohort_roots_redirect_to_family_pages_without_noindex(self):
        courses = {
            "de-zoomcamp": ("2024", "2025", "2026"),
            "ml-zoomcamp": ("2024", "2025", "2026"),
            "mlops-zoomcamp": ("2024", "2025"),
            "llm-zoomcamp": ("2024", "2025", "2026"),
            "ai-dev-tools-zoomcamp": ("2025", "2026"),
            "sma-zoomcamp": ("2024", "2025", "2026"),
            "production-ai-agents-generative-media": ("2026",),
        }
        for family_slug, years in courses.items():
            family = Course.objects.create(slug=family_slug, title=family_slug, visible=True)
            for year in years:
                cohort_slug = f"{family_slug}-{year}"
                Cohort.objects.create(
                    course=family,
                    slug=cohort_slug,
                    identifier=year,
                    year=int(year),
                    title=cohort_slug,
                    visible=True,
                )

        cases = (
            ("/de-zoomcamp-2026/", "https://datatalks.club/courses/de-zoomcamp"),
            ("/de-zoomcamp-2025/", "https://datatalks.club/courses/de-zoomcamp"),
            ("/de-zoomcamp-2024/", "https://datatalks.club/courses/de-zoomcamp"),
            ("/ml-zoomcamp-2026/", "https://datatalks.club/courses/ml-zoomcamp"),
            ("/ml-zoomcamp-2025/", "https://datatalks.club/courses/ml-zoomcamp"),
            ("/ml-zoomcamp-2024/", "https://datatalks.club/courses/ml-zoomcamp"),
            ("/mlops-zoomcamp-2025/", "https://datatalks.club/courses/mlops-zoomcamp"),
            ("/mlops-zoomcamp-2024/", "https://datatalks.club/courses/mlops-zoomcamp"),
            ("/llm-zoomcamp-2026/", "https://datatalks.club/courses/llm-zoomcamp"),
            ("/llm-zoomcamp-2025/", "https://datatalks.club/courses/llm-zoomcamp"),
            ("/llm-zoomcamp-2024/", "https://datatalks.club/courses/llm-zoomcamp"),
            ("/ai-dev-tools-2026/", "https://datatalks.club/courses/ai-dev-tools-zoomcamp"),
            ("/ai-dev-tools-2025/", "https://datatalks.club/courses/ai-dev-tools-zoomcamp"),
            ("/sma-zoomcamp-2026/", "https://datatalks.club/courses/sma-zoomcamp"),
            ("/sma-zoomcamp-2025/", "https://datatalks.club/courses/sma-zoomcamp"),
            ("/sma-zoomcamp-2024/", "https://datatalks.club/courses/sma-zoomcamp"),
            (
                "/production-ai-agents-generative-media/",
                "https://datatalks.club/courses/production-ai-agents-generative-media",
            ),
        )
        for path, expected_location in cases:
            with self.subTest(path=path):
                response = self.get(path, "courses.datatalks.club")
                self.assertEqual(response.status_code, 301)
                self.assertEqual(response["Location"], expected_location)
                self.assertNotIn("X-Robots-Tag", response)

    def test_404_and_cohort_pages_keep_noindex_on_apex(self):
        course = Course.objects.create(slug="ml-zoomcamp", title="ML Zoomcamp", visible=True)
        Cohort.objects.create(
            course=course, slug="ml-zoomcamp-2026", title="ML Zoomcamp 2026", visible=True
        )
        apex_404 = self.get("/missing-page", "datatalks.club")
        self.assertEqual(apex_404.status_code, 404)
        self.assertEqual(apex_404["X-Robots-Tag"], "noindex, nofollow")

        courses_404 = self.get("/no-such-course", "courses.datatalks.club")
        self.assertEqual(courses_404.status_code, 404)
        self.assertEqual(courses_404["X-Robots-Tag"], "noindex, nofollow")

        cohort_page = self.get("/courses/ml-zoomcamp/2026", "datatalks.club")
        self.assertEqual(cohort_page.status_code, 200)
        # Edge-cached, still noindex (intake 2e866577).
        self.assertEqual(cohort_page["X-Robots-Tag"], "noindex, follow")
        self.assertIn("s-maxage=300", cohort_page["Cache-Control"])
        self.assertFalse(cohort_page.cookies)

    def test_5xx_responses_omit_x_robots_tag_on_production_hosts(self):
        for status in (500, 502, 503, 504):
            for host in ("datatalks.club", "courses.datatalks.club"):
                with self.subTest(host=host, status=status):
                    request = RequestFactory().get(
                        "/academy/ai-engineering/overview.pdf", HTTP_HOST=host, secure=True
                    )
                    downstream = HttpResponse("Server Error", status=status)
                    downstream["X-Robots-Tag"] = "noindex, nofollow"
                    result = ApexCutoverMiddleware(Mock(return_value=downstream))(request)
                    self.assertEqual(result.status_code, status)
                    self.assertNotIn("X-Robots-Tag", result)

        dev_request = RequestFactory().get(
            "/academy/ai-engineering/overview.pdf", HTTP_HOST="dev.datatalks.club", secure=True
        )
        dev_downstream = HttpResponse("Server Error", status=500)
        dev_downstream["X-Robots-Tag"] = "noindex, nofollow"
        dev_result = ApexCutoverMiddleware(Mock(return_value=dev_downstream))(dev_request)
        self.assertEqual(dev_result.status_code, 500)
        self.assertEqual(dev_result["X-Robots-Tag"], "noindex, nofollow")

    @override_settings(
        ALLOWED_HOSTS=[
            "datatalks.club",
            "www.datatalks.club",
            "courses.datatalks.club",
            "dev.datatalks.club",
            "dev.courses.datatalks.club",
        ]
    )
    def test_d7_login_and_staging_hosts_send_noindex_header(self):
        course = Course.objects.create(slug="de-zoomcamp", title="DE Zoomcamp", visible=True)
        Cohort.objects.create(
            course=course, slug="de-zoomcamp-2026", title="DE Zoomcamp 2026", visible=True
        )
        cases = (
            ("datatalks.club", "/accounts/login/"),
            ("courses.datatalks.club", "/accounts/login/"),
            ("dev.datatalks.club", "/"),
            ("dev.datatalks.club", "/courses"),
            ("dev.courses.datatalks.club", "/register/de-zoomcamp/"),
            ("dev.courses.datatalks.club", "/de-zoomcamp-2026/"),
        )
        for host, path in cases:
            with self.subTest(host=host, path=path):
                response = self.get(path, host)
                self.assertEqual(response["X-Robots-Tag"], "noindex, nofollow")

    def test_event_detail_is_edge_cacheable_with_lazy_csrf_and_registration_still_works(self):
        from datetime import timedelta

        from django.contrib.auth import get_user_model
        from django.test import Client
        from django.utils import timezone

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        now = timezone.now()
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Edge Cache Event",
            starts_at=now + timedelta(days=5),
            ends_at=now + timedelta(days=5, hours=1),
            status="upcoming",
        )
        event_path = f"/events/{event.public_id}/{event.slug}"

        # Clean anonymous GET: edge-cacheable, no no-store, no csrftoken cookie.
        anon = self.get(event_path)
        self.assertEqual(anon.status_code, 200)
        self.assertFalse(anon.cookies)
        self.assertNotIn("Set-Cookie", anon.headers)
        directives = anon["Cache-Control"].split(", ")
        for expected in (
            "public",
            "max-age=0",
            "s-maxage=300",
            "stale-while-revalidate=300",
            "stale-if-error=86400",
        ):
            self.assertIn(expected, directives)
        self.assertNotIn("no-store", directives)
        self.assertNotIn("private", directives)
        self.assertIn(f"/events/{event.public_id}/sign-in-dialog", anon.content.decode("utf-8"))

        # Lazy sign-in dialog endpoint is private/no-store and sets csrftoken.
        dialog = self.get(f"/events/{event.public_id}/sign-in-dialog")
        self.assertEqual(dialog.status_code, 200)
        self.assertIn("no-store", dialog["Cache-Control"])
        self.assertIn("private", dialog["Cache-Control"])
        self.assertIn("csrftoken", dialog.cookies)
        self.assertIn('name="csrfmiddlewaretoken"', dialog.content.decode("utf-8"))

        # Anonymous registration POST succeeds without a CSRF token.
        csrf_client = Client(enforce_csrf_checks=True)
        anon_post = csrf_client.post(
            f"{event_path}/register",
            data={"email": "anon-event@example.com", "newsletter_consent": "on"},
            HTTP_HOST="datatalks.club",
            secure=True,
        )
        self.assertEqual(anon_post.status_code, 302)

        # Authenticated GET stays private/no-store; authenticated POST still requires CSRF.
        user = get_user_model().objects.create_user(
            username="event-member", email="event-member@example.com", password="pass"
        )
        csrf_client.force_login(user)
        authed_get = csrf_client.get(event_path, HTTP_HOST="datatalks.club", secure=True)
        self.assertEqual(authed_get.status_code, 200)
        self.assertIn("private", authed_get["Cache-Control"])
        self.assertIn("no-store", authed_get["Cache-Control"])

        authed_no_csrf = csrf_client.post(
            f"{event_path}/register",
            data={"newsletter_consent": "on"},
            HTTP_HOST="datatalks.club",
            HTTP_REFERER=f"https://datatalks.club{event_path}",
            secure=True,
        )
        self.assertEqual(authed_no_csrf.status_code, 403)

        authed_with_csrf = csrf_client.post(
            f"{event_path}/register",
            data={
                "newsletter_consent": "on",
                "csrfmiddlewaretoken": authed_get.cookies["csrftoken"].value,
            },
            HTTP_HOST="datatalks.club",
            HTTP_REFERER=f"https://datatalks.club{event_path}",
            secure=True,
        )
        self.assertEqual(authed_with_csrf.status_code, 302)

    def test_upcoming_event_registration_count_endpoint_is_shareable_and_fresh_within_60s(self):
        from datetime import timedelta

        from community_base.events.models import EventRegistration
        from django.utils import timezone

        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

        now = timezone.now()
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            description=TEST_EVENT_DESCRIPTION,
            event_type="webinar",
            speakers=[("synthetic-speaker", "Synthetic Speaker")],
            title="Fresh Count Event",
            starts_at=now + timedelta(days=3),
            ends_at=now + timedelta(days=3, hours=1),
            status="upcoming",
        )
        event_path = f"/events/{event.public_id}/{event.slug}"
        count_path = f"/events/{event.public_id}/registration-count"

        html_response = self.get(event_path)
        self.assertEqual(html_response.status_code, 200)
        body = html_response.content.decode("utf-8")
        self.assertIn(f'data-registration-count-url="{count_path}"', body)
        self.assertNotIn("0 registered", body)

        before = self.get(count_path)
        self.assertEqual(before.status_code, 200)
        self.assertFalse(before.cookies)
        self.assertNotIn("Set-Cookie", before.headers)
        self.assertEqual(before.json(), {"registration_count": 0})
        directives = {part.strip() for part in before["Cache-Control"].split(",")}
        for expected in (
            "public",
            "max-age=0",
            "s-maxage=30",
            "stale-while-revalidate=15",
            "stale-if-error=300",
        ):
            self.assertIn(expected, directives)
        self.assertNotIn("no-store", directives)
        self.assertNotIn("private", directives)

        EventRegistration.objects.create(
            event=event,
            original_email="fresh@example.com",
            normalized_email="fresh@example.com",
            status=EventRegistration.Status.CONFIRMED,
        )
        after = self.get(count_path)
        self.assertEqual(after.status_code, 200)
        self.assertEqual(after.json(), {"registration_count": 1})

        self.assertEqual(
            self.client.post(count_path, HTTP_HOST="datatalks.club", secure=True).status_code,
            405,
        )
        self.assertEqual(self.get("/events/999999999/registration-count").status_code, 404)
