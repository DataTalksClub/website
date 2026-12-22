# Server-log segmentation: AI agents as their own group (first report, Dec 2026)

- **Generated (UTC):** `2026-12-22T10:21:49Z`
- **Owning repo:** `DataTalksClub/website` (`/home/alexey/git/dtc-website`)
- **Segmentation rules (single extensible source):** [`scripts/ops/bot_segmentation_rules.json`](../../scripts/ops/bot_segmentation_rules.json)
- **Report script:** [`scripts/ops/server_log_segmentation.py`](../../scripts/ops/server_log_segmentation.py)
- **Unit tests:** [`scripts/tests/test_server_log_segmentation.py`](../../scripts/tests/test_server_log_segmentation.py)

## 1. Access-log sources, format, and retention

| Property | Edge CDN | Origin access log host & path | Central log store | Format | Retention | Status / Blockers |
|---|---|---|---|---|---|---|
| `datatalks.club` (`www.datatalks.club`) | AWS CloudFront (`2600:9000:...`); CloudFront standard access logging (`logging_config`) is **not** configured in `aws-infra` | Before `2026-12-16T19:20Z`: `contabo-a` (`169.58.119.163`) `coolify-proxy` (Traefik) via Vector. Since `2026-12-16`: migrated to `contabo-c` (`161.97.85.10`), `/data/coolify/proxy/docker-compose.yml` | VictoriaLogs on `contabo-obs` (`62.171.137.73`, WireGuard `10.100.0.3:9428`, also forwarded on `contabo-a` `127.0.0.1:9428`) | Traefik JSON access logs remapped by Vector to `_msg="traefik_access"` with `request_host`, `request_path` (query stripped), `user_agent`, `status`, `client_host`, `duration_ns` | **14 days hot** (`-retentionPeriod=14d` on `victoria-logs-prod`). S3 daily archive (`s3://dtc-coolify-backups-387546586013/coolify/obs/logs/YYYY/MM/DD/`) also has a **14-day** lifecycle, `/etc/cron.d/coolify-obs-archive` is currently absent on `contabo-a`/`contabo-obs`, and AWS Gate is closed (HTTP 403) from this host | **Blocker 1 (full-month retention):** Most recent full calendar month (`2026-11`) is outside 14-day retention (`0` rows). **Blocker 2 (ongoing `contabo-c` gap since 2026-12-16/18):** `coolify-proxy` on `contabo-c` does not have `--accesslog=true --accesslog.format=json` enabled, so zero `traefik_access` rows are recorded after `2026-12-18T19:31Z`. Gunicorn containers on `contabo-c` ship to VictoriaLogs, but `core/gunicorn_logging.py` intentionally strips `User-Agent` (`ua=-`) and concrete paths (t4291u). **Owner to unblock:** Ops/infra (`coolify-observability` / `contabo-c` proxy) to enable Traefik JSON access logging + Vector proxy routing on `contabo-c`, and raise VL/S3 retention to >= 35 days (or run a monthly/bi-weekly snapshot job). |
| `aishippinglabs.com` (`www.aishippinglabs.com`) | AWS CloudFront (`via: CloudFront`, `s-maxage=300`); CloudFront standard access logging (`logging_config`) is **not** configured in `aws-infra` | `contabo-b` (`169.58.124.141`) `coolify-proxy` (Traefik) -> `vector-contabo-b` -> VictoriaLogs | Same VictoriaLogs instance on `contabo-obs` (`10.100.0.3:9428`) | Same `_msg="traefik_access"` JSON lines (CloudFront forwards viewer `User-Agent` on origin requests; edge cache hits do not reach origin) | Same **14 days hot** (`-retentionPeriod=14d`) / 14-day S3 lifecycle | **Blocker (full-month retention):** Most recent full calendar month (`2026-11`) is outside 14-day retention (`0` rows). Live origin logs are complete across the full 14-day hot window (`2026-12-08`..`2026-12-22`). **Owner to unblock:** Ops/infra (`coolify-observability`) to extend log retention/archiving to >= 35 days; AWS infra owner if edge cache-hit coverage via CloudFront standard logs is also wanted. |

## 2. Repeatable monthly run command

