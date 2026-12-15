"""Warm the datatalks.club edge with every sitemap URL (intake a76a3764).

A crawler walks the long tail of the site -- books, people, wiki, past events,
docs -- a few times a day per URL, so each request used to be the first one
at its CloudFront location since the copy expired or a refresh dropped it:
23 of 30 first Googlebot-style requests were "Miss from cloudfront".  Public
HTML now stays at the edge for up to a day (``website/cutover.py``); this job
puts it there: after every edge refresh (``.github/workflows/edge-refresh.yml``)
and twice a day (``.github/workflows/sitemap-warm.yml``) it fetches every URL
the sitemaps list, once, at a polite rate, as a clean anonymous reader would --
no cookie, no query, the Accept-Encoding of a browser or Googlebot -- so the
edge location, the regional cache and Origin Shield hold the page, and the
origin's page cache holds it too.

The run stays well under the distribution's per-IP WAF rate limit (an IP
sending ~6-7 requests a second is blocked with 403 for minutes): the default is
3 requests a second, and a 403 answered by the edge itself stops the run.

``--paths JSON`` (intake 949f18e6) keeps only the sitemap URLs an edge
invalidation just dropped: the invalidation's own path list (exact paths and
``/prefix*`` wildcards).  After a release only those pages are cold at the
edge; fetching every other URL again only cost the origin a render (4,394
origin page-cache misses in one hour on 9 Dec 2026).  The scheduled runs pass
no paths and walk the whole sitemap.

A path-scoped run is bounded (intake 78b03d11): it fetches at most
``--max-urls`` URLs (default ``PATH_WARM_MAX_URLS``) and reports how many the
invalidation covered, how many it fetched and how many the bound skipped, so
the per-release request count is logged in the job summary.  A release that
changes templates or static files now purges only the ~20 hub pages
(``deploy/edge_refresh.py::HUB_PATHS``), well inside the bound.

``--verify-sample N`` then fetches a random sample of N of the warmed URLs
again and reports how many were edge hits -- the job's own proof that the
pages stayed cached.  Standard library only: it runs on a bare runner.
"""

from __future__ import annotations

import argparse
import json
import random
import re
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

ORIGIN = "https://datatalks.club"
SITEMAP_INDEX = f"{ORIGIN}/sitemap.xml"
#: Public documents no sitemap lists that are still fetched cold by readers:
#: the Atom feed is page-cached and edge-cached like a page (intake 3d5da444).
EXTRA_URLS = (f"{ORIGIN}/feed.xml",)
#: Named so the access log's crawler family (``core.redirect_usage``) can tell
#: warm requests from real crawlers.
USER_AGENT = "dtc-edge-warm/1.0 (+https://github.com/DataTalksClub/website)"
#: What browsers and Googlebot send; CloudFront keys compressed copies by it.
ACCEPT_ENCODING = "gzip, deflate, br"
DEFAULT_RATE = 3.0
TIMEOUT_SECONDS = 30
#: Most URLs a path-scoped (post-invalidation) warm fetches.  A content sync
#: that covers a whole family (``/podcast*``: ~430 URLs) still fits; a plan
#: covering every family no longer walks the whole sitemap.
PATH_WARM_MAX_URLS = 500
_LOC = re.compile(r"<loc>\s*([^<\s]+)\s*</loc>")
_EDGE_HIT = frozenset({"hit from cloudfront", "refreshhit from cloudfront"})


@dataclass
class Fetch:
    url: str
    status: int
    cache: str
    seconds: float

    @property
    def edge_hit(self) -> bool:
        return self.cache.lower() in _EDGE_HIT

    @property
    def edge_blocked(self) -> bool:
        # The WAF answers 403 from the edge itself ("Error from cloudfront").
        return self.status == 403 and self.cache.lower().startswith("error")


@dataclass
class Report:
    urls: int = 0
    #: Sitemap URLs the invalidation covered, before the ``--max-urls`` bound.
    requested: int = 0
    fetched: int = 0
    statuses: Counter[int] = field(default_factory=Counter)
    first_pass_hits: int = 0
    stopped: str = ""
    seconds: float = 0.0
    verify_sample: int = 0
    verify_hits: int = 0
    verify_statuses: Counter[int] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        return {
            "urls": self.urls,
            "requested": self.requested or self.urls,
            "skipped_by_bound": max(0, (self.requested or self.urls) - self.urls),
            "fetched": self.fetched,
            "statuses": {str(key): value for key, value in sorted(self.statuses.items())},
            "first_pass_edge_hits": self.first_pass_hits,
            "stopped": self.stopped,
            "seconds": round(self.seconds, 1),
            "verify_sample": self.verify_sample,
            "verify_edge_hits": self.verify_hits,
            "verify_hit_ratio": (
                round(self.verify_hits / self.verify_sample, 4) if self.verify_sample else None
            ),
            "verify_statuses": {
                str(key): value for key, value in sorted(self.verify_statuses.items())
            },
        }


def fetch(url: str) -> Fetch:
    """GET ``url`` as a clean anonymous reader and read the whole body."""

    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Encoding": ACCEPT_ENCODING,
        },
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            response.read()
            status, headers = response.status, response.headers
    except urllib.error.HTTPError as error:
        error.read()
        status, headers = error.code, error.headers
    except (urllib.error.URLError, TimeoutError, OSError):
        return Fetch(url, 0, "", time.monotonic() - started)
    return Fetch(url, status, headers.get("x-cache", "") or "", time.monotonic() - started)


def _text(url: str) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"}
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        return str(response.read().decode("utf-8", "replace"))


