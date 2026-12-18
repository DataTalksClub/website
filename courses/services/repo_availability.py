"""Check whether submitted project repositories are still publicly reachable.

The GitHub REST API is not used (its shared rate limit is routinely
exhausted). A repository is probed anonymously, one request per repository at
a gentle rate:

* an HTTPS ``HEAD`` on the repository page with a browser User-Agent, or
* ``git ls-remote --heads`` with prompts and stored credentials disabled.

Anonymous GitHub answers a deleted repository and a private one identically
(HTTP 404; git asks for a username), so both are ``not_found``. ``private``
is kept for the explicit answers: 401 (sign-in required) and 451 (blocked for
legal reasons). A network error, a timeout, a rate limit (429) or a server
error is ``unknown`` -- never ``not_found``.

A repository becomes ``not_found``/``private`` only after two failed checks at
least :data:`CONFIRM_AFTER` apart (``repo_status_failed_at`` holds the first
one); a single failed check leaves the stored status alone. One status is kept
per repository: every submission of the same ``owner/name`` is updated
together.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

import requests
from django.db.models import Q
from django.utils import timezone

from courses.models.project import UNAVAILABLE_REPO_STATUSES, ProjectSubmission, RepoStatus

#: A failed check is confirmed by a second failed check at least this much later.
CONFIRM_AFTER = timedelta(hours=1)
#: Every repository is checked again once its last check is this old.
RECHECK_AFTER = timedelta(days=7)
#: Pause between two requests to GitHub.
DEFAULT_DELAY_SECONDS = 1.0
REQUEST_TIMEOUT_SECONDS = 15
BROWSER_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_GITHUB_HOSTS = {"github.com", "www.github.com"}
_FAILED = {RepoStatus.NOT_FOUND, RepoStatus.PRIVATE}


@dataclass(frozen=True)
class Probe:
    """One check's answer: the status it points to and a short reason."""

    status: RepoStatus
    detail: str


def repo_slug(github_link: str) -> str:
    """The ``owner/name`` of a GitHub repository URL (case kept), or ``""``."""

    try:
        parsed = urlsplit(github_link.strip())
    except ValueError:
        return ""
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in _GITHUB_HOSTS:
        return ""
    parts = [part for part in unquote(parsed.path).strip("/").split("/") if part]
    if len(parts) < 2:
        return ""
    name = parts[1].removesuffix(".git").removesuffix(".GIT")
    return f"{parts[0]}/{name}" if name else ""


def classify_http(status_code: int | None, final_url: str = "") -> Probe:
    """Classify the answer to an anonymous ``HEAD`` of a repository page.

    ``status_code`` is ``None`` when no answer arrived (network error).
    """

    if status_code is None:
        return Probe(RepoStatus.UNKNOWN, "no response")
    if status_code == 200:
        path = urlsplit(final_url).path if final_url else ""
        if path.rstrip("/") in {"/login", "/session"}:
            return Probe(RepoStatus.PRIVATE, "redirected to sign-in")
        return Probe(RepoStatus.AVAILABLE, "200")
    if status_code == 404:
        return Probe(RepoStatus.NOT_FOUND, "404 (deleted, renamed away or private)")
    if status_code in {401, 451}:
        return Probe(RepoStatus.PRIVATE, str(status_code))
    # 403 and 429 are what GitHub's abuse protection and rate limiting answer;
    # 5xx is GitHub having a bad minute. None of them says the repository is gone.
    return Probe(RepoStatus.UNKNOWN, str(status_code))


_GIT_MISSING_MARKERS = (
    "repository not found",
    "could not read username",
    "authentication failed",
    "terminal prompts disabled",
)


def classify_git(returncode: int | None, stderr: str) -> Probe:
    """Classify ``git ls-remote`` run anonymously against a repository.

    ``returncode`` is ``None`` when git did not finish (timeout). GitHub asks
    an anonymous client for credentials both for a private repository and for
    one that does not exist, so either answer is ``not_found``.
    """

    if returncode is None:
        return Probe(RepoStatus.UNKNOWN, "git timed out")
    if returncode == 0:
        return Probe(RepoStatus.AVAILABLE, "git ls-remote ok")
    text = stderr.lower()
    if "429" in text or "rate limit" in text or "too many requests" in text:
        return Probe(RepoStatus.UNKNOWN, "git rate limited")
    if "451" in text:
        return Probe(RepoStatus.PRIVATE, "git 451")
    if any(marker in text for marker in _GIT_MISSING_MARKERS):
        return Probe(RepoStatus.NOT_FOUND, "git: repository not found or private")
    return Probe(RepoStatus.UNKNOWN, "git error")


