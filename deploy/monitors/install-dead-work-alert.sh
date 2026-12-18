#!/usr/bin/env bash
# Install or update the dead-work notice on the production host (idempotent).
#
#   deploy/monitors/install-dead-work-alert.sh [ssh-host]   default: contabo-c
#
# Copies the script to /usr/local/sbin and the cron entry to /etc/cron.d.
# The host must already have msmtp with the `alerts` SES account (it is the
# account the Coolify healthcheck uses).
set -euo pipefail

HOST="${1:-contabo-c}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

scp -q "$HERE/dead-work-alert.sh" "$HOST:/tmp/dtc-website-dead-work-alert"
scp -q "$HERE/dead-work-alert.cron" "$HOST:/tmp/dtc-website-dead-work-alert.cron"
ssh "$HOST" 'sudo -n install -o root -g root -m 0755 /tmp/dtc-website-dead-work-alert /usr/local/sbin/dtc-website-dead-work-alert && sudo -n install -o root -g root -m 0644 /tmp/dtc-website-dead-work-alert.cron /etc/cron.d/dtc-website-dead-work-alert && command -v msmtp >/dev/null && echo installed'
