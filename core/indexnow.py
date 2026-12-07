"""IndexNow key verification and post-deploy sitemap ping.

Official protocol: https://www.indexnow.org/documentation

The verification key is supplied via ``settings.INDEXNOW_KEY`` (from the
``INDEXNOW_KEY`` environment variable) and served at ``/<key>.txt`` with the
key itself as the plain-text body.  Post-deploy pings fetch the site's
``/sitemap.xml`` (recursively expanding ``<sitemapindex>`` into child sitemaps,
including ``/sitemaps/academy.xml`` with ``/academy/`` pages and overview PDFs),
diff ``(url, lastmod)`` against the last successfully pinged snapshot in
``core.models.IndexNowPingState``, and POST batches of up to 10,000 changed or
new URLs to ``https://api.indexnow.org/indexnow``.
"""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Official IndexNow key format: 8-128 ASCII alphanumeric or hyphen characters.
INDEXNOW_KEY_PATTERN = re.compile(r"^[A-Za-z0-9-]{8,128}\Z")
MAX_URLS_PER_BATCH = 10_000
DEFAULT_ENDPOINT = "https://api.indexnow.org/indexnow"
DEFAULT_HTTP_TIMEOUT_SECONDS = 20.0
SUCCESS_HTTP_STATUSES = frozenset({200, 202})
USER_AGENT = "DataTalksClub-IndexNow/1.0 (+https://datatalks.club)"

HttpGetFn = Callable[[str, float], tuple[int, bytes]]
HttpPostFn = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]


@dataclass(frozen=True)
class PingResult:
    """Structured outcome of one IndexNow ping attempt."""

    status: str  # "submitted" | "noop" | "dry_run" | "skipped" | "error"
    http_statuses: tuple[int, ...] = ()
    submitted_count: int = 0
    total_sitemap_urls: int = 0
    error: str = ""


def is_valid_key(key: str) -> bool:
    """Return whether ``key`` matches the official IndexNow key grammar."""

    return bool(key and INDEXNOW_KEY_PATTERN.match(key))


def configured_key() -> str:
    """Return the validated IndexNow key from Django settings, or ``""``."""

    raw = str(getattr(settings, "INDEXNOW_KEY", "") or "").strip()
    return raw if is_valid_key(raw) else ""


def key_matches(candidate: str, configured: str | None = None) -> bool:
    """Constant-time check of a requested key path against the configured key."""

    expected = (
        configured_key() if configured is None else (configured if is_valid_key(configured) else "")
    )
    if not expected or not is_valid_key(candidate):
        return False
    return hmac.compare_digest(candidate, expected)


def key_location(origin: str, key: str) -> str:
    """Build the canonical ``keyLocation`` URL at the site root."""

    return f"{origin.rstrip('/')}/{key}.txt"


