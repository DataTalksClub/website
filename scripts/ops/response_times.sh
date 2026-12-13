#!/bin/bash
# Real-traffic response times for the datatalks.club production web service.
#
# Source: gunicorn access log of the Coolify "website-production-rolling-web"
# containers, shipped by Vector into VictoriaLogs on contabo-a (127.0.0.1:9428,
# ~2 weeks retention).  Static files (/static/*) are excluded.  Lines written
# since 7 Dec 2026 carry auth=user|session|anon|-, authenticated=true|false, route, duration_ms and pcache=hit|stale|miss|bypass|-
# (core/access_log_context.py); older lines have neither.  stale (since the
# stale-while-refresh deploy) is a stored page served past its invalidation
# while the worker re-renders it, not a synchronous render.  authenticated=true
# means a Django session cookie was present or a user resolved.  Since t4291u
# the request line carries the route template, not the concrete path.
#
# Usage, from any box with SSH to contabo-a:
#   ssh contabo-a 'bash -s' < scripts/ops/response_times.sh [hourly|auth|split|paths|pcache] [window]
#   hourly  p50/p95/p99 + request count per hour         (default, window 24h)
#   auth    the same, split by authenticated=true|false per hour
#   split   p50/p95/p99 + count by authenticated over the whole window (window 1h);
#           the hourly response-time report uses: split 1h
#   paths   the 25 routes with the most total server time (window 1h)
#   pcache  anonymous traffic (authenticated=false) per hour and pcache value:
#           request count + p50/p95/p99, so hit vs miss ratio and latency come
#           from one table (window 24h).  Intake 758f25b5 AC3 uses pcache 24h
#           windows before and after the shared-cache cutover.
# Output: one JSON object per row (VictoriaLogs jsonl).
set -euo pipefail
MODE=${1:-hourly}
WINDOW=${2:-}
VL=${VL:-http://127.0.0.1:9428/select/logsql/query}
BASE='label.coolify.resourceName:~"website-production-rolling-web" "HTTP/1.1\""
| extract '"'"'"<method> <path> HTTP/1.1" <status> <size> <dur_us> '"'"'
| filter path:!~"^/static/"
| math dur_us/1000 as ms'
# The trailing space bounds the value: without it extract takes the rest of the
# line.  Lines from before the t4291u deploy have no authenticated= and drop out.
AUTHENTICATED='| extract " authenticated=<authenticated> "
| filter authenticated:in(true, false)'
case "$MODE" in
  hourly)
    Q="_time:${WINDOW:-24h} $BASE
| stats by (_time:1h) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (_time)" ;;
  auth)
    Q="_time:${WINDOW:-24h} $BASE $AUTHENTICATED
| stats by (_time:1h, authenticated) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (_time, authenticated)" ;;
  split)
    Q="_time:${WINDOW:-1h} $BASE $AUTHENTICATED
| stats by (authenticated) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (authenticated)" ;;
  paths)
    Q="_time:${WINDOW:-1h} $BASE
| stats by (method, path) count() requests, sum(ms) total_ms, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms
| sort by (total_ms desc) | limit 25" ;;
  pcache)
    Q="_time:${WINDOW:-24h} $BASE $AUTHENTICATED
| filter authenticated:in(false)
| extract \" pcache=<pcache> \"
| stats by (_time:1h, pcache) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (_time, pcache)" ;;
  *) echo "usage: response_times.sh [hourly|auth|split|paths|pcache] [window]" >&2; exit 64 ;;
esac
curl -fsS "$VL" --data-urlencode "query=$Q"
