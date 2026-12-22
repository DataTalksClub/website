#!/usr/bin/env python3
"""Segment server access logs into search crawlers, AI agents, and everything else.

Reads Traefik JSON access logs (either live from VictoriaLogs via SSH/HTTP or
from local/S3-archived NDJSON/NDJSON.GZ files) and outputs per-property group
counts plus the AI-agent group's top requested pages.

The User-Agent rule lists live in one extensible JSON file:
``scripts/ops/bot_segmentation_rules.json``.

One-line monthly run example (for Marketer's monthly panel):
    uv run python scripts/ops/server_log_segmentation.py --month 2026-12 --format markdown
"""

from __future__ import annotations

import argparse
import calendar
import gzip
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

DEFAULT_RULES_PATH: Final = Path(__file__).with_name("bot_segmentation_rules.json")
DEFAULT_SSH_HOST: Final = "contabo-obs"
DEFAULT_VL_URL: Final = "http://127.0.0.1:9428"
GROUP_ORDER: Final[tuple[str, ...]] = ("search_crawlers", "ai_agents", "everything_else")


@dataclass(frozen=True)
class UARule:
    name: str
    vendor: str
    pattern: str
    compiled: re.Pattern[str]


@dataclass(frozen=True)
class SegmentationRules:
    version: int
    default_group: str
    properties: dict[str, tuple[str, ...]]
    ai_agents: tuple[UARule, ...]
    search_crawlers: tuple[UARule, ...]


@dataclass(frozen=True)
class PropertyReport:
    property_name: str
    request_hosts: tuple[str, ...]
    total_requests: int
    oldest_time: str | None
    newest_time: str | None
    group_counts: dict[str, int]
    ai_agent_breakdown: list[dict[str, Any]]
    search_crawler_breakdown: list[dict[str, Any]]
    ai_agent_top_pages: list[dict[str, Any]]


def load_rules(path: Path = DEFAULT_RULES_PATH) -> SegmentationRules:
    raw = json.loads(path.read_text(encoding="utf-8"))
    properties = {prop: tuple(cfg["request_hosts"]) for prop, cfg in raw["properties"].items()}
    groups = raw["groups"]

    def _compile_list(items: list[dict[str, str]]) -> tuple[UARule, ...]:
        return tuple(
            UARule(
                name=item["name"],
                vendor=item["vendor"],
                pattern=item["pattern"],
                compiled=re.compile(item["pattern"], re.IGNORECASE),
            )
            for item in items
        )

    return SegmentationRules(
        version=int(raw.get("version", 1)),
        default_group=str(raw.get("default_group", "everything_else")),
        properties=properties,
        ai_agents=_compile_list(groups["ai_agents"]),
        search_crawlers=_compile_list(groups["search_crawlers"]),
    )


def classify_user_agent(user_agent: str | None, rules: SegmentationRules) -> tuple[str, str, str]:
    """Return ``(group, rule_name, vendor)`` for a raw User-Agent string.

    ``ai_agents`` is evaluated before ``search_crawlers`` so user-triggered
    agent fetches (e.g. ``Claude-User``, ``ChatGPT-User``) are never absorbed
    into generic crawler rules.
    """
    ua = (user_agent or "").strip()
    if not ua:
        return (rules.default_group, "empty", "unknown")
    for rule in rules.ai_agents:
        if rule.compiled.search(ua):
            return ("ai_agents", rule.name, rule.vendor)
    for rule in rules.search_crawlers:
        if rule.compiled.search(ua):
            return ("search_crawlers", rule.name, rule.vendor)
    return (rules.default_group, "other", "other")


def month_bounds(month: str) -> tuple[str, str]:
    """Return inclusive ISO-8601 UTC ``(start, end)`` bounds for ``YYYY-MM``."""
    match = re.fullmatch(r"(\d{4})-(\d{2})", month.strip())
    if not match:
        raise ValueError(f"Expected --month YYYY-MM, got {month!r}")
    year, month_num = int(match.group(1)), int(match.group(2))
    if not 1 <= month_num <= 12:
        raise ValueError(f"Invalid month number in {month!r}")
    last_day = calendar.monthrange(year, month_num)[1]
    return (
        f"{year:04d}-{month_num:02d}-01T00:00:00Z",
        f"{year:04d}-{month_num:02d}-{last_day:02d}T23:59:59.999999999Z",
    )


