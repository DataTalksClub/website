"""The Agent Evaluation Tool Finder: its tool database parser and its page."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from community_base.content_sync.checkout import ImmutableCheckout
from community_base.content_sync.media import media_store
from community_base.content_sync.models import ContentSource
from community_base.content_sync.parsers import get_parser
from django.test import TestCase
from django.urls import reverse

from content import catalogue
from content.models import SyncedDocument
from content.projection_helpers import ProjectionBuildError
from content.sync_parsers.base import ContentParserError
from content.sync_parsers.tool_finder import CONTENT_KIND, SOURCE_FILE
from core.agent_eval_finder import CHECKS, CHOICES, PUBLIC_PATH, QUERY_KEYS, tool_tokens
from core.cache_policy import QUERY_ALLOWLISTS

_TOOL = """\
  - slug: {slug}
    name: {name}
    vendor: Synthetic Vendor
    site_url: https://example.com/{slug}
    docs_url: https://example.com/{slug}/docs
    verified_on: {verified_on}
    deployment:
      open_source: {open_source}
      hosted: {hosted}
    pricing: {pricing}
{extra}    interface:
      library: stated
      platform: {platform}
    custom_metrics: stated
    test_dataset: stated
    api_access: stated
    tool_calling: {tool_calling}
    ab_testing: not stated
    builtin_scoring: stated
    reason: Strongest at being {name}.
    summary: A synthetic paragraph about {name}.
