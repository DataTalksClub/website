"""Watch the production mail canary from outside the host and page dev@ once per incident.

The website sends one large (above 16 KB) transactional mail through Relay
every hour and publishes the verdict at ``/health/mail-canary``
(``core/mail_canary.py``).  The site cannot report a broken mail path through
that same path: on 16-18 December 2026 the ops alerts died with the mail they
were about.  This watcher runs on a GitHub runner, reads the verdict over
public HTTPS and alerts through ``send_notice`` (the one place to switch the
channel): today the ops mail of the CI alerts
(``ci.heavy_failure_alert.deliver_ops_email``: Relay with the CI's own key
from the runner, msmtp straight to SES when Relay is unreachable; only ever
to ``dev@dtcdev.click``), plus the tracking issue itself.

One incident = one alert.  A single deduplicated tracking issue is the latch:

- ``failing`` or ``stale`` and no open issue: open the issue and mail once;
- still red with the issue open: silent, except one mail retry when the
  first send never confirmed (body marker ``pending`` -> ``sent``);
- ``ok`` with the issue open: close it and mail RECOVERED once;
- anything else (``disabled``, ``unknown``, the site unreachable or answering
  garbage): no change.  A down site is the uptime alerts' job, and a verdict
  the watcher cannot read must neither open nor close an incident.

``stale`` means the canary job itself stopped (no verdict for 100 minutes).
The watcher never fails its run: a broken alerter must not page about itself.
"""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from ci.heavy_failure_alert import EmailResult, deliver_ops_email
from ci.staging_watch import _gh

DEFAULT_URL = "https://datatalks.club/health/mail-canary"
ISSUE_TITLE = "[Ops] Production mail canary failing"
ALERT_KIND = "mail_canary_failing"
STALE_KIND = "mail_canary_stale"
RECOVERED_KIND = "mail_canary_recovered"
MAIL_PENDING_MARKER = "<!-- mail-canary-watch-mail: pending -->"
MAIL_SENT_MARKER = "<!-- mail-canary-watch-mail: sent -->"
RED = frozenset({"failing", "stale"})
RUNBOOK = "_docs/runbooks/mail-canary.md"
_FIELDS = (
    "status",
    "stage",
    "reason",
    "http_status",
    "delivery_state",
    "relay_status",
    "canary",
    "read_back_canary",
    "checked_at",
)

GhRunner = Callable[[list[str]], str]


def send_notice(*, kind: str, subject: str, summary: str, key: str) -> EmailResult:
    """The alert channel.  Switch it here and nowhere else."""

    return deliver_ops_email(alert_kind=kind, subject=subject, summary=summary, idempotency_key=key)


def fetch_report(
    url: str = DEFAULT_URL, *, urlopen: Callable[..., Any] = urllib.request.urlopen
) -> dict[str, Any] | None:
    """The site's canary verdict, or ``None`` when it cannot be read."""

    request = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "dtc-mail-canary-watch"}
    )
    try:
        with urlopen(request, timeout=20) as response:
            document = json.loads(response.read().decode("utf-8") or "null")
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or not isinstance(document.get("status"), str):
        return None
    return document


def describe(report: dict[str, Any]) -> str:
    """The verdict as mail and issue lines: codes only, bounded, one per line."""

    lines = []
    for name in _FIELDS:
        value = report.get(name)
        if value in (None, ""):
            continue
        lines.append(f"{name}: {str(value)[:120]}")
    return "\n".join(lines)


def headline(report: dict[str, Any]) -> str:
    if report.get("status") == "stale":
        return "the canary job stopped running"
    status = report.get("http_status")
    reason = str(report.get("reason") or "unknown")[:80]
    stage = str(report.get("stage") or "send")[:20]
    return f"{stage}: " + (f"HTTP {status} {reason}" if status else reason)


def latch_issue(repository: str, *, gh_runner: GhRunner | None = None) -> dict[str, Any] | None:
    raw = _gh(
        [
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "open",
            "--search",
            f'"{ISSUE_TITLE}" in:title',
            "--json",
            "number,title,body",
        ],
        gh_runner,
    )
    for item in json.loads(raw or "[]"):
        if isinstance(item, dict) and item.get("title") == ISSUE_TITLE:
            return item
    return None


def open_incident(
    repository: str, *, report: dict[str, Any], run_url: str, gh_runner: GhRunner | None = None
) -> int:
    body = (
        f"The production mail canary is red: {headline(report)}.\n\n"
        f"```\n{describe(report)}\n```\n\n"
        "Large Relay requests from the production host may be refused, so score mails, "
        "reminders and announcements may be dying.\n\n"
        f"- **Runbook:** `{RUNBOOK}`\n- **Run:** {run_url}\n\n{MAIL_PENDING_MARKER}\n"
    )
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
        tmp.write(body)
        path = tmp.name
    try:
        created = _gh(
            ["issue", "create", "--repo", repository, "--title", ISSUE_TITLE, "--body-file", path],
            gh_runner,
        ).strip()
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    try:
        return int(created.rstrip("/").split("/")[-1])
    except ValueError:
        return 0


