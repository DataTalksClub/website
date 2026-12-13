"""Scheduled heavy-suite failure & deploy-lag alerting to dev@dtcdev.click (AC4, AC19).

Delivers immediate email alerts to ``dev@dtcdev.click`` through the approved
infrastructure-alert sender ``alerts@dtcdev.click``: the Relay ``ops-alert``
template (``RELAY_OPS_ALERT_API_KEY``) sent with the website client's dedicated
``ops-alerts`` sender id.  The client's default ``hello@datatalks.club`` From is
refused by the dev mailbox ("sender not allowed"), so the sender id is always
sent explicitly.  ``msmtp -a alerts`` on a Contabo/Hetzner host (same sender) is
the fallback when Relay is unreachable.  Maintains a single deduplicated GitHub
tracking issue so heavy regressions never go unnoticed or spam duplicate tickets.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from typing import Any

OPS_ALERT_RECIPIENT = "dev@dtcdev.click"
OPS_ALERT_ENVELOPE_FROM = "alerts@dtcdev.click"
OPS_ALERT_SENDER = f"DTC Alerts <{OPS_ALERT_ENVELOPE_FROM}>"
DEFAULT_RELAY_BASE_URL = "https://relay.datatalks.club"
DEFAULT_ISSUE_TITLE = "[CI] Scheduled heavy regression suite failing"
OPS_TEMPLATE_KEY = "ops-alert"
# Relay sender id of ``DTC Alerts <alerts@dtcdev.click>`` on the website client;
# the only sender the dev mailbox accepts from the site's ops alerts.
OPS_ALERT_RELAY_SENDER_ID = "ops-alerts"


@dataclass(frozen=True)
class EmailResult:
    delivered: bool
    transport: str
    detail: str


def validate_ops_recipient(recipient: str) -> str:
    cleaned = recipient.strip().lower()
    if cleaned != OPS_ALERT_RECIPIENT:
        raise ValueError(
            f"Scheduled CI alerts must target {OPS_ALERT_RECIPIENT!r}, got {recipient!r}"
        )
    return cleaned


def send_via_relay(
    *,
    alert_kind: str,
    alert_summary: str,
    idempotency_key: str,
    recipient: str = OPS_ALERT_RECIPIENT,
    relay_base_url: str = DEFAULT_RELAY_BASE_URL,
    api_key: str,
    sender_id: str = OPS_ALERT_RELAY_SENDER_ID,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
) -> EmailResult:
    target = validate_ops_recipient(recipient)
    if not api_key.strip():
        return EmailResult(False, "relay", "missing_relay_ops_alert_api_key")
    payload = {
        "email": target,
        "template_key": OPS_TEMPLATE_KEY,
        # Relay's name for the sender id; never fall back to the client default.
        "from_email": sender_id,
        "idempotency_key": idempotency_key[:200],
        "context": {
            "user_name": "DTC Ops",
            "alert_kind": alert_kind,
            "alert_summary": alert_summary,
            "site_name": "DataTalks.Club",
        },
    }
    req = urllib.request.Request(
        f"{relay_base_url.rstrip('/')}/api/transactional/send",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {api_key.strip()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urlopen(req, timeout=20) as resp:
            status = getattr(resp, "status", 202)
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        body_snippet = ""
        try:
            raw = exc.read()
            if raw:
                body_snippet = raw.decode("utf-8", errors="replace").strip()[:200]
        except Exception:
            pass
        detail = f"http_{exc.code}" + (f":{body_snippet}" if body_snippet else "")
        return EmailResult(False, "relay", detail)
    except (OSError, ValueError) as exc:
        return EmailResult(False, "relay", f"{type(exc).__name__}:{str(exc)[:200]}")
    if status not in (200, 202):
        return EmailResult(False, "relay", f"unexpected_status_{status}")
    msg_id = str((body.get("message") or {}).get("id", "accepted"))
    return EmailResult(True, "relay", f"message_id={msg_id}")


def _linkify_line(line: str) -> str:
    url_re = re.compile(r'https?://[^\s<>"]+')
    parts: list[str] = []
    pos = 0
    for match in url_re.finditer(line):
        start, end = match.span()
        if start > pos:
            parts.append(html.escape(line[pos:start], quote=False))
        url = match.group(0)
        trailing = ""
        while url and url[-1] in ".,;:!?)":
            if url[-1] == ")" and url.count("(") >= url.count(")"):
                break
            trailing = url[-1] + trailing
            url = url[:-1]
        if url:
            parts.append(
                f'<a href="{html.escape(url, quote=True)}">{html.escape(url, quote=False)}</a>'
            )
        if trailing:
            parts.append(html.escape(trailing, quote=False))
        pos = end
    if pos < len(line):
        parts.append(html.escape(line[pos:], quote=False))
    return "".join(parts)


def plain_text_to_html(text: str) -> str:
    normalized = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not normalized.strip():
        return "<p></p>"
    paragraphs = re.split(r"\n[ \t]*\n+", normalized)
    return "\n".join(
        "<p>" + "<br>".join(_linkify_line(line) for line in para.split("\n")) + "</p>"
        for para in paragraphs
    )


def send_via_msmtp(
    *,
    subject: str,
    body: str,
    recipient: str = OPS_ALERT_RECIPIENT,
    ssh_host: str = "",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> EmailResult:
    target = validate_ops_recipient(recipient)
    msg = EmailMessage()
    msg["To"] = target
    msg["From"] = OPS_ALERT_SENDER
    msg["Subject"] = subject
    msg.set_content(body)
    msg.add_alternative(plain_text_to_html(body), subtype="html")
    mime = msg.as_string()
    cmd = (
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=10",
            ssh_host,
            "sudo",
            "msmtp",
            "-a",
            "alerts",
            "-f",
            OPS_ALERT_ENVELOPE_FROM,
            "--",
            target,
        ]
        if ssh_host
        else [
            "sudo",
            "-n",
            "msmtp",
            "-a",
            "alerts",
            "-f",
            OPS_ALERT_ENVELOPE_FROM,
            "--",
            target,
        ]
    )
    try:
        proc = runner(cmd, input=mime, text=True, capture_output=True, timeout=20, check=False)
    except OSError as exc:
        return EmailResult(False, "msmtp", type(exc).__name__)
    if proc.returncode == 0:
        return EmailResult(True, "msmtp", "sent")
    return EmailResult(False, "msmtp", f"exit_{proc.returncode}")


def deliver_ops_email(
    *,
    alert_kind: str,
    subject: str,
    summary: str,
    idempotency_key: str,
    recipient: str = OPS_ALERT_RECIPIENT,
    relay_base_url: str | None = None,
    api_key: str | None = None,
    msmtp_ssh_host: str | None = None,
    urlopen: Callable[..., Any] = urllib.request.urlopen,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> EmailResult:
    resolved_key = api_key if api_key is not None else os.environ.get("RELAY_OPS_ALERT_API_KEY", "")
    relay_detail = "missing_relay_ops_alert_api_key"
    if resolved_key.strip():
        resolved_url = (
            relay_base_url
            if relay_base_url is not None
            else os.environ.get("RELAY_BASE_URL", DEFAULT_RELAY_BASE_URL)
        )
        res = send_via_relay(
            alert_kind=alert_kind,
            alert_summary=summary,
            idempotency_key=idempotency_key,
            recipient=recipient,
            relay_base_url=resolved_url,
            api_key=resolved_key,
            urlopen=urlopen,
        )
        if res.delivered:
            return res
        relay_detail = res.detail
    ssh_host = (
        msmtp_ssh_host
        if msmtp_ssh_host is not None
        else os.environ.get("OPS_ALERT_MSMTP_SSH_HOST", "")
    )
    msmtp_res = send_via_msmtp(
        subject=subject,
        body=summary,
        recipient=recipient,
        ssh_host=ssh_host,
        runner=runner,
    )
    if msmtp_res.delivered:
        return msmtp_res
    return EmailResult(
        False,
        "none",
        f"relay_and_msmtp_unavailable (relay={relay_detail}, msmtp={msmtp_res.detail})",
    )


def sync_tracking_issue(
    *,
    repository: str,
    failed: bool,
    sha: str,
    run_url: str,
    failed_jobs: Sequence[str],
    issue_title: str = DEFAULT_ISSUE_TITLE,
    drill: bool = False,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> str:
    """Create/comment on the single deduplicated open issue on failure, or close on recovery.

    Drill runs never mutate GitHub issues so repo-watcher notifications never
    reach personal inboxes and drills never leave stale open tracking issues.
    """
    if drill:
        return "skipped:drill"

    def _gh(args: list[str]) -> str:
        if gh_runner is not None:
            return gh_runner(args)
        proc = subprocess.run(
            ["gh", *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc.stdout

    raw_list = _gh(
        [
            "issue",
            "list",
            "--repo",
            repository,
            "--state",
            "open",
            "--search",
            f'"{issue_title}" in:title',
            "--json",
            "number,title",
        ]
    )
    issues = json.loads(raw_list or "[]")
    existing_number: int | None = next(
        (int(item["number"]) for item in issues if item.get("title") == issue_title),
        None,
    )

    if failed:
        jobs_md = "\n".join(f"- `{name}`" for name in failed_jobs) or "- `(unknown job)`"
        drill_note = (
            "\n> Note: triggered by deliberate failure verification drill.\n" if drill else ""
        )
        body = (
            f"Scheduled heavy regression failed on `main`.\n{drill_note}\n"
            f"- **Commit:** `{sha}`\n"
            f"- **Run:** {run_url}\n\n"
            f"### Failed jobs\n{jobs_md}\n"
        )
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".md", delete=False) as tmp:
            tmp.write(body)
            body_path = Path(tmp.name)
        try:
            if existing_number is not None:
                _gh(
                    [
                        "issue",
                        "comment",
                        str(existing_number),
                        "--repo",
                        repository,
                        "--body-file",
                        body_path.as_posix(),
                    ]
                )
                return f"commented:{existing_number}"
            created = _gh(
                [
                    "issue",
                    "create",
                    "--repo",
                    repository,
                    "--title",
                    issue_title,
                    "--body-file",
                    body_path.as_posix(),
                ]
            ).strip()
            return f"created:{created}"
        finally:
            body_path.unlink(missing_ok=True)

    if existing_number is None:
        return "noop:no_open_issue"
    comment = f"Scheduled heavy regression recovered on `main`: {run_url}\nCommit: `{sha}`"
    _gh(
        [
            "issue",
            "close",
            str(existing_number),
            "--repo",
            repository,
            "--comment",
            comment,
        ]
    )
    return f"closed:{existing_number}"


def build_idempotency_key(
    *,
    kind_prefix: str,
    run_id: str,
    sha: str,
    explicit_key: str = "",
    now: datetime | None = None,
) -> str:
    """Build a deterministic Relay idempotency key to prevent duplicate floods on retries."""
    if explicit_key.strip():
        return explicit_key.strip()[:200]
    cleaned_run_id = run_id.strip()
    if cleaned_run_id and cleaned_run_id != "0":
        return f"ci-heavy:{kind_prefix}:{cleaned_run_id}"[:200]
    ts = now or datetime.now(UTC)
    bucket = int(ts.timestamp()) // 300
    return f"ci-heavy:{kind_prefix}:{sha[:12]}:{bucket}"[:200]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", "unknown"))
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "0"))
    parser.add_argument("--run-url", default="")
    parser.add_argument("--status", choices=("failure", "success"), required=True)
    parser.add_argument("--failed-job", action="append", default=[])
    parser.add_argument(
        "--drill", action="store_true", help="Mark alert as deliberate verification drill."
    )
    parser.add_argument(
        "--issue-title",
        default=DEFAULT_ISSUE_TITLE,
        help="Title of the deduplicated GitHub tracking issue.",
    )
    parser.add_argument(
        "--idempotency-key",
        default="",
        help="Optional explicit idempotency key (defaults to deterministic per-run key).",
    )
    parser.add_argument("--skip-issue", action="store_true")
    parser.add_argument("--require-email", action="store_true")
    args = parser.parse_args(argv)

    run_url = args.run_url or f"https://github.com/{args.repository}/actions/runs/{args.run_id}"
    failed = args.status == "failure"
    if args.drill:
        issue_action = "skipped:drill"
    elif args.skip_issue:
        issue_action = "skipped"
    else:
        issue_action = sync_tracking_issue(
            repository=args.repository,
            failed=failed,
            sha=args.sha,
            run_url=run_url,
            failed_jobs=args.failed_job,
            issue_title=args.issue_title,
            drill=args.drill,
        )

    if not failed:
        print(json.dumps({"status": "recovered", "drill": args.drill, "issue": issue_action}))
        return 0

    kind_prefix = "scheduled_heavy_drill" if args.drill else "scheduled_heavy_failure"
    jobs_csv = ", ".join(args.failed_job) if args.failed_job else "heavy-suite"
    idempotency_key = build_idempotency_key(
        kind_prefix=kind_prefix,
        run_id=args.run_id,
        sha=args.sha,
        explicit_key=args.idempotency_key,
    )
    summary = (
        f"Workflow: Scheduled Heavy Regression ({'DRILL' if args.drill else 'FAILURE'})\n"
        f"Repository: {args.repository}\n"
        f"Commit: {args.sha}\n"
        f"Failed jobs: {jobs_csv}\n"
        f"Run: {run_url}\n"
        f"Tracking issue: {issue_action}"
    )
    subject = f"[DTC website CI] {kind_prefix} on {args.sha[:8]} ({jobs_csv})"
    email_res = deliver_ops_email(
        alert_kind=kind_prefix,
        subject=subject,
        summary=summary,
        idempotency_key=idempotency_key,
    )
    print(
        json.dumps(
            {
                "status": "alerted" if email_res.delivered else "email_failed",
                "recipient": OPS_ALERT_RECIPIENT,
                "drill": args.drill,
                "alert_kind": kind_prefix,
                "idempotency_key": idempotency_key,
                "transport": email_res.transport,
                "detail": email_res.detail,
                "issue": issue_action,
            }
        )
    )
    if args.require_email and not email_res.delivered:
        print(f"Failed to deliver ops alert email: {email_res.detail}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