"""


def _tool(slug: str, name: str, **values: str) -> str:
    fields = {
        "verified_on": "2026-12-22",
        "open_source": "stated",
        "hosted": "not stated",
        "pricing": "fully free",
        "platform": "not stated",
        "tool_calling": "stated",
        "extra": "",
        **values,
    }
    return _TOOL.format(slug=slug, name=name, **fields)


def _yaml(*tools: str) -> bytes:
    body = "title: Synthetic Finder\nlead: A synthetic lead.\ntools:\n" + "".join(tools)
    return body.encode()


#: Three tools: an open-source library, a hosted free tier, and an open-source
#: platform whose vendor cloud is a free tier.
_FINDER = _yaml(
    _tool("alpha", "Alpha"),
    _tool(
        "beta",
        "Beta",
        open_source="not stated",
        hosted="stated",
        pricing="free tier",
        platform="stated",
        tool_calling="not stated",
        verified_on="2026-11-03",
    ),
    _tool(
        "gamma",
        "Gamma",
        hosted="stated",
        platform="stated",
        extra="    hosted_pricing: free tier\n    pricing_note: Cloud has paid plans.\n",
    ),
)


def _checkout(payload: bytes) -> ImmutableCheckout:
    root = Path(tempfile.mkdtemp(prefix="tool-finder-test-"))
    path = root / SOURCE_FILE
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    return ImmutableCheckout(root, commit_sha="a" * 40)


def _source() -> ContentSource:
    return ContentSource.objects.get_or_create(
        slug="dtc-content",
        defaults={
            "repo_name": "DataTalksClub/content",
            "webhook_secret": "test-secret",
            "max_files": 100,
        },
    )[0]


def _discover(payload: bytes) -> list:
    with _checkout(payload) as checkout:
        return get_parser(CONTENT_KIND).discover(checkout, _source())


def _publish(payload: bytes = _FINDER) -> None:
    source = _source()
    parser = get_parser(CONTENT_KIND)
    with _checkout(payload) as checkout:
        items = parser.discover(checkout, source)
        parser.upsert(items[0], source, media_store())


class ToolFinderParserTests(TestCase):
    def test_discover_upsert_and_delete(self) -> None:
        source = _source()
        parser = get_parser(CONTENT_KIND)
        with _checkout(_FINDER) as checkout:
            items = parser.discover(checkout, source)
            result = parser.upsert(items[0], source, media_store())
        self.assertEqual([item.key for item in items], ["agent-evaluation-tool-finder"])
        record = items[0].data["record"]
        self.assertEqual(record["public_path"], PUBLIC_PATH)
        self.assertEqual([tool["slug"] for tool in record["tools"]], ["alpha", "beta", "gamma"])
        alpha, beta, gamma = record["tools"]
        self.assertEqual(alpha["deployment"], {"open_source": True, "hosted": False})
        self.assertIs(alpha["ab_testing"], False)
        self.assertEqual(beta["verified_on"], "2026-11-03")
        # An omitted hosted price is the tool's own price.
        self.assertEqual(alpha["hosted_pricing"], "fully free")
        self.assertEqual(gamma["hosted_pricing"], "free tier")
        self.assertEqual(result.action, "created")
        stored = SyncedDocument.objects.get(source=source, content_kind=CONTENT_KIND)
        self.assertEqual(stored.public_path, PUBLIC_PATH)
        self.assertEqual(parser.soft_delete_missing(set(), source), 1)
        self.assertIsNone(catalogue.agent_eval_tool_finder())

    def test_a_repository_without_the_file_publishes_no_row(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="tool-finder-test-"))
        (root / "slack.yaml").write_bytes(b"title: x\n")
        with ImmutableCheckout(root, commit_sha="a" * 40) as checkout:
            self.assertEqual(get_parser(CONTENT_KIND).discover(checkout, _source()), [])

    def test_a_criterion_value_is_stated_or_not_stated_and_nothing_else(self) -> None:
        # The launch rule: a capability the vendor documentation does not
        # state is "not stated".  No third spelling may reach the page.
        for wrong in ("yes", "true", "probably", "inferred", "", "Stated"):
            with self.subTest(value=wrong):
                payload = _yaml(_tool("alpha", "Alpha", tool_calling=f'"{wrong}"'))
                with self.assertRaises(ContentParserError):
                    _discover(payload)

    def test_every_tool_records_where_and_when_it_was_verified(self) -> None:
        good = _tool("alpha", "Alpha")
        rejected = {
            "no verification date": good.replace("    verified_on: 2026-12-22\n", ""),
            "a date that is not one": good.replace("2026-12-22", "December"),
            "no documentation link": good.replace(
                "    docs_url: https://example.com/alpha/docs\n", ""
            ),
            "a documentation link that is not https": good.replace(
                "docs_url: https://", "docs_url: http://"
            ),
            "an unknown field": good + "    inferred_from: a review\n",
            "an unknown pricing": good.replace("pricing: fully free", "pricing: cheap"),
            "a hosted price without a hosted form": good.replace(
                "    interface:", "    hosted_pricing: free tier\n    interface:"
            ),
        }
        for reason, tool in rejected.items():
            with self.subTest(reason=reason):
                with self.assertRaises((ContentParserError, ProjectionBuildError)):
                    _discover(_yaml(tool))

    def test_duplicate_and_empty_tool_lists_are_rejected(self) -> None:
        duplicate = _yaml(_tool("alpha", "Alpha"), _tool("alpha", "Alpha again"))
        empty = b"title: Synthetic Finder\nlead: A synthetic lead.\ntools: []\n"
        for payload in (duplicate, empty):
            with self.assertRaises(ContentParserError):
                _discover(payload)


class ToolFinderPageTests(TestCase):
    def setUp(self) -> None:
        SyncedDocument.objects.filter(content_kind=CONTENT_KIND).delete()

    def test_no_row_is_a_404(self) -> None:
        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 404)

    def test_the_whole_list_is_server_rendered_in_authored_order(self) -> None:
        _publish()
        response = self.client.get(reverse("agent-eval-tool-finder"))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertEqual(
            re.findall(r'id="tool-([a-z]+)" data-finder-tool', html), ["alpha", "beta", "gamma"]
        )
        # Each card carries its name, reason, paragraph and both links as
        # markup, so the list reads complete with the script off.
        for name in ("Alpha", "Beta", "Gamma"):
            self.assertIn(f'<h3 class="finder-tool-name">{name}</h3>', html)
            self.assertIn(f"Strongest at being {name}.", html)
            self.assertIn(f"A synthetic paragraph about {name}.", html)
        self.assertIn('href="https://example.com/alpha"', html)
        self.assertIn('href="https://example.com/alpha/docs"', html)
        # No card is hidden by the server, whatever the query says.
        self.assertNotRegex(html, r"data-finder-tool[^>]*\shidden")
        self.assertIn("data-finder-fallback>The criteria filter needs JavaScript.", html)
        # The filter form does nothing without the script, so it starts hidden.
        self.assertRegex(html, r"<form[^>]*data-finder-form hidden>")
        self.assertIn('rel="canonical" href="https://datatalks.club' + PUBLIC_PATH, html)

    def test_cards_carry_the_tokens_their_record_states(self) -> None:
        _publish()
        html = self.client.get(PUBLIC_PATH).content.decode()
        cards = re.findall(r'id="tool-([a-z]+)" data-finder-tool data-tokens="([^"]*)"', html)
        tokens = dict(cards)
        self.assertEqual(
            tokens["alpha"].split(),
            [
                "open-source",
                "library",
                "fully-free",
                "custom-metrics",
                "test-dataset",
                "api-access",
                "tool-calling",
                "built-in-scoring",
            ],
        )
        # "not stated" never becomes a match.
        self.assertNotIn("ab-testing", tokens["alpha"])
        self.assertNotIn("tool-calling", tokens["beta"].split())
        self.assertNotIn("fully-free", tokens["beta"].split())
        self.assertIn("Not stated in the vendor documentation:</strong> A/B testing.", html)

    def test_hosted_and_fully_free_does_not_match_a_free_tier_cloud(self) -> None:
        gamma = {
            "pricing": "fully free",
            "hosted_pricing": "free tier",
            "deployment": {"open_source": True, "hosted": True},
            "interface": {"library": True, "platform": True},
            "custom_metrics": True,
            "test_dataset": True,
            "api_access": True,
            "tool_calling": True,
            "ab_testing": True,
            "builtin_scoring": True,
        }
        self.assertIn("fully-free", tool_tokens(gamma))
        self.assertNotIn("fully-free", tool_tokens(gamma, hosted=True))
        self.assertIn("hosted", tool_tokens(gamma, hosted=True))

    def test_verification_line_names_the_oldest_month(self) -> None:
        _publish()
        html = self.client.get(PUBLIC_PATH).content.decode()
        self.assertIn("Tags checked against vendor documentation, November 2026.", html)
        self.assertIn("Checked against the vendor documentation on 3 November 2026.", html)
        self.assertIn("Checked against the vendor documentation on 22 December 2026.", html)

    def test_every_criterion_has_a_control_with_its_words(self) -> None:
        _publish()
        html = self.client.get(PUBLIC_PATH).content.decode()
        for criterion in (*(c for choice in CHOICES for c in choice.criteria), *CHECKS):
            self.assertRegex(
                html,
                rf'data-token="{criterion.token}" data-met="{re.escape(criterion.met)}" '
                rf'data-unmet="{re.escape(criterion.unmet)}"',
            )
        self.assertEqual(len(CHECKS) + sum(len(c.criteria) for c in CHOICES), 11)

    def test_course_block_is_the_one_primary_action_and_names_no_academy(self) -> None:
        _publish()
        html = self.client.get(PUBLIC_PATH).content.decode()
        campaign = "utm_source=datatalks&amp;utm_medium=tool&amp;utm_campaign=agent-eval-finder"
        self.assertIn(f'href="/courses/llm-zoomcamp?{campaign}"', html)
        self.assertIn(f'href="https://aishippinglabs.com/courses/ai-buildcamp?{campaign}"', html)
        main = html.split('<main id="main-content"')[1].split("</main>")[0]
        self.assertEqual(main.count("cta-primary"), 1)
        # Buildcamp is a plain link, not a second button.
        self.assertRegex(main, r'<a href="https://aishippinglabs\.com[^"]*" rel="noopener" id=')
        self.assertNotIn("academy", main.casefold())
        self.assertIn('href="/blog/open-source-free-ai-agent-evaluation-tools.html"', main)

    def test_query_state_is_shareable_only_inside_the_vocabulary(self) -> None:
        _publish()
        view = "core.agent_eval_finder.agent_eval_tool_finder"
        self.assertEqual(QUERY_ALLOWLISTS[view], QUERY_KEYS)
        shared = (
            "",
            "?criteria=tool-calling",
            "?deployment=open-source&interface=library&criteria=fully-free,ab-testing",
        )
        private = (
            "?criteria=anything",
            "?criteria=tool-calling,tool-calling",
            "?deployment=cloud",
            "?interface=library&interface=platform",
            "?unknown=1",
        )
        for query in shared:
            with self.subTest(query=query):
                response = self.client.get(PUBLIC_PATH + query)
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("private", response.headers.get("Cache-Control", ""))
        for query in private:
            with self.subTest(query=query):
                response = self.client.get(PUBLIC_PATH + query)
                self.assertEqual(response.status_code, 200)
                self.assertIn("private", response.headers.get("Cache-Control", ""))

    def test_slashless_path_redirects(self) -> None:
        response = self.client.get(PUBLIC_PATH.rstrip("/"))
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response.headers["Location"], PUBLIC_PATH)

    def test_sitemap_lists_the_page_only_while_its_row_exists(self) -> None:
        from content.public_views import _section_records

        self.assertNotIn((PUBLIC_PATH, ""), _section_records("main"))
        _publish()
        self.assertIn((PUBLIC_PATH, ""), _section_records("main"))


class ToolFinderAnalyticsTests(TestCase):
    """The page sends fixed event names only, and each one is allowlisted and disclosed."""

    def test_every_event_the_script_can_send_is_allowlisted(self) -> None:
        root = Path(__file__).resolve().parents[2]
        shared = (root / "core/static/core/analytics_preferences.js").read_text(encoding="utf-8")
        script = (root / "core/static/core/agent_eval_tool_finder.js").read_text(encoding="utf-8")
        self.assertIn(f'"{PUBLIC_PATH}": finderCriteria.map', shared)
        for criterion in (*(c for choice in CHOICES for c in choice.criteria), *CHECKS):
            self.assertIn(f'"{criterion.token.replace("-", "_")}"', shared)
        for name in ("agent_eval_finder_cta_llm_zoomcamp", "agent_eval_finder_cta_buildcamp"):
            self.assertIn(f'"{name}"', shared)
        # The script builds names from those same pieces and sends no properties.
        self.assertIn('track("agent_eval_finder_completed_" + token.replace(/-/g, "_"))', script)
        self.assertIn('track("agent_eval_finder_cta_" + pair[1])', script)
        self.assertEqual(script.count("window.umami.track("), 1)
        self.assertIn("window.umami.track(name);", script)

    def test_the_privacy_page_discloses_the_events(self) -> None:
        html = self.client.get("/privacy").content.decode()
        self.assertIn("On the Agent Evaluation Tool Finder", html)
