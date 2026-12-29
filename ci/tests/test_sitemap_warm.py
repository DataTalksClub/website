"""The sitemap warm fills the edge politely and proves it (intake a76a3764)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from core.redirect_usage import classify_user_agent
from deploy import sitemap_warm
from deploy.edge_refresh import plan_release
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


CHILDREN_URLS = (
    "https://datatalks.club/books",
    "https://datatalks.club/books/a.html",
    "https://datatalks.club/people/x.html",
)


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
    assert crons == ["23 3,11 * * *"]
    # Twice a day, never in contabo-a's slow hours (14:00-21:00 UTC; the
    # 17:23 pass ran in them until intake e232976d).
    hours = crons[0].split()[1]
    hours_run = [int(hour) for hour in hours.split(",")]
    assert len(hours_run) == 2
    assert not [hour for hour in hours_run if 14 <= hour <= 21]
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


@pytest.mark.parametrize(
    ("event", "utc_time", "purged_paths", "skipped"),
    [
        ("schedule", "0323", "", False),
        ("schedule", "1123", "", False),
        ("schedule", "1314", "", False),
        ("schedule", "1315", "", True),
        ("schedule", "1758", "", True),
        ("schedule", "2059", "", True),
        ("schedule", "2100", "", False),
        ("schedule", "1758", '["/books"]', False),
        ("workflow_dispatch", "1758", "", False),
        ("workflow_run", "1758", "", False),
    ],
)
def test_scheduled_warm_skips_when_a_late_start_could_overlap_slow_hours(
    tmp_path: Path, event: str, utc_time: str, purged_paths: str, skipped: bool
) -> None:
    job = workflow("sitemap-warm.yml")["jobs"]["warm"]
    assert job["timeout-minutes"] == 45
    guard, checkout, warm_step = job["steps"]
    assert checkout["if"] == warm_step["if"] == "steps.schedule_window.outputs.allowed == 'true'"
    summary = tmp_path / "summary"
    output = tmp_path / "output"
    result = subprocess.run(
        ["bash", "-c", 'date() { echo "$MOCK_UTC_TIME"; };\n' + guard["run"]],
        env={
            "EVENT_NAME": event,
            "MOCK_UTC_TIME": utc_time,
            "PURGED_PATHS": purged_paths,
            "GITHUB_STEP_SUMMARY": str(summary),
            "GITHUB_OUTPUT": str(output),
        },
        check=False,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr
    if skipped:
        assert "Skipped the scheduled sitemap warm" in summary.read_text()
        assert not output.exists()
    else:
        assert output.read_text() == "allowed=true\n"


def test_purged_paths_keep_only_the_urls_an_invalidation_dropped() -> None:
    # Intake 949f18e6: after a release only the invalidated pages are cold.
    urls = [
        "https://datatalks.club/",
        "https://datatalks.club/about",
        "https://datatalks.club/aboutness",
        "https://datatalks.club/blog/post-a",
        "https://datatalks.club/books/a-book",
        "https://datatalks.club/podcast/s01/e01-x",
    ]

    kept = sitemap_warm.purged_urls(urls, ["/", "/about", "/blog*", "/podcast*"])

    assert kept == [
        "https://datatalks.club/",
        "https://datatalks.club/about",
        "https://datatalks.club/blog/post-a",
        "https://datatalks.club/podcast/s01/e01-x",
    ]
    assert sitemap_warm.purged_urls(urls, []) == []


def test_main_with_paths_fetches_only_purged_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    def fake_warm(urls: list[str], **_kwargs: Any) -> sitemap_warm.Report:
        fetched.extend(urls)
        return sitemap_warm.Report(urls=len(urls), fetched=len(urls))

    monkeypatch.setattr(sitemap_warm, "sitemap_urls", lambda: [*CHILDREN_URLS])
    monkeypatch.setattr(sitemap_warm, "warm", fake_warm)

    assert sitemap_warm.main(["--paths", '["/books*"]']) == 0
    assert fetched == ["https://datatalks.club/books", "https://datatalks.club/books/a.html"]

    fetched.clear()
    # An invalidation covering no sitemap URL warms nothing and is no failure.
    assert sitemap_warm.main(["--paths", '["/nowhere"]']) == 0
    assert fetched == []


def test_main_also_warms_the_feed_no_sitemap_lists(monkeypatch: pytest.MonkeyPatch) -> None:
    fetched: list[str] = []

    def fake_warm(urls: list[str], **_kwargs: Any) -> sitemap_warm.Report:
        fetched.extend(urls)
        return sitemap_warm.Report(urls=len(urls), fetched=len(urls))

    monkeypatch.setattr(sitemap_warm, "sitemap_urls", lambda: [*CHILDREN_URLS])
    monkeypatch.setattr(sitemap_warm, "warm", fake_warm)

    assert sitemap_warm.main([]) == 0
    assert fetched == [*CHILDREN_URLS, "https://datatalks.club/feed.xml"]

    fetched.clear()
    assert sitemap_warm.main(["--paths", '["/feed.xml"]']) == 0
    assert fetched == ["https://datatalks.club/feed.xml"]


def test_edge_refresh_hands_its_invalidated_paths_to_the_warm() -> None:
    refresh = workflow("edge-refresh.yml")["jobs"]
    assert refresh["invalidate"]["outputs"]["paths"] == "${{ steps.plan.outputs.paths }}"
    assert refresh["warm"]["with"]["paths"] == "${{ needs.invalidate.outputs.paths }}"
    warm_flow = workflow("sitemap-warm.yml")
    assert "paths" in warm_flow["on"]["workflow_call"]["inputs"]
    assert "paths" not in (warm_flow["on"]["workflow_dispatch"].get("inputs") or {})
    run = warm_flow["jobs"]["warm"]["steps"][-1]["run"]
    assert '--paths "${PURGED_PATHS}"' in run


def test_path_warm_request_count_is_bounded_and_reported(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Intake 78b03d11: a release warm fetches at most PATH_WARM_MAX_URLS URLs
    # and logs how many the invalidation covered and how many the bound skipped.
    many = [f"https://datatalks.club/people/p{index}" for index in range(30)]
    fetched: list[str] = []

    def fake_warm(urls: list[str], **_kwargs: Any) -> sitemap_warm.Report:
        fetched.extend(urls)
        return sitemap_warm.Report(urls=len(urls), fetched=len(urls))

    monkeypatch.setattr(sitemap_warm, "sitemap_urls", lambda: many)
    monkeypatch.setattr(sitemap_warm, "warm", fake_warm)
    real_bound = sitemap_warm.PATH_WARM_MAX_URLS
    monkeypatch.setattr(sitemap_warm, "PATH_WARM_MAX_URLS", 10)

    assert sitemap_warm.main(["--paths", '["/people*"]']) == 0
    assert len(fetched) == 10
    report = json.loads(capsys.readouterr().out)
    assert (report["requested"], report["urls"], report["skipped_by_bound"]) == (30, 10, 20)

    # An ordinary release warms only the homepage.
    assert len(plan_release(["templates/base.html"]).paths) <= real_bound <= 500
    warm_flow = workflow("sitemap-warm.yml")
    assert "skipped_by_bound" in warm_flow["jobs"]["warm"]["steps"][-1]["run"]


def test_slow_origin_misses_yield_to_readers_without_starving_the_sitemap(monkeypatch):
    now = 0.0
    pauses = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def request(url):
        seconds = 0.9 if url == "slow" else 0.2
        advance(seconds)
        return Fetch(
            url, 200, "Hit from cloudfront" if url == "hit" else "Miss from cloudfront", seconds
        )

    def pause(seconds):
        pauses.append(seconds)
        advance(seconds)

    monkeypatch.setattr(sitemap_warm.time, "monotonic", lambda: now)
    urls = ["miss", "slow", "hit"]
    warm(urls, rate=3, max_seconds=10, get=request, sleep=pause)
    assert pauses == pytest.approx([0.4, 0.2, 1 / 3 - 0.2])
    pauses.clear()
    report = warm(["miss"] * 3, rate=3, max_seconds=1, get=request, sleep=pause)
    assert report.fetched == 3 and not report.stopped
    assert pauses == pytest.approx([1 / 3 - 0.2] * 3)
    start = now
    report = warm(urls * 807, rate=3, max_seconds=2400, get=request, sleep=pause)
    assert report.fetched == 2421 and not report.stopped
    assert now - start < 2400
