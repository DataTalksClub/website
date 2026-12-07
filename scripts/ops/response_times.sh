#!/bin/bash
# Real-traffic response times for the datatalks.club production web service.
#
# Source: gunicorn access log of the Coolify "website-production-rolling-web"
# containers, shipped by Vector into VictoriaLogs on contabo-a (127.0.0.1:9428,
# ~2 weeks retention).  Static files (/static/*) are excluded.  Lines written
# since 7 Dec 2026 carry auth=user|session|anon|-, authenticated=true|false, route, duration_ms and pcache=hit|miss|bypass|-
# (core/access_log_context.py); older lines have neither.
#
# Usage, from any box with SSH to contabo-a:
#   ssh contabo-a 'bash -s' < scripts/ops/response_times.sh [hourly|auth|paths] [window]
#   hourly  p50/p95/p99 + request count per hour         (default, window 24h)
#   auth    the same, split by auth (logged-in vs anon) per hour
#   paths   the 25 paths with the most total server time  (window 1h)
# Output: one JSON object per row (VictoriaLogs jsonl).
set -euo pipefail
MODE=${1:-hourly}
WINDOW=${2:-}
VL=${VL:-http://127.0.0.1:9428/select/logsql/query}
BASE='label.coolify.resourceName:~"website-production-rolling-web" "HTTP/1.1\""
| extract '"'"'"<method> <path> HTTP/1.1" <status> <size> <dur_us> '"'"'
| filter path:!~"^/static/"
| math dur_us/1000 as ms'
case "$MODE" in
  hourly)
    Q="_time:${WINDOW:-24h} $BASE
| stats by (_time:1h) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (_time)" ;;
  auth)
    # authenticated=true|false exists on lines written since the t4291u deploy;
    # older lines (auth= only) fall into authenticated="" .
    Q="_time:${WINDOW:-24h} $BASE
| extract 'authenticated=<authenticated>'
| stats by (_time:1h, authenticated) count() requests, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms, quantile(0.99, ms) p99_ms
| sort by (_time, authenticated)" ;;
  paths)
    Q="_time:${WINDOW:-1h} $BASE
| stats by (method, path) count() requests, sum(ms) total_ms, quantile(0.5, ms) p50_ms, quantile(0.95, ms) p95_ms
| sort by (total_ms desc) | limit 25" ;;
  *) echo "usage: response_times.sh [hourly|auth|paths] [window]" >&2; exit 64 ;;
esac
curl -fsS "$VL" --data-urlencode "query=$Q"
