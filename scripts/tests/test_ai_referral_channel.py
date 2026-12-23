"""Unit tests for the monthly AI-referral channel read (no network)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from academy.signups import AI_REFERRERS
from scripts.ops.ai_referral_channel import (
    OTHER_AI,
    Month,
    SessionRead,
    SiteRead,
    Taxonomy,
    aggregate_self_reports,
    aggregate_signups,
    aggregate_umami_rows,
    last_full_month,
    load_taxonomy,
    parse_month,
    render_markdown,
)

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def taxonomy() -> Taxonomy:
    return load_taxonomy()


def test_platforms_are_the_five_named_assistants(taxonomy: Taxonomy) -> None:
    assert taxonomy.order == ("chatgpt", "gemini", "perplexity", "claude", "copilot")


@pytest.mark.parametrize(
    ("referrer", "expected"),
    [
        ("https://chatgpt.com/c/123?q=x", "chatgpt"),
        ("chat.openai.com", "chatgpt"),
        ("https://www.perplexity.ai/search/x", "perplexity"),
        ("https://gemini.google.com/app", "gemini"),
        ("https://claude.ai/chat/1", "claude"),
        ("https://copilot.microsoft.com/", "copilot"),
        ("https://www.google.com/search?q=chatgpt", ""),
        ("https://chatgpt.com.example.net/", ""),
        ("https://notclaude.ai/", ""),
        ("", ""),
    ],
)
def test_referrer_classification(taxonomy: Taxonomy, referrer: str, expected: str) -> None:
    assert taxonomy.from_referrer(referrer) == expected


def test_utm_source_counts_when_the_referrer_is_stripped(taxonomy: Taxonomy) -> None:
    assert taxonomy.classify(referrers=("",), utm_sources=("chatgpt.com",)) == "chatgpt"
    assert (
        taxonomy.classify(referrers=("https://claude.ai/",), utm_sources=("chatgpt.com",))
        == "claude"
    )
    assert (
        taxonomy.classify(referrers=("https://datatalks.club/",), utm_sources=("newsletter",)) == ""
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("ChatGPT recommended it.", "chatgpt"),
        ("Chat gpt", "chatgpt"),
        ("claude", "claude"),
        ("gemini", "gemini"),
        ("IA chat recommendation", OTHER_AI),
        ("LLM", OTHER_AI),
        ("Instagram", ""),
        ("thread", ""),
        ("a friend at Daimler", ""),
    ],
)
def test_self_report_classification(taxonomy: Taxonomy, text: str, expected: str) -> None:
    assert taxonomy.from_self_report(text) == expected


def test_umami_rows_split_by_platform_and_landing(taxonomy: Taxonomy) -> None:
    read = aggregate_umami_rows(
        [
            ("chatgpt.com", "", "/academy", 3),
            ("", "chatgpt.com", "/courses/de-zoomcamp", 2),
            ("perplexity.ai", "", "/academy", 1),
            ("", "", "/", 94),
        ],
        taxonomy,
    )
    assert read.total == 100
    assert read.ai_total == 6
    assert read.by_platform == {"chatgpt": 5, "perplexity": 1}
    assert read.by_platform_landing[("chatgpt", "/academy")] == 3


def test_signups_count_separately_and_fall_back_to_the_ai_tag(taxonomy: Taxonomy) -> None:
    read = aggregate_signups(
        [
            {"referrers": ["claude.ai"], "utm_sources": [], "landing": "/academy/ai-engineering/"},
            {"referrers": ["datatalks.club"], "utm_sources": ["", ""], "landing": "/academy/"},
            {"referrers": [], "utm_sources": [], "landing": "/academy/", "ai_tag": True},
        ],
        taxonomy,
        title="Waitlist",
        source="test",
    )
    assert (read.total, read.ai_total) == (3, 2)
    assert read.by_platform == {"claude": 1, OTHER_AI: 1}


def test_render_leads_with_signups_and_names_unmeasured_sessions(taxonomy: Taxonomy) -> None:
    sessions = aggregate_umami_rows(
        [("chatgpt.com", "", "/academy", 2), ("", "", "/", 98)], taxonomy
    )
    courses = aggregate_self_reports(
        [{"text": "chatgpt", "landing": "/courses/de-zoomcamp", "count": 4}],
        200,
        taxonomy,
        title="Course registrations",
        source="self-report",
        note="",
    )
    sites = [
        SiteRead(site="datatalks.club", sessions=sessions, signups=[courses], gaps=["gap A"]),
        SiteRead(
            site="aishippinglabs.com",
            sessions=SessionRead(source="GA4", available=False, note="no access"),
            signups=[],
            gaps=["gap B"],
        ),
    ]
    text = render_markdown(
        parse_month("2026-11"), sites, taxonomy, datetime(2026, 12, 23, tzinfo=UTC)
    )
    assert "| datatalks.club | 4 | 200 | 2 | 100 | 2.00% |" in text
    assert "| aishippinglabs.com | 0 | 0 | n/m | n/m | n/m |" in text
    assert (
        "**datatalks.club:** 4 AI signups of 200; 2 AI sessions of 100 (2.00% of visits)." in text
    )
    assert "| ChatGPT | `/academy` | 2 |" in text
    assert "| ChatGPT | `/courses/de-zoomcamp` | 4 |" in text
    assert "- gap B" in text


def test_month_bounds_and_default() -> None:
    month: Month = parse_month("2026-12")
    assert (month.start, month.end) == (
        datetime(2026, 12, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    assert last_full_month(datetime(2027, 1, 5, tzinfo=UTC)) == "2026-12"
    assert last_full_month(datetime(2026, 12, 23, tzinfo=UTC)) == "2026-11"


def test_tracker_and_academy_copies_match_the_rules_file(taxonomy: Taxonomy) -> None:
    hosts = {host for platform in taxonomy.platforms for host in platform.hosts}
    script = (REPO / "core/static/core/analytics_preferences.js").read_text(encoding="utf-8")
    block = re.search(r"AI_REFERRER_HOSTS = \[(.*?)\];", script, re.DOTALL)
    assert block is not None
    assert set(re.findall(r'"([^"]+)"', block.group(1))) == hosts
    assert set(AI_REFERRERS) <= hosts
    rules = json.loads(
        (REPO / "scripts/ops/bot_segmentation_rules.json").read_text(encoding="utf-8")
    )
    assert {"ai_agents", "search_crawlers"} <= set(rules["groups"])