def _default_get(url: str, timeout: float) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/xml, text/plain, */*"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), response.read()
    except urllib.error.HTTPError as error:
        body = error.read() if error.fp is not None else b""
        return int(error.code), body


def _default_post(
    url: str,
    payload: bytes,
    headers: dict[str, str],
    timeout: float,
) -> tuple[int, str]:
    request = urllib.request.Request(url, data=payload, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read(512).decode("utf-8", errors="replace").strip()
            return int(response.status), body
    except urllib.error.HTTPError as error:
        body = (
            error.read(512).decode("utf-8", errors="replace").strip()
            if error.fp is not None
            else ""
        )
        return int(error.code), body


def _local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def parse_sitemap_xml(xml_bytes: bytes) -> tuple[list[str], list[tuple[str, str]]]:
    """Parse a sitemap XML document into ``(child_sitemaps, url_entries)``.

    Each entry in ``url_entries`` is ``(loc, lastmod)`` where ``lastmod`` is
    ``""`` when absent.
    """

    root = ET.fromstring(xml_bytes)
    root_tag = _local_tag(root.tag)
    child_sitemaps: list[str] = []
    url_entries: list[tuple[str, str]] = []

    if root_tag == "sitemapindex":
        for child in root:
            if _local_tag(child.tag) != "sitemap":
                continue
            for field in child:
                if _local_tag(field.tag) == "loc" and field.text:
                    loc = field.text.strip()
                    if loc:
                        child_sitemaps.append(loc)
    elif root_tag == "urlset":
        for child in root:
            if _local_tag(child.tag) != "url":
                continue
            loc = ""
            lastmod = ""
            for field in child:
                name = _local_tag(field.tag)
                if name == "loc" and field.text:
                    loc = field.text.strip()
                elif name == "lastmod" and field.text:
                    lastmod = field.text.strip()
            if loc:
                url_entries.append((loc, lastmod))
    return child_sitemaps, url_entries


def collect_sitemap_urls(
    sitemap_url: str,
    *,
    allowed_host: str,
    fetcher: HttpGetFn = _default_get,
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    max_sitemaps: int = 50,
) -> dict[str, str]:
    """Recursively fetch a sitemap index / urlset and return ``{url: lastmod}``."""

    collected: dict[str, str] = {}
    queue: list[str] = [sitemap_url]
    visited: set[str] = set()

    while queue and len(visited) < max_sitemaps:
        current_url = queue.pop(0)
        if current_url in visited:
            continue
        visited.add(current_url)

        status, body = fetcher(current_url, timeout_seconds)
        if status != 200:
            raise RuntimeError(f"Sitemap fetch failed: {current_url} returned HTTP {status}")

        child_sitemaps, url_entries = parse_sitemap_xml(body)
        for child in child_sitemaps:
            if child not in visited and urlparse(child).hostname == allowed_host:
                queue.append(child)
        for loc, lastmod in url_entries:
            if urlparse(loc).hostname != allowed_host:
                continue
            if loc not in collected or (lastmod and not collected[loc]):
                collected[loc] = lastmod

    return collected


def diff_urls(current: dict[str, str], previous: dict[str, str]) -> list[str]:
    """Return URLs that are new or whose ``lastmod`` changed since ``previous``."""

    return [
        url for url, lastmod in current.items() if url not in previous or previous[url] != lastmod
    ]


def wait_for_key_file(
    url: str,
    expected_key: str,
    *,
    timeout_seconds: float = 90.0,
    interval_seconds: float = 3.0,
    fetcher: HttpGetFn = _default_get,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Poll the public key file URL until it serves ``expected_key`` with HTTP 200."""

    deadline = time.monotonic() + max(timeout_seconds, 0.0)
    while True:
        try:
            status, body = fetcher(url, min(10.0, max(timeout_seconds, 1.0)))
            if status == 200 and body.decode("utf-8", errors="replace").strip() == expected_key:
                return True
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return False
        sleep_fn(interval_seconds)


def submit_batch(
    *,
    endpoint: str,
    host: str,
    key: str,
    key_url: str,
    urls: list[str],
    timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    poster: HttpPostFn = _default_post,
) -> tuple[int, str]:
    """POST one IndexNow batch (up to 10,000 URLs) and return ``(status, body)``."""

    payload = json.dumps(
        {
            "host": host,
            "key": key,
            "keyLocation": key_url,
            "urlList": urls,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": USER_AGENT,
    }
    return poster(endpoint, payload, headers, timeout_seconds)


def ping_indexnow(
    *,
    origin: str | None = None,
    key: str | None = None,
    endpoint: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    wait_for_key: bool = False,
    wait_timeout: float = 90.0,
    fetcher: HttpGetFn = _default_get,
    poster: HttpPostFn = _default_post,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> PingResult:
    """Diff the live sitemap against the last ping and POST changed URLs to IndexNow.

    Never raises on network, XML, or IndexNow API errors: failures are logged
    and returned as ``PingResult(status="error", ...)`` so deploys never break.
    """

    from core.models import IndexNowPingState

    resolved_key = (
        configured_key() if key is None else (key.strip() if is_valid_key(key.strip()) else "")
    )
    if not resolved_key:
        logger.info("indexnow_ping_skipped reason=key_not_configured")
        return PingResult(status="skipped", error="INDEXNOW_KEY is not configured or invalid")

    resolved_origin = str(
        origin or getattr(settings, "CANONICAL_ORIGIN", "https://datatalks.club") or ""
    ).rstrip("/")
    parsed_origin = urlparse(resolved_origin)
    host = (parsed_origin.hostname or "").lower()
    if not host:
        logger.warning("indexnow_ping_error reason=invalid_origin origin=%s", resolved_origin)
        return PingResult(status="error", error=f"Invalid origin: {resolved_origin}")

    resolved_endpoint = (
        endpoint or getattr(settings, "INDEXNOW_ENDPOINT", DEFAULT_ENDPOINT) or DEFAULT_ENDPOINT
    ).strip()
    key_url = key_location(resolved_origin, resolved_key)
    sitemap_url = f"{resolved_origin}/sitemap.xml"

    if wait_for_key and not wait_for_key_file(
        key_url,
        resolved_key,
        timeout_seconds=wait_timeout,
        fetcher=fetcher,
        sleep_fn=sleep_fn,
    ):
        message = f"Key file {key_url} did not return HTTP 200 within {wait_timeout:.0f}s"
        logger.warning("indexnow_ping_error reason=key_not_live detail=%s", message)
        return PingResult(status="error", error=message)

    try:
        current_urls = collect_sitemap_urls(
            sitemap_url,
            allowed_host=host,
            fetcher=fetcher,
        )
    except Exception as error:
        logger.warning(
            "indexnow_ping_error reason=sitemap_fetch_failed exception_type=%s detail=%s",
            type(error).__name__,
            str(error),
        )
        return PingResult(status="error", error=str(error))

    if not current_urls:
        logger.info("indexnow_ping_skipped reason=empty_sitemap host=%s", host)
        return PingResult(status="noop", total_sitemap_urls=0)

    state_row = IndexNowPingState.objects.filter(host=host).first()
    previous_urls: dict[str, str] = (
        dict(state_row.url_lastmods)
        if state_row is not None and isinstance(state_row.url_lastmods, dict)
        else {}
    )
    changed_urls = list(current_urls.keys()) if force else diff_urls(current_urls, previous_urls)
    if not changed_urls:
        logger.info(
            "indexnow_ping_noop host=%s total_sitemap_urls=%d",
            host,
            len(current_urls),
        )
        return PingResult(status="noop", total_sitemap_urls=len(current_urls))

    if dry_run:
        logger.info(
            "indexnow_ping_dry_run host=%s changed_urls=%d total_sitemap_urls=%d",
            host,
            len(changed_urls),
            len(current_urls),
        )
        return PingResult(
            status="dry_run",
            submitted_count=len(changed_urls),
            total_sitemap_urls=len(current_urls),
        )

    statuses: list[int] = []
    submitted_urls: list[str] = []
    merged_state = dict(previous_urls)
    error_message = ""

    for start in range(0, len(changed_urls), MAX_URLS_PER_BATCH):
        batch = changed_urls[start : start + MAX_URLS_PER_BATCH]
        try:
            http_status, body_snippet = submit_batch(
                endpoint=resolved_endpoint,
                host=host,
                key=resolved_key,
                key_url=key_url,
                urls=batch,
                poster=poster,
            )
        except Exception as error:
            error_message = f"{type(error).__name__}: {error}"
            logger.warning(
                "indexnow_ping_batch_failed host=%s batch_size=%d error=%s",
                host,
                len(batch),
                error_message,
            )
            break

        statuses.append(http_status)
        if http_status in SUCCESS_HTTP_STATUSES:
            submitted_urls.extend(batch)
            for url in batch:
                merged_state[url] = current_urls[url]
            logger.info(
                "indexnow_ping_batch_succeeded host=%s http_status=%d batch_size=%d",
                host,
                http_status,
                len(batch),
            )
        else:
            error_message = (
                f"HTTP {http_status}: {body_snippet}" if body_snippet else f"HTTP {http_status}"
            )
            logger.warning(
                "indexnow_ping_batch_rejected host=%s http_status=%d batch_size=%d body=%s",
                host,
                http_status,
                len(batch),
                body_snippet,
            )
            break

    if submitted_urls:
        # Prune URLs removed from the sitemap only when all batches succeeded.
        final_state = (
            {url: current_urls[url] for url in current_urls} if not error_message else merged_state
        )
        with transaction.atomic():
            IndexNowPingState.objects.update_or_create(
                host=host,
                defaults={
                    "url_lastmods": final_state,
                    "last_pinged_at": timezone.now(),
                    "last_http_status": statuses[-1],
                    "last_url_count": len(submitted_urls),
                },
            )

    if error_message:
        return PingResult(
            status="error",
            http_statuses=tuple(statuses),
            submitted_count=len(submitted_urls),
            total_sitemap_urls=len(current_urls),
            error=error_message,
        )

    return PingResult(
        status="submitted",
        http_statuses=tuple(statuses),
        submitted_count=len(submitted_urls),
        total_sitemap_urls=len(current_urls),
    )
