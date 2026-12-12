"""Watch ``Deploy Website Coolify (Contabo)`` main runs and page dev@ on a red streak.

Alert-triage core 10 gap (2026-12-12): staging/Certify failed on every main
run from ~08:14 while GHCR pulls were broken and prod went stale, but no alert
named it -- dev@ only got symptom mails (host load, unhealthy containers).
The existing prod-lag alert (``check-lag``) stays silent here because nothing
new gets certified, so the streak itself must page.

Fires once per incident to ``dev@dtcdev.click`` through the same path as the
scheduled-heavy alert (Relay ``ops-alert`` template via
``ci.heavy_failure_alert.deliver_ops_email``, msmtp fallback; never to
Alexey) when either:

- the newest completed main runs contain ``--failures-to-alert`` (default 2)
  consecutive failures, or
- no run actually certified anything for ``--max-stale-hours`` (default 2)
  while ``origin/main`` moved past the last certified commit (prod going
  stale with no green in sight).

One incident = one alert: a single deduplicated tracking issue is the latch.
Red + no open issue -> create issue + mail. Red + open issue -> silent
(``already_alerted``), except a mail retry when the first send never
confirmed (body marker ``pending`` -> ``sent``, same idempotency key, so no
duplicate pages). Green + open issue -> close issue + one RECOVERED mail.
The watcher itself never fails the run (exit 0): a broken alerter must not
feed its own streak, and a missed RECOVERED mail must not flap into a new
incident (close happens before the mail; a missed ALERT mail is retried).

Run classification (a bare ``success`` conclusion is not enough: a run that
skipped everything as superseded still concludes success without proving
anything on dev):

- ``green``: conclusion ``success`` AND the run uploaded the
  ``certified-release`` artifact (dev provably served the digest).
- ``red``: conclusion ``failure`` (deploy, certify, or a core gate failed
  after staging was touched; the mail names the failing jobs/steps).
- ``neutral``: cancelled, skipped, or success-without-artifact
  (superseded-skip); streak walks past these.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from ci.heavy_failure_alert import (
    build_idempotency_key,
    deliver_ops_email,
)

WORKFLOW_FILE = "deploy-coolify.yml"
CERTIFIED_ARTIFACT_NAME = "certified-release"
DEPLOY_JOB_NAME = "Build & Deploy Dev (<=1m)"
CERTIFY_JOB_NAME = "Certify Green Release Digest"
WATCH_JOB_NAMES = ("Watch Staging Health",)
ISSUE_TITLE = "[CI] Website staging deploy failing on main"
FAILURES_TO_ALERT = 2
MAX_STALE_HOURS = 2.0
ALERT_KIND = "staging_consecutive_failure"
STALE_KIND = "staging_no_certification"
RECOVERED_KIND = "staging_recovered"
MAIL_PENDING_MARKER = "<!-- staging-watch-mail: pending -->"
MAIL_SENT_MARKER = "<!-- staging-watch-mail: sent -->"


def _gh(
    args: list[str],
    gh_runner: Callable[[list[str]], str] | None,
) -> str:
    if gh_runner is not None:
        return gh_runner(args)
    return subprocess.run(
        ["gh", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout


def recent_main_runs(
    repository: str,
    *,
    limit: int = 20,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> list[dict[str, Any]]:
    raw = _gh(
        [
            "api",
            f"repos/{repository}/actions/workflows/{WORKFLOW_FILE}/runs"
            f"?branch=main&status=completed&per_page={limit}",
        ],
        gh_runner,
    )
    runs = json.loads(raw or "{}").get("workflow_runs") or []
    return [r for r in runs if isinstance(r, dict)]


def main_head_sha(
    repository: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> str:
    raw = _gh(["api", f"repos/{repository}/commits/main?per_page=1"], gh_runner)
    sha = str(json.loads(raw or "{}").get("sha") or "")
    return sha if len(sha) == 40 else ""


def run_has_certified_artifact(
    repository: str,
    run_id: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> bool:
    raw = _gh(
        ["api", f"repos/{repository}/actions/runs/{run_id}/artifacts?per_page=30"],
        gh_runner,
    )
    artifacts = json.loads(raw or "{}").get("artifacts") or []
    return any(
        isinstance(a, dict)
        and not a.get("expired", False)
        and a.get("name") == CERTIFIED_ARTIFACT_NAME
        for a in artifacts
    )


def failed_jobs_of_run(
    repository: str,
    run_id: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> list[str]:
    """Names of failed jobs with their first failed steps (newest failed run, for the mail)."""
    raw = _gh(
        ["api", f"repos/{repository}/actions/runs/{run_id}/jobs?per_page=30"],
        gh_runner,
    )
    jobs = json.loads(raw or "{}").get("jobs") or []
    failed: list[str] = []
    for job in jobs:
        if not isinstance(job, dict) or job.get("conclusion") != "failure":
            continue
        name = str(job.get("name") or "unknown-job")
        if name in WATCH_JOB_NAMES:
            continue
        steps = [
            str(s.get("name") or "?")
            for s in (job.get("steps") or [])
            if isinstance(s, dict) and s.get("conclusion") == "failure"
        ]
        failed.append(f"{name} ({'; '.join(steps[:3])})" if steps else name)
    return failed


def classify(
    repository: str,
    run: dict[str, Any],
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> str:
    conclusion = str(run.get("conclusion") or "")
    if conclusion == "failure":
        return "red"
    if conclusion == "success":
        run_id = str(run.get("id") or "")
        if run_id and run_has_certified_artifact(repository, run_id, gh_runner=gh_runner):
            return "green"
        return "neutral"
    return "neutral"


def evaluate(
    repository: str,
    runs: Sequence[dict[str, Any]],
    *,
    main_head: str,
    now: datetime | None = None,
    failures_to_alert: int = FAILURES_TO_ALERT,
    max_stale_hours: float = MAX_STALE_HOURS,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, Any]:
    """Fold the newest-first run list into a red/green verdict (pure except artifact checks)."""
    current = now or datetime.now(UTC)
    streak = 0
    first_red: dict[str, Any] | None = None
    last_green: dict[str, Any] | None = None
    examined = 0
    for run in runs:
        if examined >= 10:
            break
        status = classify(repository, run, gh_runner=gh_runner)
        if status == "neutral":
            continue
        examined += 1
        if status == "red":
            streak += 1
            if first_red is None:
                first_red = run
        else:
            if last_green is None:
                last_green = run
            break
    newest_verdict = "unknown"
    if last_green is not None:
        newest_verdict = "green"
    elif streak > 0:
        newest_verdict = "red"

    verdict: dict[str, Any] = {
        "newest": newest_verdict,
        "red_streak": streak,
        "red": streak >= failures_to_alert,
        "stale": False,
        "first_red_sha": str((first_red or {}).get("head_sha") or ""),
        "first_red_run_id": str((first_red or {}).get("id") or ""),
        "last_green_sha": str((last_green or {}).get("head_sha") or ""),
        "main_head": main_head,
    }
    if last_green is None and newest_verdict in ("red", "unknown"):
        # Nothing certified in the window: stale when main moved on a while ago.
        newest_time = None
        for run in runs:
            created = str(run.get("created_at") or "")
            try:
                newest_time = datetime.fromisoformat(created.replace("Z", "+00:00"))
                break
            except ValueError:
                continue
        if newest_time is not None:
            age_h = (current - newest_time).total_seconds() / 3600.0
            verdict["hours_since_newest_run"] = round(age_h, 2)
            if age_h > max_stale_hours and (
                not main_head
                or main_head
                not in {
                    str(r.get("head_sha") or "")
                    for r in runs[:3]
                    if classify(repository, r, gh_runner=gh_runner) == "green"
                }
            ):
                verdict["stale"] = True
    if verdict["red"] and first_red is not None:
        verdict["failed_jobs"] = failed_jobs_of_run(
            repository, str(first_red.get("id") or ""), gh_runner=gh_runner
        )
    return verdict


def latch_issue(
    repository: str,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> dict[str, Any] | None:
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
    repository: str,
    *,
    verdict: dict[str, Any],
    run_url: str,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> str:
    condition = "consecutive-failures" if verdict.get("red") else "no-certification-stale"
    jobs_md = "\n".join(f"- `{j}`" for j in verdict.get("failed_jobs", [])) or "- `(see run)`"
    body = (
        f"Website staging is red on `main` ({condition}).\n\n"
        f"- **First failing commit:** `{verdict['first_red_sha']}`\n"
        f"- **Run:** {run_url}\n"
        f"- **Main head:** `{verdict['main_head']}`\n"
        f"- **Last certified:** `{verdict['last_green_sha'] or 'none in window'}`\n\n"
        f"### Failing jobs/steps\n{jobs_md}\n\n{MAIL_PENDING_MARKER}\n"
    )
    with open("/tmp/staging-watch-issue.md", "w", encoding="utf-8") as tmp:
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
    return f"created:{created}"


def mark_mail_sent(
    repository: str,
    issue_number: int,
    *,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> None:
    raw = _gh(["api", f"repos/{repository}/issues/{issue_number}", "--jq", ".body"], gh_runner)
    body = raw if isinstance(raw, str) else ""
    updated = body.replace(MAIL_PENDING_MARKER, MAIL_SENT_MARKER)
    if updated != body:
        _gh(
            [
                "api",
                f"repos/{repository}/issues/{issue_number}",
                "-X",
                "PATCH",
                "-f",
                f"body={updated}",
            ],
            gh_runner,
        )


def close_incident(
    repository: str,
    issue_number: int,
    *,
    sha: str,
    run_url: str,
    gh_runner: Callable[[list[str]], str] | None = None,
) -> str:
    comment = f"Website staging recovered on `main`: {run_url}\nCommit: `{sha}`"
    _gh(
        ["issue", "close", str(issue_number), "--repo", repository, "--comment", comment],
        gh_runner,
    )
    return f"closed:{issue_number}"


def run_watch(
    *,
    repository: str,
    run_id: str,
    run_url: str,
    sha: str,
    failures_to_alert: int = FAILURES_TO_ALERT,
    max_stale_hours: float = MAX_STALE_HOURS,
    drill: bool = False,
    gh_runner: Callable[[list[str]], str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    runs = recent_main_runs(repository, limit=20, gh_runner=gh_runner)
    head = main_head_sha(repository, gh_runner=gh_runner)
    verdict = evaluate(
        repository,
        runs,
        main_head=head,
        now=now,
        failures_to_alert=failures_to_alert,
        max_stale_hours=max_stale_hours,
        gh_runner=gh_runner,
    )
    red = bool(verdict.get("red") or verdict.get("stale"))
    kind = STALE_KIND if (verdict.get("stale") and not verdict.get("red")) else ALERT_KIND

    if drill:
        # Synthetic live test: real mail to dev@, zero GitHub mutations.
        summary = (
            f"[DRILL; no repo changes] Website staging watch self-test\n"
            f"Repository: {repository}\n"
            f"Verdict now: newest={verdict['newest']} red_streak={verdict['red_streak']} "
            f"stale={verdict['stale']}\n"
            f"Run: {run_url}\n"
        )
        res = deliver_ops_email(
            alert_kind="staging_watch_drill",
            subject=f"[DTC website ops] staging watch DRILL on {sha[:8]}",
            summary=summary,
            idempotency_key=f"ci-staging:drill:{run_id or sha[:12]}",
        )
        return {
            "status": "drill_mailed" if res.delivered else "drill_mail_failed",
            "transport": res.transport,
            "detail": res.detail,
            "verdict": verdict,
        }

    issue = latch_issue(repository, gh_runner=gh_runner) if red else None

    if red:
        if issue is None:
            action = open_incident(
                repository, verdict=verdict, run_url=run_url, gh_runner=gh_runner
            )
            try:
                number = int(str(action).split(":")[-1].strip().split("/")[-1])
            except ValueError:
                number = 0
            idempotency_key = (
                f"ci-staging:{number}"
                if number
                else build_idempotency_key(
                    kind_prefix=kind, run_id=run_id, sha=verdict["first_red_sha"] or sha
                )
            )
            failed_md = "\n".join(f"- {j}" for j in verdict.get("failed_jobs", [])) or "- (see run)"
            summary = (
                f"Website staging deploy failing on main ({kind})\n"
                f"Repository: {repository}\n"
                f"First failing commit: {verdict['first_red_sha']}\n"
                f"Red streak: {verdict['red_streak']}\n"
                f"Main head: {verdict['main_head']}\n"
                f"Last certified: {verdict['last_green_sha'] or 'none in window'}\n"
                f"Failing jobs/steps:\n{failed_md}\n"
                f"Run: {run_url}\n"
                f"Tracking issue: {action}"
            )
            res = deliver_ops_email(
                alert_kind=kind,
                subject=f"[DTC website ops] staging red on main ({verdict['first_red_sha'][:8]})",
                summary=summary,
                idempotency_key=idempotency_key,
            )
            if res.delivered and number:
                try:
                    mark_mail_sent(repository, number, gh_runner=gh_runner)
                except Exception:
                    pass
            return {
                "status": "alerted" if res.delivered else "email_failed",
                "transport": res.transport,
                "detail": res.detail,
                "issue": action,
                "verdict": verdict,
            }
        body = str(issue.get("body") or "")
        if MAIL_PENDING_MARKER in body:
            number = int(issue.get("number") or 0)
            res = deliver_ops_email(
                alert_kind=kind,
                subject=f"[DTC website ops] staging red on main ({verdict['first_red_sha'][:8]})",
                summary=(
                    f"Website staging deploy failing on main (retry; first send unconfirmed)\n"
                    f"First failing commit: {verdict['first_red_sha']}\nRun: {run_url}\n"
                ),
                idempotency_key=f"ci-staging:{number}" if number else f"ci-staging:{run_id}",
            )
            if res.delivered and number:
                try:
                    mark_mail_sent(repository, number, gh_runner=gh_runner)
                except Exception:
                    pass
            return {
                "status": "alerted_retry" if res.delivered else "email_failed",
                "transport": res.transport,
                "detail": res.detail,
                "issue": f"open:{number}",
                "verdict": verdict,
            }
        return {
            "status": "already_alerted",
            "issue": f"open:{issue.get('number')}",
            "verdict": verdict,
        }

    # Green (or unknown): recover if the latch is open.
    open_issue = latch_issue(repository, gh_runner=gh_runner)
    if open_issue is None:
        return {"status": "noop_green", "verdict": verdict}
    number = int(open_issue.get("number") or 0)
    action = close_incident(repository, number, sha=sha, run_url=run_url, gh_runner=gh_runner)
    res = deliver_ops_email(
        alert_kind=RECOVERED_KIND,
        subject="[DTC website ops] staging RECOVERED on main",
        summary=(
            f"Website staging deploy green again on main\n"
            f"Repository: {repository}\nCommit: {sha}\nRun: {run_url}\n"
        ),
        idempotency_key=f"ci-staging:{number}:recovered"
        if number
        else f"ci-staging:{run_id}:recovered",
    )
    return {
        "status": "recovered" if res.delivered else "recovered_mail_failed",
        "transport": res.transport,
        "detail": res.detail,
        "issue": action,
        "verdict": verdict,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repository", default=os.environ.get("GITHUB_REPOSITORY", "DataTalksClub/website")
    )
    parser.add_argument("--run-id", default=os.environ.get("GITHUB_RUN_ID", "0"))
    parser.add_argument("--run-url", default="")
    parser.add_argument("--sha", default=os.environ.get("GITHUB_SHA", "unknown"))
    parser.add_argument("--failures-to-alert", type=int, default=FAILURES_TO_ALERT)
    parser.add_argument("--max-stale-hours", type=float, default=MAX_STALE_HOURS)
    parser.add_argument(
        "--drill",
        action="store_true",
        help="Synthetic live test: send a drill-marked mail to dev@ without touching issues.",
    )
    args = parser.parse_args(argv)

    run_url = args.run_url or f"https://github.com/{args.repository}/actions/runs/{args.run_id}"
    try:
        result = run_watch(
            repository=args.repository,
            run_id=args.run_id,
            run_url=run_url,
            sha=args.sha,
            failures_to_alert=args.failures_to_alert,
            max_stale_hours=args.max_stale_hours,
            drill=args.drill,
        )
    except Exception as exc:
        # The watcher never fails the run: log loudly, exit 0.
        print(f"::error::staging watch failed: {type(exc).__name__}: {str(exc)[:300]}")
        print(json.dumps({"status": "watch_error", "error": f"{type(exc).__name__}"}))
        return 0
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