def probe_http(slug: str, session: requests.Session | None = None) -> Probe:
    client = session or requests
    try:
        response = client.head(
            f"https://github.com/{slug}",
            headers={"User-Agent": BROWSER_USER_AGENT, "Accept": "text/html"},
            allow_redirects=True,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except requests.RequestException as exc:
        return Probe(RepoStatus.UNKNOWN, f"network error: {type(exc).__name__}")
    return classify_http(response.status_code, response.url)


def probe_git(slug: str) -> Probe:
    git = shutil.which("git")
    if git is None:
        return Probe(RepoStatus.UNKNOWN, "git not installed")
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
    }
    try:
        completed = subprocess.run(  # noqa: S603 - fixed argv, slug is not a shell string
            [git, "-c", "credential.helper=", "ls-remote", "--heads", f"https://github.com/{slug}"],
            capture_output=True,
            text=True,
            timeout=REQUEST_TIMEOUT_SECONDS * 2,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return classify_git(None, "")
    return classify_git(completed.returncode, completed.stderr)


def probe(slug: str, session: requests.Session | None = None) -> Probe:
    """Default probe: HTTPS HEAD of the repository page."""

    return probe_http(slug, session)


def confirm_probe(slug: str, session: requests.Session | None = None) -> Probe:
    """A second, independent probe for a failure: git when installed, else HTTPS."""

    if shutil.which("git") is not None:
        result = probe_git(slug)
        if result.status != RepoStatus.UNKNOWN:
            return result
    return probe_http(slug, session)


@dataclass
class RepoGroup:
    """Every submission of one repository, with the state they share."""

    slug: str
    submissions: list[ProjectSubmission] = field(default_factory=list)

    @property
    def status(self) -> str:
        statuses = {row.repo_status for row in self.submissions}
        for status in (RepoStatus.NOT_FOUND, RepoStatus.PRIVATE, RepoStatus.AVAILABLE):
            if status in statuses:
                return status
        return RepoStatus.UNKNOWN

    @property
    def checked_at(self) -> datetime | None:
        """The oldest check across the group; ``None`` if any row was never checked."""

        values = [row.repo_status_checked_at for row in self.submissions]
        if any(value is None for value in values):
            return None
        return min(value for value in values if value is not None)

    @property
    def failed_at(self) -> datetime | None:
        values = [
            row.repo_status_failed_at for row in self.submissions if row.repo_status_failed_at
        ]
        return min(values) if values else None


def repo_groups(submissions: Iterable[ProjectSubmission] | None = None) -> list[RepoGroup]:
    """Group submissions by repository (case-insensitive); non-GitHub links are skipped."""

    if submissions is None:
        submissions = (
            ProjectSubmission.objects.exclude(github_link="")
            .exclude(github_link__isnull=True)
            .only(
                "id",
                "github_link",
                "repo_status",
                "repo_status_checked_at",
                "repo_status_failed_at",
            )
            .order_by("id")
        )
    groups: dict[str, RepoGroup] = {}
    for submission in submissions:
        slug = repo_slug(submission.github_link)
        if not slug:
            continue
        groups.setdefault(slug.lower(), RepoGroup(slug)).submissions.append(submission)
    return list(groups.values())


def due_groups(groups: list[RepoGroup], now: datetime) -> list[RepoGroup]:
    """Groups to check now, most urgent first.

    A pending failure at least :data:`CONFIRM_AFTER` old comes first (its
    confirming check), then never-checked repositories, then the ones whose
    last check is older than :data:`RECHECK_AFTER`, oldest first.
    """

    confirmations = [
        group
        for group in groups
        if group.failed_at is not None and now - group.failed_at >= CONFIRM_AFTER
    ]
    confirming = {id(group) for group in confirmations}
    stale = [
        group
        for group in groups
        if id(group) not in confirming
        and (group.checked_at is None or now - group.checked_at >= RECHECK_AFTER)
    ]
    epoch = datetime.min.replace(tzinfo=now.tzinfo)
    confirmations.sort(key=lambda group: group.failed_at or epoch)
    stale.sort(key=lambda group: group.checked_at or epoch)
    return confirmations + stale


def record(group: RepoGroup, result: Probe, now: datetime, *, confirmed: bool = False) -> str:
    """Store one check's result on every submission of the group.

    Returns the group's stored status afterwards. ``confirmed`` marks a
    failure that is itself the second check (the end-of-run re-check).
    """

    current = group.status
    failed_at = group.failed_at
    status: str
    if result.status == RepoStatus.AVAILABLE:
        status, failed_at = RepoStatus.AVAILABLE, None
    elif result.status == RepoStatus.UNKNOWN:
        status = current  # A network error never changes what is known.
    elif current in _FAILED:
        status, failed_at = result.status, None  # Already confirmed gone; keep it so.
    elif confirmed or (failed_at is not None and now - failed_at >= CONFIRM_AFTER):
        status, failed_at = result.status, None
    else:
        status, failed_at = current, failed_at or now
    ids = [row.pk for row in group.submissions]
    ProjectSubmission.objects.filter(pk__in=ids).update(
        repo_status=status, repo_status_checked_at=now, repo_status_failed_at=failed_at
    )
    for row in group.submissions:
        row.repo_status = status
        row.repo_status_checked_at = now
        row.repo_status_failed_at = failed_at
    return status


@dataclass
class CheckReport:
    checked: int = 0
    confirmed_now: int = 0
    probes: dict[str, int] = field(default_factory=dict)
    stopped_early: bool = False


def check_repositories(
    *,
    check_all: bool = False,
    limit: int | None = None,
    delay: float = DEFAULT_DELAY_SECONDS,
    max_seconds: float | None = None,
    confirm_now: bool = False,
    probe_fn: Callable[[str], Probe] | None = None,
    confirm_fn: Callable[[str], Probe] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    log: Callable[[str], None] | None = None,
    heartbeat: Callable[[], None] | None = None,
) -> CheckReport:
    """Check due repositories (or all of them) and store the results.

    ``confirm_now`` re-checks, at the end of the run, every repository whose
    check failed in this run, and confirms the failure if the second probe
    fails too (the first-run substitute for waiting an hour).

    ``heartbeat`` is called after every probe.  The hourly worker batch may
    run for ``BATCH_SECONDS`` (180 s) inside one ``jobs_worker`` tick, twice
    the 90 s heartbeat limit, so the worker passes its liveness touch here;
    each probe is bounded by its own request timeout.
    """

    session = requests.Session()
    first = probe_fn or (lambda slug: probe(slug, session))
    second = confirm_fn or (lambda slug: confirm_probe(slug, session))
    now = timezone.now()
    groups = repo_groups()
    queue = groups if check_all else due_groups(groups, now)
    if limit is not None:
        queue = queue[:limit]
    started = clock()
    report = CheckReport()
    suspects: list[RepoGroup] = []
    requests_made = 0

    def pause() -> None:
        if requests_made and delay > 0:
            sleep(delay)

    for group in queue:
        if max_seconds is not None and clock() - started >= max_seconds:
            report.stopped_early = True
            break
        pause()
        result = first(group.slug)
        requests_made += 1
        report.checked += 1
        report.probes[str(result.status)] = report.probes.get(str(result.status), 0) + 1
        stored = record(group, result, timezone.now())
        if heartbeat is not None:
            heartbeat()
        if log:
            log(f"{group.slug}: {result.status} ({result.detail}) -> {stored}")
        if result.status in _FAILED and stored not in _FAILED:
            suspects.append(group)
    if confirm_now:
        for group in suspects:
            pause()
            result = second(group.slug)
            requests_made += 1
            stored = record(group, result, timezone.now(), confirmed=True)
            if heartbeat is not None:
                heartbeat()
            if stored in _FAILED:
                report.confirmed_now += 1
            if log:
                log(f"re-check {group.slug}: {result.status} ({result.detail}) -> {stored}")
    return report


def unavailable_q(prefix: str = "") -> Q:
    """``Q`` matching submissions whose repository is confirmed unavailable."""

    return Q(**{f"{prefix}repo_status__in": [str(status) for status in UNAVAILABLE_REPO_STATUSES]})
