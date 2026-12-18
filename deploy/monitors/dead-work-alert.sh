#!/bin/sh
# Mail the dead-work notice from the production host, never through Relay.
#
# Runs hourly from /etc/cron.d/dtc-website-dead-work-alert on the host that
# serves production (contabo-c). Asks the running worker container for the
# notice (`manage.py dead_work_alert`: subject, blank line, body; empty when
# no notice is due) and mails a non-empty answer with the host's own msmtp
# account, which talks to SES directly. The website to Relay mail path is the
# thing being watched, so the notice must not travel on it.
#
# When the check itself cannot run (no worker container, the command fails),
# that is mailed too, at most once per day.
#
# Install or update (idempotent), from a workstation:
#   deploy/monitors/install-dead-work-alert.sh [ssh-host]
#
# Usage on the host:
#   dead-work-alert.sh            the hourly run
#   dead-work-alert.sh --drill    mail a labelled drill notice
#   dead-work-alert.sh --digest   mail the 24-hour digest now
#   DRY_RUN=1 dead-work-alert.sh --digest   print the mail, send nothing
set -eu

ALERT_TO="${ALERT_TO:-dev@dtcdev.click}"
ALERT_FROM="${ALERT_FROM:-alerts@dtcdev.click}"
MSMTP_ACCOUNT="${MSMTP_ACCOUNT:-alerts}"
WORKER_PREFIX="${WORKER_PREFIX:-worker-}"
STATE_DIR="${STATE_DIR:-/var/lib/dtc-website-dead-work-alert}"
DRY_RUN="${DRY_RUN:-0}"

mkdir -p "$STATE_DIR"

send_mail() {
  # $1 subject, stdin body
  {
    printf 'From: DTC Alerts <%s>\n' "$ALERT_FROM"
    printf 'To: %s\n' "$ALERT_TO"
    printf 'Subject: %s\n' "$1"
    printf 'Content-Type: text/plain; charset=UTF-8\n'
    printf '\n'
    cat
  } | if [ "$DRY_RUN" = "1" ]; then cat; else msmtp -a "$MSMTP_ACCOUNT" -- "$ALERT_TO"; fi
}

check_failed() {
  # $1 reason. One mail per day: the hourly run would repeat it 24 times.
  today="$(date -u +%Y%m%d)"
  stamp="$STATE_DIR/check-failed-$today"
  echo "$(date -u +%FT%TZ) dead-work-alert: check failed: $1" >&2
  if [ -e "$stamp" ]; then
    return 0
  fi
  printf 'The dead-work check could not run on %s: %s\n\nDead jobs and dead email deliveries are not being watched until this is fixed.\nRunbook: _docs/runbooks/dead-work-alert.md (DataTalksClub/website)\n' \
    "$(hostname)" "$1" |
    send_mail "[datatalks.club] dead work: the check itself failed ($1)"
  if [ "$DRY_RUN" != "1" ]; then
    find "$STATE_DIR" -name 'check-failed-*' -mtime +7 -delete
    : > "$stamp"
  fi
}

container="$(docker ps --filter "name=^${WORKER_PREFIX}" --filter status=running --format '{{.Names}}' | head -n 1)"
if [ -z "$container" ]; then
  check_failed "no running worker container"
  exit 1
fi

out="$(mktemp)"
trap 'rm -f "$out"' EXIT HUP INT TERM
if ! timeout 300 docker exec "$container" python manage.py dead_work_alert "$@" > "$out" 2> "$out.err"; then
  rm -f "$out.err"
  check_failed "manage.py dead_work_alert failed"
  exit 1
fi
rm -f "$out.err"

if [ ! -s "$out" ]; then
  echo "$(date -u +%FT%TZ) dead-work-alert: nothing to report"
  exit 0
fi

subject="$(head -n 1 "$out")"
tail -n +3 "$out" | send_mail "$subject"
echo "$(date -u +%FT%TZ) dead-work-alert: sent: $subject"
