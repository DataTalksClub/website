"""Unit tests for scripts.ops.server_log_segmentation."""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest

from scripts.ops.server_log_segmentation import (
    DEFAULT_RULES_PATH,
    classify_user_agent,
    load_rules,
    main,
    month_bounds,
)


def test_default_rules_load_and_cover_both_properties() -> None:
    rules = load_rules(DEFAULT_RULES_PATH)
    assert "datatalks.club" in rules.properties
    assert "aishippinglabs.com" in rules.properties
    assert len(rules.ai_agents) >= 10
    assert len(rules.search_crawlers) >= 15


@pytest.mark.parametrize(
    ("ua", "expected_group", "expected_rule"),
    [
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot",
            "ai_agents",
            "chatgpt_user",
        ),
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; "
            "Claude-User/1.0; +claude-user@anthropic.com)",
            "ai_agents",
            "claude_user",
        ),
        (
            "Claude-User (claude-code/2.1.347; +https://support.anthropic.com/)",
            "ai_agents",
            "claude_code",
        ),
        (
            "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
            "(KHTML, like Gecko; compatible; Claude-Agent/1.0) Chrome/158.0.0.0 Safari/537.36",
            "ai_agents",
            "claude_agent",
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Claude/19.9903.1 Chrome/156.0.8078.129 Safari/537.36",
            "ai_agents",
            "claude_desktop_browser",
        ),
        (
            "Mozilla/5.0 (compatible; Perplexity-User/1.0; +https://perplexity.ai/perplexity-user)",
            "ai_agents",
            "perplexity_user",
        ),
        (
            "Mozilla/5.0 (compatible; ExaUser/1.0; +https://exauser.crawler.exa.ai)",
            "ai_agents",
            "exa_user",
        ),
        (
            "DuckAssistBot/1.2; (+http://duckduckgo.com/duckassistbot.html)",
            "ai_agents",
            "duckassist",
        ),
        (
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            "search_crawlers",
            "googlebot",
        ),
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
            "search_crawlers",
            "bingbot",
        ),
        (
            "Mozilla/5.0 Chrome/131.0.0.0 Safari/537.36; compatible; OAI-SearchBot/1.4; +https://openai.com/searchbot",
            "search_crawlers",
            "oai_searchbot",
        ),
        (
            "Mozilla/5.0 (compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)",
            "search_crawlers",
            "perplexitybot",
        ),
        (
            "Mozilla/5.0 (compatible; Claude-SearchBot/1.0; +https://anthropic.com)",
            "search_crawlers",
            "claude_searchbot",
        ),
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; "
            "ClaudeBot/1.0; +claudebot@anthropic.com)",
            "search_crawlers",
            "claudebot",
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36",
            "everything_else",
            "other",
        ),
        ("curl/8.5.0", "everything_else", "other"),
        ("", "everything_else", "empty"),
    ],
)
def test_classify_user_agent(ua: str, expected_group: str, expected_rule: str) -> None:
    rules = load_rules(DEFAULT_RULES_PATH)
    group, rule_name, _vendor = classify_user_agent(ua, rules)
    assert group == expected_group
    assert rule_name == expected_rule


def test_month_bounds() -> None:
    assert month_bounds("2026-11") == ("2026-11-01T00:00:00Z", "2026-11-30T23:59:59.999999999Z")
    assert month_bounds("2026-12") == ("2026-12-01T00:00:00Z", "2026-12-31T23:59:59.999999999Z")
    with pytest.raises(ValueError):
        month_bounds("2026-13")


def test_jsonl_gz_segmentation_and_extensible_rules(tmp_path: Path) -> None:
    custom_rules_path = tmp_path / "rules.json"
    rules_data = json.loads(DEFAULT_RULES_PATH.read_text(encoding="utf-8"))
    rules_data["groups"]["ai_agents"].append(
        {"name": "acme_agent", "vendor": "Acme", "pattern": "acme-agent/"}
    )
    custom_rules_path.write_text(json.dumps(rules_data), encoding="utf-8")

    records = [
        # Inside 2026-12 for datatalks.club
        {
            "_time": "2026-12-10T10:00:00Z",
            "_msg": "traefik_access",
            "request_host": "datatalks.club",
            "request_path": "/blog/llm-zoomcamp.html",
            "user_agent": "Claude-User (claude-code/2.1.347)",
        },
        {
            "_time": "2026-12-10T10:01:00Z",
            "_msg": "traefik_access",
            "request_host": "datatalks.club",
            "request_path": "/blog/llm-zoomcamp.html",
            "user_agent": "Acme-Agent/1.0",
        },
        {
            "_time": "2026-12-10T10:02:00Z",
            "_msg": "traefik_access",
            "request_host": "datatalks.club",
            "request_path": "/courses/",
            "user_agent": "Mozilla/5.0 (compatible; Googlebot/2.1)",
        },
        {
            "_time": "2026-12-10T10:03:00Z",
            "_msg": "traefik_access",
            "request_host": "datatalks.club",
            "request_path": "/",
            "user_agent": "Mozilla/5.0 Chrome/158.0.0.0 Safari/537.36",
        },
        # Outside 2026-12 (must be excluded when --month 2026-12)
        {
            "_time": "2026-11-30T23:59:59Z",
            "_msg": "traefik_access",
            "request_host": "datatalks.club",
            "request_path": "/old",
            "user_agent": "ChatGPT-User/1.0",
        },
        # Inside 2026-12 for aishippinglabs.com
        {
            "_time": "2026-12-15T12:00:00Z",
            "_msg": "traefik_access",
            "request_host": "aishippinglabs.com",
            "request_path": "/workshops/",
            "user_agent": "ChatGPT-User/1.0",
        },
    ]
    log_file = tmp_path / "logs.ndjson.gz"
    with gzip.open(log_file, "wt", encoding="utf-8") as handle:
        for rec in records:
            handle.write(json.dumps(rec) + "\n")

    out_json = tmp_path / "report.json"
    rc = main(
        [
            "--rules",
            str(custom_rules_path),
            "--input-jsonl",
            str(log_file),
            "--month",
            "2026-12",
            "--format",
            "json",
            "--output",
            str(out_json),
        ]
    )
    assert rc == 0
    report = json.loads(out_json.read_text(encoding="utf-8"))
    by_prop = {p["property"]: p for p in report["properties"]}

    dtc = by_prop["datatalks.club"]
    assert dtc["total_requests"] == 4
    assert dtc["groups"]["ai_agents"]["requests"] == 2
    assert dtc["groups"]["search_crawlers"]["requests"] == 1
    assert dtc["groups"]["everything_else"]["requests"] == 1
    assert dtc["ai_agent_top_pages"] == [{"path": "/blog/llm-zoomcamp.html", "requests": 2}]

    asl = by_prop["aishippinglabs.com"]
    assert asl["total_requests"] == 1
    assert asl["groups"]["ai_agents"]["requests"] == 1
    assert asl["ai_agent_top_pages"] == [{"path": "/workshops/", "requests": 1}]