def same_site_locations(xml: str) -> list[str]:
    """``<loc>`` values on the canonical origin, without a query or fragment."""

    origin = urlsplit(ORIGIN)
    found: list[str] = []
    for location in _LOC.findall(xml):
        parts = urlsplit(location)
        if (parts.scheme, parts.netloc) == (origin.scheme, origin.netloc) and not (
            parts.query or parts.fragment
        ):
            found.append(location)
    return found


def sitemap_urls(read: Callable[[str], str] = _text) -> list[str]:
    """Every page URL of every child sitemap, de-duplicated, in sitemap order."""

    seen: set[str] = set()
    urls: list[str] = []
    for child in same_site_locations(read(SITEMAP_INDEX)):
        if not urlsplit(child).path.endswith(".xml"):
            continue
        for url in same_site_locations(read(child)):
            if url not in seen:
                seen.add(url)
                urls.append(url)
    return urls


def matches_purged(url: str, patterns: Iterable[str]) -> bool:
    """Whether ``url``'s path is one an invalidation with ``patterns`` dropped."""

    path = urlsplit(url).path or "/"
    for pattern in patterns:
        if pattern.endswith("*"):
            if path.startswith(pattern[:-1]):
                return True
        elif path == pattern:
            return True
    return False


def purged_urls(urls: Iterable[str], patterns: Iterable[str]) -> list[str]:
    """The URLs among ``urls`` that the invalidation ``patterns`` covered, in order."""

    kept = [pattern for pattern in patterns if pattern]
    return [url for url in urls if matches_purged(url, kept)]


def _paced(
    urls: list[str],
    rate: float,
    get: Callable[[str], Fetch],
    sleep: Callable[[float], None],
    *,
    deadline: float | None = None,
) -> Iterable[Fetch]:
    interval = 1.0 / rate if rate > 0 else 0.0
    for index, url in enumerate(urls):
        started = time.monotonic()
        result = get(url)
        yield result
        now = time.monotonic()
        remaining = interval - (now - started)
        # A miss keeps an origin worker busy. Give interactive requests a
        # turn even when that fetch already took longer than the rate limit.
        # Reserve the original cadence for every remaining URL near timeout.
        if deadline is not None and not result.edge_hit and result.seconds >= 0.15:
            spare = deadline - now - (len(urls) - index - 1) * interval
            pause = max(0.20, 0.60 - (now - started))
            remaining = max(remaining, min(pause, spare))
        if remaining > 0:
            sleep(remaining)


def warm(
    urls: list[str],
    *,
    rate: float = DEFAULT_RATE,
    verify_sample: int = 0,
    max_seconds: float = 0.0,
    get: Callable[[str], Fetch] = fetch,
    sleep: Callable[[float], None] = time.sleep,
    seed: int | None = None,
) -> Report:
    report = Report(urls=len(urls))
    started = time.monotonic()
    warmed: list[str] = []
    deadline = started + max_seconds if max_seconds else None
    for result in _paced(urls, rate, get, sleep, deadline=deadline):
        report.fetched += 1
        report.statuses[result.status] += 1
        report.first_pass_hits += int(result.edge_hit)
        if result.status == 200:
            warmed.append(result.url)
        if result.edge_blocked:
            report.stopped = "edge returned 403 (per-IP rate limit); stopped"
            break
        if max_seconds and time.monotonic() - started > max_seconds:
            report.stopped = f"time budget of {max_seconds:.0f} s reached"
            break
    if verify_sample and warmed and not report.stopped:
        sample = random.Random(seed).sample(warmed, min(verify_sample, len(warmed)))
        report.verify_sample = len(sample)
        for result in _paced(sample, rate, get, sleep):
            report.verify_statuses[result.status] += 1
            report.verify_hits += int(result.edge_hit)
            if result.edge_blocked:
                report.stopped = "edge returned 403 during verification; stopped"
                break
    report.seconds = time.monotonic() - started
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--rate", type=float, default=DEFAULT_RATE, help="requests per second")
    parser.add_argument("--verify-sample", type=int, default=0)
    parser.add_argument("--max-seconds", type=float, default=0.0)
    parser.add_argument("--limit", type=int, default=0, help="warm only the first N URLs")
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument(
        "--max-urls",
        type=int,
        default=None,
        help=f"bound on a --paths warm (default {PATH_WARM_MAX_URLS}; 0: no bound)",
    )
    parser.add_argument(
        "--paths",
        default="",
        help="JSON list of invalidated paths (exact or /prefix*); warm only those URLs",
    )
    args = parser.parse_args(argv)
    if not 0 < args.rate <= 5:
        parser.error("--rate must be in (0, 5]: the edge blocks an IP above ~6 per second")
    sitemap_list = sitemap_urls()
    urls = [*sitemap_list, *(url for url in EXTRA_URLS if url not in sitemap_list)]
    if args.paths.strip():
        patterns = json.loads(args.paths)
        if not isinstance(patterns, list) or not all(isinstance(p, str) for p in patterns):
            parser.error("--paths must be a JSON list of strings")
        urls = purged_urls(urls, patterns)
        bound = PATH_WARM_MAX_URLS if args.max_urls is None else args.max_urls
    else:
        bound = args.max_urls or 0
    requested = len(urls)
    if bound:
        urls = urls[:bound]
    if args.limit:
        urls = urls[: args.limit]
    report = warm(
        urls,
        rate=args.rate,
        verify_sample=args.verify_sample,
        max_seconds=args.max_seconds,
        seed=args.seed,
    )
    report.requested = requested
    print(json.dumps(report.as_dict(), sort_keys=True))
    # An invalidation that covered no sitemap URL leaves nothing to warm.
    return 1 if report.stopped.startswith("edge") or (urls and not report.fetched) else 0


if __name__ == "__main__":
    sys.exit(main())
