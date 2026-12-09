"""The sitemap warm fills the edge politely and proves it (intake a76a3764)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from core.redirect_usage import classify_user_agent
from deploy import sitemap_warm
from deploy.sitemap_warm import Fetch, same_site_locations, sitemap_urls, warm

ROOT = Path(__file__).resolve().parents[2]


def workflow(name: str) -> dict[str, Any]:
    loaded: dict[Any, Any] = yaml.safe_load((ROOT / ".github" / "workflows" / name).read_text())
    # PyYAML reads the bare ``on`` key as True.
    loaded["on"] = loaded.pop(True, loaded.get("on"))
    return loaded


INDEX = (
    "<sitemapindex><sitemap><loc>https://datatalks.club/sitemaps/books.xml</loc></sitemap>"
    "<sitemap><loc>https://datatalks.club/sitemaps/people.xml</loc></sitemap>"
    "<sitemap><loc>https://elsewhere.example/sitemap.xml</loc></sitemap></sitemapindex>"
)
CHILDREN = {
    "https://datatalks.club/sitemaps/books.xml": (
        "<urlset><url><loc>https://datatalks.club/books</loc></url>"
        "<url><loc>https://datatalks.club/books/a.html</loc><lastmod>2026-12-01</lastmod></url>"
        "<url><loc>https://datatalks.club/books?page=2</loc></url></urlset>"
    ),
    "https://datatalks.club/sitemaps/people.xml": (
        "<urlset><url><loc>https://datatalks.club/people/x.html</loc></url>"
        "<url><loc>https://datatalks.club/books/a.html</loc></url>"
        "<url><loc>https://other.example/people/y.html</loc></url></urlset>"
    ),
}


def read(url: str) -> str:
    return INDEX if url == sitemap_warm.SITEMAP_INDEX else CHILDREN[url]


def test_urls_are_every_same_site_query_free_location_once() -> None:
    assert sitemap_urls(read) == [
        "https://datatalks.club/books",
        "https://datatalks.club/books/a.html",
        "https://datatalks.club/people/x.html",
    ]
    assert same_site_locations("<loc>https://datatalks.club/a#b</loc>") == []


class FakeEdge:
    def __init__(self, blocked_after: int | None = None) -> None:
        self.cached: set[str] = set()
        self.requests: list[str] = []
        self.blocked_after = blocked_after

    def get(self, url: str) -> Fetch:
        self.requests.append(url)
        if self.blocked_after is not None and len(self.requests) > self.blocked_after:
            return Fetch(url, 403, "Error from cloudfront", 0.01)
        hit = url in self.cached
        self.cached.add(url)
        return Fetch(url, 200, "Hit from cloudfront" if hit else "Miss from cloudfront", 0.05)


def test_warm_then_a_sample_pass_reports_edge_hits_at_a_polite_pace() -> None:
    urls = [f"https://datatalks.club/people/p{i}.html" for i in range(300)]
    edge = FakeEdge()
    pauses: list[float] = []
    report = warm(urls, rate=3, verify_sample=250, get=edge.get, sleep=pauses.append, seed=1)
    assert report.fetched == 300
    assert report.first_pass_hits == 0
    assert report.verify_sample == 250
    assert report.verify_hits == 250
    assert report.as_dict()["verify_hit_ratio"] == 1.0
    assert len(edge.requests) == 550
    # Never faster than the rate: every request is followed by the rest of 1/3 s.
    assert all(0 < pause <= 1 / 3 for pause in pauses)


def test_an_edge_403_stops_the_run() -> None:
    urls = [f"https://datatalks.club/books/b{i}.html" for i in range(20)]
    report = warm(
        urls, rate=3, verify_sample=10, get=FakeEdge(blocked_after=5).get, sleep=lambda _s: None
    )
    assert report.fetched == 6
    assert report.stopped.startswith("edge returned 403")
    assert report.verify_sample == 0


def test_rate_above_the_edge_limit_is_refused() -> None:
    with pytest.raises(SystemExit):
        sitemap_warm.main(["--rate", "8"])


def test_warm_requests_are_their_own_crawler_family() -> None:
    assert classify_user_agent(sitemap_warm.USER_AGENT) == ("bot", "dtc-edge-warm")


def test_workflows_warm_after_each_refresh_and_twice_a_day() -> None:
    warm_flow = workflow("sitemap-warm.yml")
    crons = [entry["cron"] for entry in warm_flow["on"]["schedule"]]
    assert crons == ["23 5,17 * * *"]
    assert "workflow_call" in warm_flow["on"]
    assert warm_flow["concurrency"]["cancel-in-progress"] is True
    run = warm_flow["jobs"]["warm"]["steps"][-1]["run"]
    assert "python3 -m deploy.sitemap_warm --rate 3 --verify-sample" in run

    refresh = workflow("edge-refresh.yml")["jobs"]
    assert refresh["warm"]["uses"] == "./.github/workflows/sitemap-warm.yml"
    assert refresh["warm"]["needs"] == "invalidate"
    assert refresh["warm"]["if"] == "needs.invalidate.outputs.invalidated == 'true'"
    steps = {step.get("name"): step for step in refresh["invalidate"]["steps"]}
    invalidate = steps["Invalidate the planned edge paths"]
    assert invalidate["id"] == "invalidation"
    assert "wait invalidation-completed" in invalidate["run"]
    assert "invalidated=true" in invalidate["run"]
