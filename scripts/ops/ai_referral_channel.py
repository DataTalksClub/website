#!/usr/bin/env python3
"""Monthly AI-referral channel read for datatalks.club and aishippinglabs.com.

Human visits referred by an AI assistant (ChatGPT, Gemini, Perplexity, Claude,
Copilot) are their own channel. For a named month, this script prints one
report with:

* AI-referral sessions split by platform and by landing page, next to all
  sessions and the AI share of visits (datatalks.club: self-hosted Umami
  visits, consent-gated);
* signups from the channel, counted separately from the sessions:
  datatalks.club Academy waitlist/syllabus/recording requests (stored
  referrer/UTM), datatalks.club course registrations (self-reported "how did
  you hear about us"), and aishippinglabs.com account signups and course
  enrollments (stored first/last-touch referrer and UTM).

The platform list is ``ai_referrers`` in ``bot_segmentation_rules.json``, the
file the server-log segmentation (``server_log_segmentation.py``) already
uses for AI agents. Only aggregate counts leave the servers: the remote
snippets return hosts, paths and counts, never addresses or free text.

Monthly run (Marketer reads the written file):
    uv run python scripts/ops/ai_referral_channel.py --month 2026-11 --write
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
DEFAULT_RULES_PATH: Final = Path(__file__).with_name("bot_segmentation_rules.json")
DEFAULT_OUTPUT_DIR: Final = REPO_ROOT / "_docs" / "analytics" / "ai-referral-channel"
RERUN_COMMAND: Final = "uv run python scripts/ops/ai_referral_channel.py --month YYYY-MM --write"

UMAMI_SSH_HOST: Final = "contabo-obs"
UMAMI_DB_CONTAINER: Final = "umami-postgresql-1"
DTC_UMAMI_WEBSITE_ID: Final = "be4f7959-6ac3-4ce0-bec8-a316aad65d1f"
DTC_SSH_HOST: Final = "contabo-c"
DTC_WEB_CONTAINER_PREFIX: Final = "nax9srpks6z7w1jgpebiuwuo-"
ASL_SSH_HOST: Final = "contabo-b"
ASL_WEB_CONTAINER: Final = "web-mekt9kz74fvbixla6olinuma"
RESULT_MARKER: Final = "AIREF_JSON="
OTHER_AI: Final = "other_ai"
TOP_LANDING_ROWS: Final = 25
#: SE Ranking, Nov 2026, EU: AI referrals as a share of all visits. Context only.
EU_BENCHMARK_SHARE: Final = "~1.18% (EU, Nov 2026, SE Ranking; context only, not a target)"


# --- taxonomy -------------------------------------------------------------------


@dataclass(frozen=True)
class Platform:
    name: str
    label: str
    hosts: tuple[str, ...]
    utm_sources: tuple[str, ...]
    self_report: re.Pattern[str]


@dataclass(frozen=True)
class Taxonomy:
    platforms: tuple[Platform, ...]
    other_ai: re.Pattern[str]

    def label(self, name: str) -> str:
        for platform in self.platforms:
            if platform.name == name:
                return platform.label
        return "Other AI (self-reported)" if name == OTHER_AI else name

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(platform.name for platform in self.platforms)

    def from_host(self, host: str | None) -> str:
        """The platform of a referrer hostname (exact or subdomain), or ``""``."""

        value = (host or "").strip().lower().rstrip(".")
        for platform in self.platforms:
            if any(value == known or value.endswith("." + known) for known in platform.hosts):
                return platform.name
        return ""

    def from_referrer(self, referrer: str | None) -> str:
        """The platform of a referrer URL or bare hostname, or ``""``."""

        raw = (referrer or "").strip()
        if not raw:
            return ""
        host = urlsplit(raw if "//" in raw else "//" + raw).hostname
        return self.from_host(host)

    def from_utm_source(self, source: str | None) -> str:
        value = (source or "").strip().lower()
        for platform in self.platforms:
            if value in platform.utm_sources:
                return platform.name
        return ""

    def classify(
        self, *, referrers: tuple[str | None, ...], utm_sources: tuple[str | None, ...]
    ) -> str:
        """Referrer first (any of them), then UTM source; ``""`` when not AI."""

        for referrer in referrers:
            if platform := self.from_referrer(referrer):
                return platform
        for source in utm_sources:
            if platform := self.from_utm_source(source):
                return platform
        return ""

    def from_self_report(self, text: str | None) -> str:
        """A free-text "how did you hear about us" answer: platform, ``other_ai`` or ``""``."""

        value = (text or "").strip()
        if not value:
            return ""
        for platform in self.platforms:
            if platform.self_report.search(value):
                return platform.name
        return OTHER_AI if self.other_ai.search(value) else ""


def load_taxonomy(path: Path = DEFAULT_RULES_PATH) -> Taxonomy:
    raw = json.loads(path.read_text(encoding="utf-8"))["ai_referrers"]
    platforms = tuple(
        Platform(
            name=str(item["name"]),
            label=str(item["label"]),
            hosts=tuple(str(host).lower() for host in item["hosts"]),
            utm_sources=tuple(str(source).lower() for source in item["utm_sources"]),
            self_report=re.compile(str(item["self_report_pattern"]), re.IGNORECASE),
        )
        for item in raw["platforms"]
    )
    return Taxonomy(
        platforms=platforms,
        other_ai=re.compile(str(raw["self_report_other_ai_pattern"]), re.IGNORECASE),
    )


# --- month ------------------------------------------------------------------------


@dataclass(frozen=True)
class Month:
    label: str
    start: datetime
    end: datetime

    @property
    def complete(self) -> bool:
        return self.end <= datetime.now(UTC)


def parse_month(value: str) -> Month:
    try:
        start = datetime.strptime(value, "%Y-%m").replace(tzinfo=UTC)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--month must look like 2026-11, got {value!r}") from exc
    end = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    return Month(label=value, start=start, end=end)


def last_full_month(now: datetime | None = None) -> str:
    current = now or datetime.now(UTC)
    year, month = (
        (current.year - 1, 12) if current.month == 1 else (current.year, current.month - 1)
    )
    return f"{year:04d}-{month:02d}"


# --- aggregation ------------------------------------------------------------------


@dataclass
class SessionRead:
    """Visits whose first page view came from an AI assistant."""

    source: str
    total: int = 0
    by_platform: Counter[str] = field(default_factory=Counter)
    by_platform_landing: Counter[tuple[str, str]] = field(default_factory=Counter)
    first_seen: str | None = None
    available: bool = True
    note: str = ""

    @property
    def ai_total(self) -> int:
        return sum(self.by_platform.values())


@dataclass
class SignupRead:
    """Signups of one kind from the channel, by platform and landing page/course."""

    title: str
    source: str
    total: int = 0
    by_platform: Counter[str] = field(default_factory=Counter)
    by_platform_landing: Counter[tuple[str, str]] = field(default_factory=Counter)
    note: str = ""

    @property
    def ai_total(self) -> int:
        return sum(self.by_platform.values())


@dataclass
class SiteRead:
    site: str
    sessions: SessionRead
    signups: list[SignupRead]
    gaps: list[str]


def aggregate_umami_rows(rows: list[tuple[str, str, str, int]], taxonomy: Taxonomy) -> SessionRead:
    """``rows`` are ``(referrer_domain, utm_source, landing_path, visits)`` per visit landing."""

    read = SessionRead(source="Umami visits (consent-gated, public pages only)")
    for referrer_domain, utm_source, landing, visits in rows:
        read.total += visits
        platform = taxonomy.classify(referrers=(referrer_domain,), utm_sources=(utm_source,))
        if platform:
            read.by_platform[platform] += visits
            read.by_platform_landing[(platform, landing or "/")] += visits
    return read


def aggregate_signups(
    rows: list[dict[str, Any]], taxonomy: Taxonomy, *, title: str, source: str
) -> SignupRead:
    """Rows carry ``referrers``, ``utm_sources``, ``landing`` and optional ``count``."""

    read = SignupRead(title=title, source=source)
    for row in rows:
        count = int(row.get("count", 1))
        read.total += count
        platform = taxonomy.classify(
            referrers=tuple(row.get("referrers") or ()),
            utm_sources=tuple(row.get("utm_sources") or ()),
        )
        if not platform and row.get("ai_tag"):
            platform = OTHER_AI
        if platform:
            read.by_platform[platform] += count
            read.by_platform_landing[(platform, str(row.get("landing") or "-"))] += count
    return read


def aggregate_self_reports(
    rows: list[dict[str, Any]],
    total: int,
    taxonomy: Taxonomy,
    *,
    title: str,
    source: str,
    note: str,
) -> SignupRead:
    """Rows carry ``text`` (classified here), ``landing`` and ``count``."""

    read = SignupRead(title=title, source=source, total=total, note=note)
    for row in rows:
        platform = taxonomy.from_self_report(str(row.get("text") or ""))
        if platform:
            count = int(row.get("count", 1))
            read.by_platform[platform] += count
            read.by_platform_landing[(platform, str(row.get("landing") or "-"))] += count
    return read


# --- remote reads -------------------------------------------------------------------


def _ssh(host: str, command: str, stdin: str = "", timeout: int = 240) -> str:
    result = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", host, command],
        input=stdin.encode("utf-8"),
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace")[-600:]
        raise RuntimeError(f"ssh {host} failed ({result.returncode}): {stderr}")
    return result.stdout.decode("utf-8")


def _django_json(host: str, container_command: str, snippet: str) -> dict[str, Any]:
    out = _ssh(host, f"{container_command} python manage.py shell", stdin=snippet)
    for line in out.splitlines():
        if line.startswith(RESULT_MARKER):
            payload: dict[str, Any] = json.loads(line[len(RESULT_MARKER) :])
            return payload
    raise RuntimeError(f"{host}: no {RESULT_MARKER} line in Django shell output: {out[-600:]}")


UMAMI_SQL: Final = """
COPY (
  WITH first_view AS (
    SELECT DISTINCT ON (visit_id) visit_id, url_path,
           coalesce(referrer_domain, '') AS referrer_domain,
           coalesce(utm_source, '') AS utm_source
    FROM website_event
    WHERE website_id = '{website}' AND event_type = 1
      AND created_at >= '{start}' AND created_at < '{end}'
    ORDER BY visit_id, created_at
  )
  SELECT referrer_domain, utm_source, url_path, count(*)
  FROM first_view GROUP BY 1, 2, 3
) TO STDOUT WITH (FORMAT csv);
SELECT 'FIRST_SEEN=' || coalesce(min(created_at)::text, '')
FROM website_event WHERE website_id = '{website}';
"""


def read_dtc_sessions(month: Month, taxonomy: Taxonomy) -> SessionRead:
    import csv
    import io

    sql = UMAMI_SQL.format(
        website=DTC_UMAMI_WEBSITE_ID, start=month.start.isoformat(), end=month.end.isoformat()
    )
    out = _ssh(
        UMAMI_SSH_HOST,
        f"sudo -n docker exec -i {UMAMI_DB_CONTAINER} sh -c "
        '\'psql -X -q -A -t -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"\'',
        stdin=sql,
    )
    rows: list[tuple[str, str, str, int]] = []
    first_seen: str | None = None
    for line in out.splitlines():
        if line.startswith("FIRST_SEEN="):
            first_seen = line.removeprefix("FIRST_SEEN=") or None
            continue
        if not line.strip():
            continue
        record = next(csv.reader(io.StringIO(line)))
        rows.append((record[0], record[1], record[2], int(record[3])))
    read = aggregate_umami_rows(rows, taxonomy)
    read.first_seen = first_seen
    return read


DTC_SNIPPET: Final = r"""
import datetime as dt, json, re
from collections import Counter
from urllib.parse import urlsplit
from academy.models import AcademySignup
from courses.models import CourseRegistration
start = dt.datetime.fromisoformat({start!r}); end = dt.datetime.fromisoformat({end!r})
ai_text = re.compile({ai_text!r}, re.IGNORECASE)
academy = []
for row in AcademySignup.objects.filter(created_at__gte=start, created_at__lt=end, is_test=False):
    a = row.attribution or {{}}
    host = (urlsplit(str(a.get('referrer') or '')).hostname or '').lower()
    academy.append({{
        'kind': row.kind,
        'landing': '/academy' + str(a.get('page') or '/'),
        'referrers': [host],
        'utm_sources': [str((a.get('first_utm') or {{}}).get('utm_source') or ''),
                        str((a.get('last_utm') or {{}}).get('utm_source') or '')],
        'ai_tag': a.get('source_tag') == 'ai',
    }})
