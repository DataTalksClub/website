#!/usr/bin/env bash
# Installed on the production Docker host as the forced command for the deploy key.
set -euo pipefail

http_code() {
  curl -s -o /dev/null -m 3 -w '%{http_code}' "$1" || true
}

# Use the rolling web label and the same HTTP readiness probes as deploy/oneoff.sh.
candidates="$(docker ps --filter status=running \
  --filter label=coolify.projectName=dtc-prod \
  --filter label=coolify.environmentName=production \
  --filter label=dtc.rolling-web.application \
  --format '{{.CreatedAt}}\t{{.ID}}' | sort -r | cut -f2)"

while IFS= read -r container; do
  [[ -n "$container" ]] || continue
  addresses="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{println .IPAddress}}{{end}}' "$container")" || continue
  while IFS= read -r address; do
    [[ -n "$address" ]] || continue
    [[ "$(http_code "http://$address:8099/ready")" != 503 ]] || break
    if [[ "$(http_code "http://$address:8000/health/ready")" == 200 ]]; then
      exec timeout 180 docker exec "$container" python manage.py indexnow_ping --wait-for-key
    fi
  done <<< "$addresses"
done <<< "$candidates"

echo "No ready production web container for IndexNow" >&2
exit 1