def _vl_time_filter(start: str | None, end: str | None, window: str | None) -> str:
    if start and end:
        return f"_time:[{start}, {end}]"
    if window:
        return f"_time:{window}"
    return ""


def _vl_host_filter(request_hosts: tuple[str, ...]) -> str:
    clauses = [f'request_host:="{host}"' for host in request_hosts]
    return f"({' OR '.join(clauses)})" if len(clauses) > 1 else clauses[0]


def _query_victorialogs(
    query: str,
    *,
    vl_url: str,
    ssh_host: str | None,
    timeout_seconds: int = 60,
) -> list[dict[str, Any]]:
    endpoint = f"{vl_url.rstrip('/')}/select/logsql/query"
    payload = urllib.parse.urlencode({"query": query}).encode("utf-8")
    if ssh_host:
        cmd = [
            "ssh",
            "-o",
            "ConnectTimeout=10",
            ssh_host,
            f"curl -fsS --max-time {timeout_seconds} -X POST --data-binary @- {endpoint}",
        ]
        result = subprocess.run(
            cmd,
            input=payload,
            check=True,
            capture_output=True,
            timeout=timeout_seconds + 15,
        )
        body = result.stdout.decode("utf-8")
    else:
        req = urllib.request.Request(endpoint, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            body = resp.read().decode("utf-8")

    rows: list[dict[str, Any]] = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped:
            rows.append(json.loads(stripped))
    return rows


def _ai_agents_re2_regex(rules: SegmentationRules) -> str:
    # RE2 supports (?i) and standard alternation; keep patterns clean.
    joined = "|".join(f"(?:{rule.pattern})" for rule in rules.ai_agents)
    return f"(?i)(?:{joined})"


def _report_property_from_vl(
    property_name: str,
    request_hosts: tuple[str, ...],
    rules: SegmentationRules,
    *,
    start: str | None,
    end: str | None,
    window: str | None,
    top_n: int,
    vl_url: str,
    ssh_host: str | None,
) -> PropertyReport:
    time_part = _vl_time_filter(start, end, window)
    host_part = _vl_host_filter(request_hosts)
    base_parts = [p for p in (time_part, '_msg:="traefik_access"', host_part) if p]
    base = " ".join(base_parts)

    cov_rows = _query_victorialogs(
        f"{base} | stats count() as n, min(_time) as oldest, max(_time) as newest",
        vl_url=vl_url,
        ssh_host=ssh_host,
    )
    total_requests = int(cov_rows[0]["n"]) if cov_rows else 0
    oldest = cov_rows[0].get("oldest") if cov_rows and total_requests else None
    newest = cov_rows[0].get("newest") if cov_rows and total_requests else None

    group_counts: Counter[str] = Counter()
    ai_agent_rules: Counter[tuple[str, str]] = Counter()
    crawler_rules: Counter[tuple[str, str]] = Counter()
    ai_agent_pages: Counter[str] = Counter()

    if total_requests > 0:
        ua_rows = _query_victorialogs(
            f"{base} | stats by (user_agent) count() as n",
            vl_url=vl_url,
            ssh_host=ssh_host,
        )
        for row in ua_rows:
            count = int(row["n"])
            ua = row.get("user_agent", "")
            group, rule_name, vendor = classify_user_agent(ua, rules)
            group_counts[group] += count
            if group == "ai_agents":
                ai_agent_rules[(rule_name, vendor)] += count
            elif group == "search_crawlers":
                crawler_rules[(rule_name, vendor)] += count

        if group_counts["ai_agents"] > 0:
            ai_regex = _ai_agents_re2_regex(rules).replace("\\", "\\\\").replace('"', '\\"')
            page_query = (
                f'{base} user_agent:~"{ai_regex}" '
                "| stats by (user_agent, request_path) count() as n"
            )
            page_rows = _query_victorialogs(
                page_query,
                vl_url=vl_url,
                ssh_host=ssh_host,
            )
            for row in page_rows:
                ua = row.get("user_agent", "")
                group, _, _ = classify_user_agent(ua, rules)
                if group != "ai_agents":
                    continue
                path = row.get("request_path") or "/"
                ai_agent_pages[path] += int(row["n"])

    return _build_property_report(
        property_name=property_name,
        request_hosts=request_hosts,
        total_requests=total_requests,
        oldest=oldest,
        newest=newest,
        group_counts=group_counts,
        ai_agent_rules=ai_agent_rules,
        crawler_rules=crawler_rules,
        ai_agent_pages=ai_agent_pages,
        top_n=top_n,
    )


def _open_jsonl(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("r", encoding="utf-8", errors="replace")


def _parse_iso_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    normalized = value.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    # Truncate nanoseconds to microseconds for datetime.fromisoformat
    normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _report_from_jsonl_files(
    paths: list[Path],
    rules: SegmentationRules,
    *,
    selected_properties: list[str],
    start: str | None,
    end: str | None,
    top_n: int,
) -> list[PropertyReport]:
    start_dt = _parse_iso_ts(start)
    end_dt = _parse_iso_ts(end)

    host_to_prop: dict[str, str] = {}
    for prop in selected_properties:
        for host in rules.properties[prop]:
            host_to_prop[host.lower()] = prop

    totals: dict[str, int] = {p: 0 for p in selected_properties}
    oldest_map: dict[str, str | None] = {p: None for p in selected_properties}
    newest_map: dict[str, str | None] = {p: None for p in selected_properties}
    group_counts: dict[str, Counter[str]] = {p: Counter() for p in selected_properties}
    ai_agent_rules: dict[str, Counter[tuple[str, str]]] = {
        p: Counter() for p in selected_properties
    }
    crawler_rules: dict[str, Counter[tuple[str, str]]] = {p: Counter() for p in selected_properties}
    ai_agent_pages: dict[str, Counter[str]] = {p: Counter() for p in selected_properties}

    for path in paths:
        with _open_jsonl(path) as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                # Support both VictoriaLogs traefik_access records and raw Traefik JSON lines
                msg = record.get("_msg")
                if msg is not None and msg != "traefik_access":
                    continue
                raw_host = record.get("request_host") or record.get("RequestHost") or ""
                matched_prop = host_to_prop.get(str(raw_host).lower())
                if not matched_prop:
                    continue
                ts_raw = record.get("_time") or record.get("timestamp") or record.get("StartUTC")
                if start_dt or end_dt:
                    ts_dt = _parse_iso_ts(str(ts_raw) if ts_raw else None)
                    if ts_dt is None:
                        continue
                    if start_dt and ts_dt < start_dt:
                        continue
                    if end_dt and ts_dt > end_dt:
                        continue

                totals[matched_prop] += 1
                if isinstance(ts_raw, str) and ts_raw:
                    current_oldest = oldest_map[matched_prop]
                    if current_oldest is None or ts_raw < current_oldest:
                        oldest_map[matched_prop] = ts_raw
                    current_newest = newest_map[matched_prop]
                    if current_newest is None or ts_raw > current_newest:
                        newest_map[matched_prop] = ts_raw

                ua = record.get("user_agent") or record.get("request_User-Agent") or ""
                raw_path = record.get("request_path") or record.get("RequestPath") or "/"
                clean_path = str(raw_path).split("?", 1)[0] or "/"

                group, rule_name, vendor = classify_user_agent(str(ua), rules)
                group_counts[matched_prop][group] += 1
                if group == "ai_agents":
                    ai_agent_rules[matched_prop][(rule_name, vendor)] += 1
                    ai_agent_pages[matched_prop][clean_path] += 1
                elif group == "search_crawlers":
                    crawler_rules[matched_prop][(rule_name, vendor)] += 1

    return [
        _build_property_report(
            property_name=prop,
            request_hosts=rules.properties[prop],
            total_requests=totals[prop],
            oldest=oldest_map[prop],
            newest=newest_map[prop],
            group_counts=group_counts[prop],
            ai_agent_rules=ai_agent_rules[prop],
            crawler_rules=crawler_rules[prop],
            ai_agent_pages=ai_agent_pages[prop],
            top_n=top_n,
        )
        for prop in selected_properties
    ]


def _build_property_report(
    *,
    property_name: str,
    request_hosts: tuple[str, ...],
    total_requests: int,
    oldest: str | None,
    newest: str | None,
    group_counts: Counter[str],
    ai_agent_rules: Counter[tuple[str, str]],
    crawler_rules: Counter[tuple[str, str]],
    ai_agent_pages: Counter[str],
    top_n: int,
) -> PropertyReport:
    ordered_groups = {group: int(group_counts.get(group, 0)) for group in GROUP_ORDER}
    return PropertyReport(
        property_name=property_name,
        request_hosts=request_hosts,
        total_requests=total_requests,
        oldest_time=oldest,
        newest_time=newest,
        group_counts=ordered_groups,
        ai_agent_breakdown=[
            {"rule": name, "vendor": vendor, "requests": count}
            for (name, vendor), count in ai_agent_rules.most_common()
        ],
        search_crawler_breakdown=[
            {"rule": name, "vendor": vendor, "requests": count}
            for (name, vendor), count in crawler_rules.most_common()
        ],
        ai_agent_top_pages=[
            {"path": path, "requests": count} for path, count in ai_agent_pages.most_common(top_n)
        ],
    )


def _pct(part: int, whole: int) -> str:
    if whole <= 0:
        return "0.00%"
    return f"{(part / whole) * 100:.2f}%"


def render_json_report(
    reports: list[PropertyReport],
    *,
    period_label: str,
    rules_path: Path,
    source_label: str,
) -> str:
    payload = {
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "period": period_label,
        "source": source_label,
        "rules_file": str(rules_path),
        "properties": [
            {
                "property": r.property_name,
                "request_hosts": list(r.request_hosts),
                "total_requests": r.total_requests,
                "observed_window": {"oldest": r.oldest_time, "newest": r.newest_time},
                "groups": {
                    group: {
                        "requests": r.group_counts[group],
                        "share_pct": round((r.group_counts[group] / r.total_requests) * 100, 2)
                        if r.total_requests
                        else 0.0,
                    }
                    for group in GROUP_ORDER
                },
                "ai_agent_breakdown": r.ai_agent_breakdown,
                "search_crawler_breakdown": r.search_crawler_breakdown,
                "ai_agent_top_pages": r.ai_agent_top_pages,
            }
            for r in reports
        ],
    }
    return json.dumps(payload, indent=2) + "\n"


def render_markdown_report(
    reports: list[PropertyReport],
    *,
    period_label: str,
    rules_path: Path,
    source_label: str,
) -> str:
    lines: list[str] = [
        f"# Server-log segmentation report ({period_label})",
        "",
        f"- **Generated (UTC):** `{datetime.now(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- **Log source:** {source_label}",
        f"- **Segmentation rules:** `{rules_path}`",
        "",
    ]

    for r in reports:
        lines.append(f"## {r.property_name}")
        lines.append("")
        lines.append(f"- **Request hosts:** `{', '.join(r.request_hosts)}`")
        if r.oldest_time and r.newest_time:
            lines.append(f"- **Observed log window (UTC):** `{r.oldest_time}` .. `{r.newest_time}`")
        else:
            lines.append("- **Observed log window (UTC):** _none (0 matching requests)_")
        lines.append(f"- **Total requests:** {r.total_requests:,}")
        lines.append("")
        lines.append("### Traffic by segment")
        lines.append("")
        lines.append("| Group | Requests | Share |")
        lines.append("|---|---:|---:|")
        for group in GROUP_ORDER:
            count = r.group_counts[group]
            lines.append(f"| `{group}` | {count:,} | {_pct(count, r.total_requests)} |")
        lines.append("")

        if r.ai_agent_breakdown:
            lines.append("### AI agents breakdown")
            lines.append("")
            lines.append("| Rule | Vendor | Requests | Share of AI agents |")
            lines.append("|---|---|---:|---:|")
            ai_total = r.group_counts["ai_agents"]
            for item in r.ai_agent_breakdown:
                lines.append(
                    f"| `{item['rule']}` | {item['vendor']} | {item['requests']:,} | "
                    f"{_pct(item['requests'], ai_total)} |"
                )
            lines.append("")

        lines.append(f"### AI agents top {len(r.ai_agent_top_pages) or 20} requested pages")
        lines.append("")
        if r.ai_agent_top_pages:
            lines.append("| Rank | Path | Requests |")
            lines.append("|---:|---|---:|")
            for idx, page in enumerate(r.ai_agent_top_pages, start=1):
                lines.append(f"| {idx} | `{page['path']}` | {page['requests']:,} |")
        else:
            lines.append("_No AI-agent requests recorded in this window._")
        lines.append("")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Segment server access logs into search crawlers, AI agents, and everything else."
        )
    )
    parser.add_argument(
        "--rules",
        type=Path,
        default=DEFAULT_RULES_PATH,
        help=f"Path to segmentation rules JSON (default: {DEFAULT_RULES_PATH})",
    )
    parser.add_argument(
        "--property",
        dest="properties",
        action="append",
        help="Property name to include (repeatable; default: all properties in rules).",
    )
    parser.add_argument(
        "--month",
        help="Calendar month in YYYY-MM (UTC), e.g. 2026-12.",
    )
    parser.add_argument("--start", help="Start timestamp (ISO-8601 UTC).")
    parser.add_argument("--end", help="End timestamp (ISO-8601 UTC).")
    parser.add_argument(
        "--window",
        help="VictoriaLogs relative window (e.g. 14d, 30d). Omit to scan all retained logs.",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=20,
        help="Number of top AI-agent pages to list per property (default: 20).",
    )
    parser.add_argument(
        "--ssh-host",
        default=DEFAULT_SSH_HOST,
        help=(
            f"SSH host for VictoriaLogs query (default: {DEFAULT_SSH_HOST}; "
            "pass '' for direct HTTP)."
        ),
    )
    parser.add_argument(
        "--vl-url",
        default=DEFAULT_VL_URL,
        help=f"VictoriaLogs base URL (default: {DEFAULT_VL_URL}).",
    )
    parser.add_argument(
        "--input-jsonl",
        type=Path,
        nargs="+",
        help="Read local NDJSON / NDJSON.GZ log files instead of querying VictoriaLogs.",
    )
    parser.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Optional output file path (prints to stdout if omitted).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    rules = load_rules(args.rules)

    selected_properties = args.properties or list(rules.properties.keys())
    unknown = [p for p in selected_properties if p not in rules.properties]
    if unknown:
        parser.error(f"Unknown property name(s): {', '.join(unknown)}")

    start = args.start
    end = args.end
    if args.month:
        start, end = month_bounds(args.month)
        period_label = args.month
    elif start and end:
        period_label = f"{start}..{end}"
    elif args.window:
        period_label = f"last {args.window}"
    else:
        period_label = "all available logs"

    if args.input_jsonl:
        reports = _report_from_jsonl_files(
            args.input_jsonl,
            rules,
            selected_properties=selected_properties,
            start=start,
            end=end,
            top_n=args.top,
        )
        source_label = f"local JSONL ({len(args.input_jsonl)} file(s))"
    else:
        ssh_host = args.ssh_host.strip() or None
        reports = [
            _report_property_from_vl(
                prop,
                rules.properties[prop],
                rules,
                start=start,
                end=end,
                window=args.window,
                top_n=args.top,
                vl_url=args.vl_url,
                ssh_host=ssh_host,
            )
            for prop in selected_properties
        ]
        via = f"via ssh `{ssh_host}` -> " if ssh_host else ""
        source_label = f"VictoriaLogs ({via}`{args.vl_url}`)"

    rel_rules = args.rules
    try:
        rel_rules = args.rules.resolve().relative_to(Path.cwd().resolve())
    except ValueError:
        pass

    if args.format == "json":
        rendered = render_json_report(
            reports, period_label=period_label, rules_path=rel_rules, source_label=source_label
        )
    else:
        rendered = render_markdown_report(
            reports, period_label=period_label, rules_path=rel_rules, source_label=source_label
        )

    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