regs = CourseRegistration.objects.filter(created_at__gte=start, created_at__lt=end)
total = regs.count()
answered = regs.exclude(heard_from='').count()
reports = Counter()
answers = regs.exclude(heard_from_other='').values_list('heard_from_other', 'campaign__slug')
for text, slug in answers:
    if ai_text.search(text or ''):
        reports[(text.strip().lower()[:60], slug or '-')] += 1
print('AIREF_JSON=' + json.dumps({{
    'academy': academy,
    'registrations_total': total,
    'registrations_answered': answered,
    'self_reports': [
        {{'text': t, 'landing': '/courses/' + s, 'count': n}} for (t, s), n in reports.items()
    ],
}}))
"""

ASL_SNIPPET: Final = r"""
import datetime as dt, json
from django.apps import apps
from analytics.models import UserAttribution
start = dt.datetime.fromisoformat({start!r}); end = dt.datetime.fromisoformat({end!r})
fields = ('user_id', 'first_touch_referrer_host', 'last_touch_referrer_host',
          'first_touch_utm_source', 'last_touch_utm_source', 'signup_path')
attr = {{row[0]: row[1:] for row in UserAttribution.objects.values_list(*fields)}}
def entry(user_id, landing):
    a = attr.get(user_id)
    if a is None:
        return {{'referrers': [], 'utm_sources': [], 'landing': landing, 'unattributed': True}}
    return {{'referrers': [a[0], a[1]], 'utm_sources': [a[2], a[3]], 'landing': landing}}
