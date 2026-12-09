"""Cheap answers for crawlers: robots.txt caching and rules, 304 revalidation (intake a76a3764)."""

from django.test import Client, TestCase, override_settings
from django.utils.http import http_date

from core.page_cache import reset_page_cache_state
from core.views import DOTBOT_CRAWL_DELAY_SECONDS, PRODUCTION_ROBOTS_BODY, ROBOTS_CACHE_CONTROL


def _groups(body: str) -> dict[str, list[tuple[str, str]]]:
    groups: dict[str, list[tuple[str, str]]] = {}
    current: list[tuple[str, str]] | None = None
    for line in body.splitlines():
        field, _, value = line.partition(": ")
        if field == "User-agent":
            current = groups.setdefault(value, [])
        elif field in {"Disallow", "Crawl-delay"} and current is not None:
            current.append((field, value))
    return groups


@override_settings(ALLOWED_HOSTS=["datatalks.club"], APEX_CUTOVER_ENABLED=True)
class RobotsTests(TestCase):
    def test_robots_is_cacheable_and_paces_dotbot(self):
        # Production runs with NOINDEX on and the apex swaps in the production
        # body (website.cutover); both shapes must carry the cacheable header.
        for noindex in (True, False):
            for method in ("get", "head"):
                with (
                    self.subTest(noindex=noindex, method=method),
                    override_settings(NOINDEX=noindex),
                ):
                    response = getattr(Client(), method)(
                        "/robots.txt", HTTP_HOST="datatalks.club", secure=True
                    )
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response["Cache-Control"], ROBOTS_CACHE_CONTROL)
                    self.assertFalse(response.cookies)
                    if method == "get":
                        self.assertEqual(response.content.decode(), PRODUCTION_ROBOTS_BODY)
        self.assertIn("public", ROBOTS_CACHE_CONTROL)
        self.assertIn("s-maxage=3600", ROBOTS_CACHE_CONTROL)
        groups = _groups(PRODUCTION_ROBOTS_BODY)
        self.assertEqual(set(groups), {"*", "dotbot"})
        # DotBot obeys only its own group, so it keeps every shared rule.
        self.assertLessEqual(set(groups["*"]), set(groups["dotbot"]))
        self.assertIn(("Crawl-delay", str(DOTBOT_CRAWL_DELAY_SECONDS)), groups["dotbot"])
        self.assertIn(("Disallow", "/courses/*.html"), groups["dotbot"])
        self.assertNotIn(("Disallow", "/courses/*.html"), groups["*"])


@override_settings(
    ALLOWED_HOSTS=["datatalks.club"],
    NOINDEX=False,
    APEX_CUTOVER_ENABLED=True,
    ANONYMOUS_PAGE_CACHE_ENABLED=True,
)
class ConditionalPublicHtmlTests(TestCase):
    def setUp(self):
        reset_page_cache_state()
        self.addCleanup(reset_page_cache_state)

    def get(self, path, **extra):
        return Client().get(path, HTTP_HOST="datatalks.club", secure=True, **extra)

    def test_matching_if_none_match_answers_304(self):
        first = self.get("/sponsors")
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]
        self.assertTrue(etag.startswith('"'))
        hit = self.get("/sponsors", HTTP_IF_NONE_MATCH=etag)
        self.assertEqual(hit.status_code, 304)
        self.assertEqual(hit.content, b"")
        self.assertEqual(hit["ETag"], etag)
        self.assertIn("s-maxage=", hit["Cache-Control"])
        changed = self.get("/sponsors", HTTP_IF_NONE_MATCH='"some-other-version"')
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.content, first.content)

    def test_if_modified_since_answers_304_until_the_page_is_re_rendered(self):
        first = self.get("/sponsors")
        last_modified = first["Last-Modified"]
        hit = self.get("/sponsors", HTTP_IF_MODIFIED_SINCE=last_modified)
        self.assertEqual(hit.status_code, 304)
        self.assertEqual(hit["Last-Modified"], last_modified)
        older = self.get("/sponsors", HTTP_IF_MODIFIED_SINCE=http_date(0))
        self.assertEqual(older.status_code, 200)

    def test_private_responses_never_answer_304(self):
        first = self.get("/sponsors")
        private = self.get(
            "/sponsors", HTTP_IF_NONE_MATCH=first["ETag"], HTTP_COOKIE="sessionid=opaque"
        )
        self.assertNotEqual(private.status_code, 304)
        self.assertNotIn("ETag", private)