def mark_mail_sent(repository: str, number: int, *, gh_runner: GhRunner | None = None) -> None:
    body = _gh(["api", f"repos/{repository}/issues/{number}", "--jq", ".body"], gh_runner)
    updated = body.replace(MAIL_PENDING_MARKER, MAIL_SENT_MARKER)
    if updated != body:
        _gh(
            ["api", f"repos/{repository}/issues/{number}", "-X", "PATCH", "-f", f"body={updated}"],
            gh_runner,
        )


def _alert(
    repository: str,
    *,
    report: dict[str, Any],
    number: int,
    run_id: str,
    run_url: str,
    retry: bool,
    gh_runner: GhRunner | None,
) -> dict[str, Any]:
    kind = STALE_KIND if report.get("status") == "stale" else ALERT_KIND
    note = " (retry; first send unconfirmed)" if retry else ""
    result = send_notice(
        kind=kind,
        subject=f"[DTC website ops] production mail canary FAILING: {headline(report)}",
        summary=(
            f"Production mail canary is red{note}: {headline(report)}\n"
            f"{describe(report)}\n"
            "Large Relay requests from the production host may be refused: check the Relay "
            "trusted-caller IP sets first.\n"
            f"Runbook: {RUNBOOK}\nRun: {run_url}\n"
            f"Tracking issue: https://github.com/{repository}/issues/{number}"
        ),
        key=f"mail-canary:{number}" if number else f"mail-canary:run-{run_id}",
    )
    if result.delivered and number:
        try:
            mark_mail_sent(repository, number, gh_runner=gh_runner)
        except Exception:
            pass
    status = ("alerted_retry" if retry else "alerted") if result.delivered else "email_failed"
    return {
        "status": status,
        "transport": result.transport,
        "detail": result.detail,
        "issue": number,
    }


def run_watch(
    *,
    repository: str,
    run_id: str,
    run_url: str,
    url: str = DEFAULT_URL,
    drill: bool = False,
    gh_runner: GhRunner | None = None,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> dict[str, Any]:
    report = fetch_report(url, urlopen=urlopen)
    verdict = str((report or {}).get("status") or "unreadable")

    if drill:
        # Synthetic live test: real mail to dev@, zero GitHub mutations.
        result = send_notice(
            kind="mail_canary_watch_drill",
            subject="[DTC website ops] mail canary watch DRILL",
            summary=(
                "[DRILL; no repo changes] Production mail canary watch self-test\n"
                f"Verdict now: {verdict}\n{describe(report or {})}\nRun: {run_url}\n"
            ),
            key=f"mail-canary:drill:{run_id}",
        )
        return {
            "status": "drill_mailed" if result.delivered else "drill_mail_failed",
            "transport": result.transport,
            "detail": result.detail,
            "verdict": verdict,
        }

    if report is None or (verdict not in RED and verdict != "ok"):
        return {"status": "noop_neutral", "verdict": verdict}

    issue = latch_issue(repository, gh_runner=gh_runner)
    if verdict in RED:
        if issue is None:
            number = open_incident(repository, report=report, run_url=run_url, gh_runner=gh_runner)
            outcome = _alert(
                repository,
                report=report,
                number=number,
                run_id=run_id,
                run_url=run_url,
                retry=False,
                gh_runner=gh_runner,
            )
        elif MAIL_PENDING_MARKER in str(issue.get("body") or ""):
            outcome = _alert(
                repository,
                report=report,
                number=int(issue.get("number") or 0),
                run_id=run_id,
                run_url=run_url,
                retry=True,
                gh_runner=gh_runner,
            )
        else:
            outcome = {"status": "already_alerted", "issue": issue.get("number")}
        return outcome | {"verdict": verdict}

    if issue is None:
        return {"status": "noop_green", "verdict": verdict}
    number = int(issue.get("number") or 0)
    # Close before mailing: a missed RECOVERED mail must not reopen the incident.
    _gh(
        [
            "issue",
            "close",
            str(number),
            "--repo",
            repository,
            "--comment",
            f"The production mail canary is green again: {run_url}\n\n```\n{describe(report)}\n```",
        ],
        gh_runner,
    )
    result = send_notice(
        kind=RECOVERED_KIND,
        subject="[DTC website ops] production mail canary RECOVERED",
        summary=(
            "Production mail canary is green again: a large mail was accepted by Relay.\n"
            f"{describe(report)}\nRun: {run_url}\n"
        ),
        key=f"mail-canary:{number}:recovered",
    )
    return {
        "status": "recovered" if result.delivered else "recovered_mail_failed",
        "transport": result.transport,
        "detail": result.detail,
        "issue": number,
        "verdict": verdict,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "0"))
    parser.add_argument("--run-url", default="")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument(
        "--drill",
        action="store_true",
        help="Synthetic live test: send a drill-marked mail to dev@ without touching issues.",
    )
    args = parser.parse_args(argv)
    run_url = args.run_url or f"https://github.com/{args.repository}/actions/runs/{args.run_id}"
    try:
        outcome = run_watch(
            repository=args.repository,
            run_id=args.run_id,
            run_url=run_url,
            url=args.url,
            drill=args.drill,
        )
    except Exception as error:
        # Never fail the run: the next 15-minute tick tries again.
        outcome = {"status": "watch_error", "error_type": type(error).__name__}
    print(json.dumps(outcome, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