signups = [entry(row.user_id, row.signup_path or 'unknown')
           for row in UserAttribution.objects.filter(created_at__gte=start, created_at__lt=end)]
User = apps.get_model('accounts', 'User')
new_users = User.objects.filter(date_joined__gte=start, date_joined__lt=end).count()
enrollments = []
sources = (
    ('content.Enrollment', 'course__slug'),
    ('content.CohortEnrollment', 'cohort__course__slug'),
    ('cb_curriculum.Enrollment', 'cohort__course__slug'),
)
for label, target in sources:
    try:
        model = apps.get_model(label)
        rows = model.objects.filter(enrolled_at__gte=start, enrolled_at__lt=end)
        rows = rows.values_list('user_id', target)
        enrollments += [entry(user_id, '/courses/' + str(slug or '-')) for user_id, slug in rows]
    except Exception as exc:
        enrollments.append({{'error': label + ': ' + type(exc).__name__}})
result = {{'signups': signups, 'new_users': new_users, 'enrollments': enrollments}}
print('AIREF_JSON=' + json.dumps(result))
"""


def _ai_text_pattern(taxonomy: Taxonomy) -> str:
    return "|".join(
        [p.self_report.pattern for p in taxonomy.platforms] + [taxonomy.other_ai.pattern]
    )


def read_dtc(month: Month, taxonomy: Taxonomy) -> SiteRead:
    gaps: list[str] = []
    try:
        sessions = read_dtc_sessions(month, taxonomy)
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        sessions = SessionRead(source="Umami", available=False, note=str(exc)[:300])
    container = (
        f"c=$(sudo -n docker ps --filter name={DTC_WEB_CONTAINER_PREFIX} --format "
        f"'{{{{.Names}}}}' | head -1); "
        'sudo -n docker exec -i "$c"'
    )
    snippet = DTC_SNIPPET.format(
        start=month.start.isoformat(), end=month.end.isoformat(), ai_text=_ai_text_pattern(taxonomy)
    )
    data = _django_json(DTC_SSH_HOST, container, snippet)
    academy_rows = data["academy"]
    waitlist = aggregate_signups(
        [row for row in academy_rows if row["kind"] == "waitlist"],
        taxonomy,
        title="Academy waitlist requests",
        source="AcademySignup.attribution referrer / UTM (form-page referrer)",
    )
    other_academy = aggregate_signups(
        [row for row in academy_rows if row["kind"] != "waitlist"],
        taxonomy,
        title="Academy syllabus / recording requests",
        source="AcademySignup.attribution referrer / UTM (form-page referrer)",
    )
    courses = aggregate_self_reports(
        data["self_reports"],
        int(data["registrations_answered"]),
        taxonomy,
        title="Course registrations (self-reported)",
        source=(
            "CourseRegistration.heard_from = other, free-text answer; landing = registration "
            "campaign"
        ),
        note=(
            f"All = the {data['registrations_answered']:,} registrations that answered, out of "
            f"{data['registrations_total']:,} this month (question live since 2026-12-22); "
            "there is no AI option, so only 'Other' free text naming an assistant counts."
        ),
    )
    if sessions.available and sessions.first_seen and sessions.first_seen > month.start.isoformat():
        gaps.append(
            f"Umami for datatalks.club starts {sessions.first_seen[:16]} UTC "
            "(tracker live 2026-11-15, real volume from 2026-12-01), so this month is partial."
        )
    gaps.append(
        "AI-referral sessions are measurable only from the 2026-12-23 tracker change: before "
        "it the consent-gated Umami pageview sent no referrer at all, so every earlier visit "
        "shows 0 AI referrals."
    )
    gaps.append(
        "Course registrations store no referrer or UTM; only the self-reported answer exists. "
        "Owner: "
        "sol-analytics-dtc (registration UTM/referrer persistence on DTC)."
    )
    gaps.append(
        "Academy requests store the form page's own referrer (usually an internal page), not the "
        "visit's "
        "landing referrer, so AI visits that browse before signing up are missed. Owner: "
        "sol-analytics-dtc."
    )
    return SiteRead(
        site="datatalks.club (incl. /academy)",
        sessions=sessions,
        signups=[waitlist, other_academy, courses],
        gaps=gaps,
    )


def read_asl(month: Month, taxonomy: Taxonomy) -> SiteRead:
    snippet = ASL_SNIPPET.format(start=month.start.isoformat(), end=month.end.isoformat())
    data = _django_json(ASL_SSH_HOST, f"sudo -n docker exec -i {ASL_WEB_CONTAINER}", snippet)
    signups = aggregate_signups(
        data["signups"],
        taxonomy,
        title="Account signups (incl. newsletter)",
        source=(
            "analytics.UserAttribution first/last-touch referrer host and UTM; landing = signup "
            "path"
        ),
    )
    signups.note = (
        f"{data['new_users']} users joined this month; {signups.total} have an attribution row."
    )
    errors = [row["error"] for row in data["enrollments"] if "error" in row]
    enrollments = aggregate_signups(
        [row for row in data["enrollments"] if "error" not in row],
        taxonomy,
        title="Course enrollments",
        source=(
            "content.Enrollment, content.CohortEnrollment, cb_curriculum.Enrollment by the user's "
            "attribution"
        ),
    )
    enrollments.note = "Unreadable: " + ", ".join(errors) if errors else ""
    sessions = SessionRead(
        source="GA4 (aishippinglabs.com is not in Umami)",
        available=False,
        note=(
            "No GA4 Data API access from the operator host (Google token exchange: invalid_grant)."
        ),
    )
    gaps = [
        "Sessions: aishippinglabs.com measures visits only in GA4; Umami does not track it, and "
        "Traefik access "
        "logs carry no Referer (and keep 14 days). Needs a GA4 Data API read-only credential for "
        "this script, "
        "or the monthly GA4 export (session source x landing page). Owner: neon-analytics-asl.",
        "Copilot is not a bucket in ASL's analytics/referrer_source.py (lands in 'other'); this "
        "read classifies "
        "the stored hostname itself, so the count is right, but the Studio dropdown is not. "
        "Owner: neon-analytics-asl.",
    ]
    return SiteRead(
        site="aishippinglabs.com", sessions=sessions, signups=[signups, enrollments], gaps=gaps
    )


# --- rendering ----------------------------------------------------------------------


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.2f}%" if whole else "n/a"


def _platform_rows(counter: Counter[str], taxonomy: Taxonomy) -> list[str]:
    names = list(taxonomy.order) + sorted(set(counter) - set(taxonomy.order))
    return [f"| {taxonomy.label(name)} | {counter.get(name, 0):,} |" for name in names]


def _headline(site: SiteRead) -> str:
    ai_signups = sum(read.ai_total for read in site.signups)
    all_signups = sum(read.total for read in site.signups)
    text = f"**{site.site}:** {ai_signups:,} AI signups of {all_signups:,}; "
    if not site.sessions.available:
        return text + "AI sessions not measured."
    session = site.sessions
    return (
        text + f"{session.ai_total:,} AI sessions of {session.total:,} "
        f"({_pct(session.ai_total, session.total)} of visits)."
    )


def render_markdown(
    month: Month, sites: list[SiteRead], taxonomy: Taxonomy, generated: datetime
) -> str:
    stamp = generated.strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        f"# AI referral channel, {month.label}",
        "",
        f"Generated {stamp}" + ("." if month.complete else ", month-to-date (month not over)."),
        "The channel is judged on signups, not visits.",
        "",
        *[f"- {_headline(site)}" for site in sites],
        "",
        "| Site | AI signups | All signups | AI sessions | All sessions | AI share |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for site in sites:
        ai_signups = sum(read.ai_total for read in site.signups)
        all_signups = sum(read.total for read in site.signups)
        session = site.sessions
        sessions = (
            f"{session.ai_total:,} | {session.total:,} | {_pct(session.ai_total, session.total)}"
            if session.available
            else "n/m | n/m | n/m"
        )
        lines.append(f"| {site.site} | {ai_signups:,} | {all_signups:,} | {sessions} |")
    lines += ["", f"n/m = not measured (see Gaps). Benchmark: {EU_BENCHMARK_SHARE}.", ""]
    labels = [taxonomy.label(name) for name in taxonomy.order]
    for site in sites:
        lines += [f"## {site.site}", "", "### Signups from AI assistants", ""]
        lines += ["| Signup type | AI | All | " + " | ".join(labels) + " | Other AI |"]
        lines += ["|---|---:|---:|" + "---:|" * (len(labels) + 1)]
        for read in site.signups:
            names = (*taxonomy.order, OTHER_AI)
            cells = " | ".join(str(read.by_platform.get(name, 0)) for name in names)
            lines.append(f"| {read.title} | {read.ai_total} | {read.total:,} | {cells} |")
        lines.append("")
        for read in site.signups:
            if not read.by_platform_landing:
                continue
            ranked = sorted(read.by_platform_landing.items(), key=lambda kv: (-kv[1], kv[0]))
            lines += [f"{read.title}, by page or course:", ""]
            lines += ["| Platform | Page or course | Signups |", "|---|---|---:|"]
            for (platform, landing), count in ranked:
                lines.append(f"| {taxonomy.label(platform)} | `{landing}` | {count} |")
            lines.append("")
        lines += ["### AI-referral sessions", ""]
        session = site.sessions
        if not session.available:
            lines += [f"Not measured. {session.note}", ""]
        elif not session.ai_total:
            lines += [
                f"None recorded this month ({session.total:,} sessions in all; "
                f"source: {session.source}).",
                "",
            ]
        else:
            lines += [
                f"{session.ai_total:,} of {session.total:,} sessions "
                f"({_pct(session.ai_total, session.total)}); source: {session.source}.",
                "",
                "| Platform | Sessions |",
                "|---|---:|",
                *_platform_rows(session.by_platform, taxonomy),
                "",
                "| Platform | Landing page | Sessions |",
                "|---|---|---:|",
            ]
            ranked_sessions = sorted(
                session.by_platform_landing.items(), key=lambda kv: (-kv[1], kv[0])
            )
            for (platform, landing), count in ranked_sessions[:TOP_LANDING_ROWS]:
                lines.append(f"| {taxonomy.label(platform)} | `{landing}` | {count:,} |")
            lines.append("")
        lines += ["### Gaps", "", *[f"- {gap}" for gap in site.gaps], ""]
    lines += ["## About this read", ""]
    for site in sites:
        for read in site.signups:
            lines.append(
                f"- {site.site}, {read.title}: {read.source}."
                + (f" {read.note}" if read.note else "")
            )
    lines += [
        "- Platforms: "
        + "; ".join(f"{p.label} ({', '.join(p.hosts)})" for p in taxonomy.platforms)
        + ". The list is `ai_referrers` in the server-log segmentation rules file.",
        f"- Re-run: `{RERUN_COMMAND}`",
    ]
    return "\n".join(lines).rstrip() + "\n"


def to_json(month: Month, sites: list[SiteRead], generated: datetime) -> dict[str, Any]:
    def counter(c: Counter[Any]) -> dict[str, int]:
        return {"|".join(k) if isinstance(k, tuple) else str(k): v for k, v in sorted(c.items())}

    return {
        "month": month.label,
        "complete": month.complete,
        "generated": generated.isoformat(),
        "sites": [
            {
                "site": site.site,
                "sessions": {
                    "available": site.sessions.available,
                    "source": site.sessions.source,
                    "total": site.sessions.total,
                    "ai": site.sessions.ai_total,
                    "by_platform": counter(site.sessions.by_platform),
                    "by_platform_landing": counter(site.sessions.by_platform_landing),
                    "note": site.sessions.note,
                },
                "signups": [
                    {
                        "title": read.title,
                        "source": read.source,
                        "total": read.total,
                        "ai": read.ai_total,
                        "by_platform": counter(read.by_platform),
                        "by_platform_landing": counter(read.by_platform_landing),
                        "note": read.note,
                    }
                    for read in site.signups
                ],
                "gaps": site.gaps,
            }
            for site in sites
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--month", default=last_full_month(), help="YYYY-MM (default: last full month)"
    )
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument(
        "--write",
        action="store_true",
        help=f"write <month>.md and <month>.json to {DEFAULT_OUTPUT_DIR.relative_to(REPO_ROOT)}/",
    )
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH)
    args = parser.parse_args(argv)
    month = parse_month(args.month)
    taxonomy = load_taxonomy(args.rules)
    sites = [read_dtc(month, taxonomy), read_asl(month, taxonomy)]
    generated = datetime.now(UTC).replace(microsecond=0)
    markdown = render_markdown(month, sites, taxonomy, generated)
    data = to_json(month, sites, generated)
    if args.write:
        DEFAULT_OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        (DEFAULT_OUTPUT_DIR / f"{month.label}.md").write_text(markdown, encoding="utf-8")
        (DEFAULT_OUTPUT_DIR / f"{month.label}.json").write_text(
            json.dumps(data, indent=2) + "\n", encoding="utf-8"
        )
        print(f"wrote {DEFAULT_OUTPUT_DIR / (month.label + '.md')}", file=sys.stderr)
    sys.stdout.write(markdown if args.format == "markdown" else json.dumps(data, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
