from __future__ import annotations

import logging
from typing import Any

import pytest
from django.http import HttpResponse, HttpResponsePermanentRedirect, HttpResponseRedirect
from django.test import RequestFactory

from core.redirect_usage import (
    RedirectUsageLoggingMiddleware,
    classify_user_agent,
    extract_referrer_host,
    sanitize_redirect_target,
)


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            ("human", "chrome"),
        ),
        (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
            "(KHTML, like Gecko) Version/18.1 Safari/605.1.15",
            ("human", "safari"),
        ),
        (
            "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0",
            ("human", "firefox"),
        ),
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
            ("human", "edge"),
        ),
        (
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            ("bot", "googlebot"),
        ),
        (
            "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 "
            "(compatible; GoogleOther)",
            ("bot", "googlebot"),
        ),
        (
            "Mozilla/5.0 (compatible; AhrefsBot/7.0; +http://ahrefs.com/robot/)",
            ("bot", "ahrefsbot"),
        ),
        (
            "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; GPTBot/1.2)",
            ("bot", "gptbot"),
        ),
        ("ClaudeBot/1.0; +claudebot@anthropic.com", ("bot", "claudebot")),
        ("curl/8.5.0", ("bot", "http-client")),
        ("python-requests/2.32.3", ("bot", "http-client")),
        ("", ("unknown", "unknown")),
        (None, ("unknown", "unknown")),
    ],
)
def test_classify_user_agent(ua: str | None, expected: tuple[str, str]) -> None:
    assert classify_user_agent(ua) == expected


@pytest.mark.parametrize(
    ("referer", "expected"),
    [
        ("https://www.google.com/search?q=datatalks+mlops&user=secret", "www.google.com"),
        ("https://GitHub.com/DataTalksClub/mlops-zoomcamp", "github.com"),
        ("http://localhost:8000/blog", "localhost"),
        ("", "direct"),
        (None, "direct"),
        ("not-a-url", "direct"),
    ],
)
def test_extract_referrer_host(referer: str | None, expected: str) -> None:
    assert extract_referrer_host(referer) == expected


@pytest.mark.parametrize(
    ("location", "expected"),
    [
        ("/wiki/mlops?utm_source=test#top", "/wiki/mlops"),
        (
            "https://DataTalks.Club/courses/mlops-zoomcamp?token=abc",
            "https://datatalks.club/courses/mlops-zoomcamp",
        ),
        ("", ""),
        (None, ""),
    ],
)
def test_sanitize_redirect_target(location: str | None, expected: str) -> None:
    assert sanitize_redirect_target(location) == expected


def test_middleware_logs_301_without_pii(caplog: pytest.LogCaptureFixture) -> None:
    rf = RequestFactory()
    raw_ua = "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
    request = rf.get(
        "/podwiki/guides/mlops-courses?email=alice@example.com",
        HTTP_HOST="datatalks.club:443",
        HTTP_REFERER="https://github.com/DataTalksClub/mlops-zoomcamp?token=secret",
        HTTP_USER_AGENT=raw_ua,
        REMOTE_ADDR="203.0.113.42",
    )

    def get_response(_req: Any) -> HttpResponsePermanentRedirect:
        return HttpResponsePermanentRedirect("/wiki/mlops?utm_source=legacy")

    middleware = RedirectUsageLoggingMiddleware(get_response)
    with caplog.at_level(logging.INFO, logger="core.redirect_usage"):
        response = middleware(request)

    assert response.status_code == 301
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.message == "redirect_301"
    fields = record.__dict__
    assert fields["event"] == "redirect_301"
    assert fields["host"] == "datatalks.club"
    assert fields["source_path"] == "/podwiki/guides/mlops-courses"
    assert fields["target_path"] == "/wiki/mlops"
    assert fields["method"] == "GET"
    assert fields["referrer_host"] == "github.com"
    assert fields["ua_class"] == "human"
    assert fields["ua_family"] == "firefox"

    serialized = str(record.__dict__)
    assert "203.0.113.42" not in serialized
    assert "alice@example.com" not in serialized
    assert "token=secret" not in serialized
    assert raw_ua not in serialized


def test_middleware_ignores_non_301_responses(caplog: pytest.LogCaptureFixture) -> None:
    rf = RequestFactory()
    request = rf.get("/blog", HTTP_HOST="datatalks.club")

    responses = (
        HttpResponse("ok", status=200),
        HttpResponseRedirect("/login"),
        HttpResponse(status=404),
    )
    for resp in responses:
        caplog.clear()

        def _respond(_req: Any, current: HttpResponse = resp) -> HttpResponse:
            return current

        middleware = RedirectUsageLoggingMiddleware(_respond)
        with caplog.at_level(logging.INFO, logger="core.redirect_usage"):
            middleware(request)
        assert caplog.records == []