One-line command (Markdown for Marketer's monthly panel):

```bash
uv run python scripts/ops/server_log_segmentation.py --month YYYY-MM --format markdown
```

Machine-readable JSON output for automated panel ingestion:

```bash
uv run python scripts/ops/server_log_segmentation.py --month YYYY-MM --format json --output .tmp/server-log-segmentation-YYYY-MM.json
```

To run against S3-archived NDJSON/NDJSON.GZ day exports instead of live VictoriaLogs:

```bash
uv run python scripts/ops/server_log_segmentation.py --input-jsonl /path/to/logs-YYYY-MM-*.ndjson.gz --month YYYY-MM --format markdown
```

To add or adjust User-Agent signatures without touching script code, edit `scripts/ops/bot_segmentation_rules.json` (`groups.ai_agents` is evaluated before `groups.search_crawlers`; unmatched traffic falls into `everything_else`).

## 3. First report — measured from our own logs (partial Dec 2026 window)

Because `2026-11` has expired past the 14-day retention window (`0` rows for both properties), this first report measures all retained `2026-12` origin `traefik_access` logs available in VictoriaLogs on `2026-12-22`. All numbers below are measured directly from our own logs (origin requests reaching Traefik; not Cloudflare network shares).

### `datatalks.club`

- **Request hosts:** `datatalks.club, www.datatalks.club`
- **Observed log window (UTC):** `2026-12-08T00:00:04.947600085Z` .. `2026-12-18T19:31:50.589372177Z` (stops after cutover to `contabo-c` where Traefik access logging is not enabled)
- **Total requests:** 146,060

#### Traffic by segment

| Group | Requests | Share |
|---|---:|---:|
| `search_crawlers` | 6,181 | 4.23% |
| `ai_agents` | 1,766 | 1.21% |
| `everything_else` | 138,113 | 94.56% |

#### AI agents breakdown

| Rule | Vendor | Requests | Share of AI agents |
|---|---|---:|---:|
| `chatgpt_user` | OpenAI | 1,346 | 76.22% |
| `claude_user` | Anthropic | 140 | 7.93% |
| `claude_code` | Anthropic | 123 | 6.96% |
| `exa_user` | Exa | 63 | 3.57% |
| `claude_desktop_browser` | Anthropic | 35 | 1.98% |
| `duckassist` | DuckDuckGo | 24 | 1.36% |
| `claude_agent` | Anthropic | 22 | 1.25% |
| `grok_agent` | xAI | 10 | 0.57% |
| `gemini_agent` | Google | 3 | 0.17% |

(Combined Anthropic/Claude agents: 320 requests, 18.12% of AI agents; OpenAI/ChatGPT agents: 1,346 requests, 76.22%.)

#### AI agents top 20 requested pages

| Rank | Path | Requests |
|---:|---|---:|
| 1 | `/events/series/de-zoomcamp-2027` | 51 |
| 2 | `/events/474/data-engineering-zoomcamp-2027-pre-course-qa-2` | 42 |
| 3 | `/events/480/build-a-data-engineering-portfolio-project` | 42 |
| 4 | `/events/479/a-data-engineering-take-home-assignment-worked-through` | 35 |
| 5 | `/events/473/data-engineering-zoomcamp-2027-pre-course-qa-1` | 33 |
| 6 | `/events/482/sql-and-system-design-for-data-engineering-interviews` | 29 |
| 7 | `/courses/de-zoomcamp/2027/project/project-attempt-1` | 28 |
| 8 | `/events` | 27 |
| 9 | `/courses/ai-dev-tools-zoomcamp/2026` | 27 |
| 10 | `/events/series/modern-data-engineering` | 26 |
| 11 | `/events/475/production-ai-agents-live-qa-16-december-2026` | 26 |
| 12 | `/events/478/forward-deployed-engineering-podcast` | 25 |
| 13 | `/events/470/building-reliable-data-pipelines-with-ai-agents` | 24 |
| 14 | `/events/477/forward-deployed-engineering-in-data` | 24 |
| 15 | `/courses/projects` | 21 |
| 16 | `/events/481/what-does-a-data-engineer-do` | 19 |
| 17 | `/courses/de-zoomcamp/2027/project/project-attempt-2` | 17 |
| 18 | `/events/451/hireable-with-ai-3-ai-engineering-how-to-build-apps-on-top-of` | 17 |
| 19 | `/courses/production-ai-agents-generative-media/2026/homework/module2` | 16 |
| 20 | `/courses/de-zoomcamp/2027` | 15 |

### `aishippinglabs.com`

- **Request hosts:** `aishippinglabs.com, www.aishippinglabs.com`
- **Observed log window (UTC):** `2026-12-08T00:15:05.126116044Z` .. `2026-12-22T10:18:52.837176797Z` (full 14-day hot retention window)
- **Total requests:** 47,718

#### Traffic by segment

| Group | Requests | Share |
|---|---:|---:|
| `search_crawlers` | 603 | 1.26% |
| `ai_agents` | 86 | 0.18% |
| `everything_else` | 47,029 | 98.56% |

#### AI agents breakdown

| Rule | Vendor | Requests | Share of AI agents |
|---|---|---:|---:|
| `chatgpt_user` | OpenAI | 59 | 68.60% |
| `claude_code` | Anthropic | 9 | 10.47% |
| `exa_user` | Exa | 7 | 8.14% |
| `duckassist` | DuckDuckGo | 6 | 6.98% |
| `claude_user` | Anthropic | 5 | 5.81% |

(Combined Anthropic/Claude agents: 14 requests, 16.28% of AI agents; OpenAI/ChatGPT agents: 59 requests, 68.60%.)

#### AI agents top 20 requested pages

| Rank | Path | Requests |
|---:|---|---:|
| 1 | `/blog/how-i-dropped-our-production-database-and-now-pay-10-more-for-aws` | 20 |
| 2 | `/courses/ai-buildcamp` | 13 |
| 3 | `/events/75/mcp-workshop` | 7 |
| 4 | `/blog/what-is-an-ai-engineer-based-on-job-descriptions` | 7 |
| 5 | `/events/74/freestyle-workshop-january-11-2027` | 5 |
| 6 | `/membership` | 4 |
| 7 | `/courses/product-shipping-with-ai` | 3 |
| 8 | `/courses/aihero` | 3 |
| 9 | `/events/76/durability-workshop` | 2 |
| 10 | `/blog/chatgpt-data-viewer-tool-to-search-and-visualize-chatgpt-history` | 2 |
| 11 | `/blog/ai-engineering-interview-process` | 2 |
| 12 | `/workshops` | 2 |
| 13 | `/interview/home-assignments` | 1 |
| 14 | `/blog/how-to-join-ai-engineering-buildcamp` | 1 |
| 15 | `/courses/aihero/day-3/building-a-test-set` | 1 |
| 16 | `/workshops/full-stack-vibe-coding` | 1 |
| 17 | `/blog/sqlitesearch` | 1 |
| 18 | `/courses/aihero/day-4/llm-judge` | 1 |
| 19 | `/courses/ai-buildcamp/agents/agentic-rag/agentic-loop` | 1 |
| 20 | `/workshops/jev-for-llm-evaluations/jev-judge` | 1 |
