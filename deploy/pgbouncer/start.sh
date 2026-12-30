#!/bin/sh
# PgBouncer in front of the website primary (intake 2c77c9e3).
#
# Renders the PgBouncer configuration from the Coolify service environment
# into /tmp/pgb (mode 600, never logged) and execs PgBouncer.  Runbook:
# _docs/runbooks/website-pgbouncer.md.  The script deliberately uses plain
# $NAME expansions only, never the braced form, because Coolify may
# interpolate braced variables in service files.
#
# Required environment (Coolify service env; values are never printed):
#   PGB_UPSTREAM_HOST, PGB_UPSTREAM_PORT  current primary
#   PGB_DB_NAME, PGB_DB_USER, PGB_DB_PASSWORD  the website database and role
#   PGB_POOL_SIZE, PGB_RESERVE_POOL_SIZE,
#   PGB_MAX_DB_CONNECTIONS, PGB_MAX_CLIENT_CONN  limits
# Optional:
#   PGB_READ_HOST, PGB_READ_PORT  standby for the read alias (both or neither)
#
# Databases served:
#   <PGB_DB_NAME>          transaction pooling: web replicas and the worker
#   <PGB_DB_NAME>_session  session pooling: deploy migrations only
#                          (core.management.commands.web_bootstrap)
#   <PGB_DB_NAME>_replica  transaction pooling to PGB_READ_HOST, same database
#                          name and role: the web apps' READ_DATABASE_URL, so
#                          reads move with a RELOAD instead of a deploy
#   pgbouncer              admin console; pgb_admin / pgb_stats over the
#                          unix socket inside the container only
set -eu
umask 077

for name in PGB_UPSTREAM_HOST PGB_UPSTREAM_PORT PGB_DB_NAME PGB_DB_USER PGB_DB_PASSWORD \
  PGB_POOL_SIZE PGB_RESERVE_POOL_SIZE PGB_MAX_DB_CONNECTIONS \
  PGB_MAX_CLIENT_CONN; do
  if ! printenv "$name" >/dev/null 2>&1 || [ -z "$(printenv "$name")" ]; then
    echo "website-pgbouncer: missing required environment $name" >&2
    exit 64
  fi
done
case "$PGB_DB_NAME" in
  *[!a-z0-9_]*) echo "website-pgbouncer: PGB_DB_NAME must be [a-z0-9_]" >&2; exit 64 ;;
esac
# The website primary left pg-shared on contabo-b (WireGuard 10.100.0.2) in
# December 2026.  On 2026-12-15 a recreate with that stale upstream sent
# production writes to the retired copy for seven minutes, so the production
# database is never served from that address again.
if [ "$PGB_DB_NAME" = website ]; then
  for target in "$PGB_UPSTREAM_HOST" "$(printenv PGB_READ_HOST || true)"; do
    if [ "$target" = 10.100.0.2 ]; then
      echo "website-pgbouncer: 10.100.0.2 is the retired website primary; refusing to serve it" >&2
      exit 64
    fi
  done
fi

# The cutover scripts edit /tmp/pgb/pgbouncer.ini; PGB_CONF_DIR is for tests.
conf=$(printenv PGB_CONF_DIR || echo /tmp/pgb)
mkdir -p "$conf"
session_db="$PGB_DB_NAME"_session
read_db="$PGB_DB_NAME"_replica
read_host=$(printenv PGB_READ_HOST || true)
read_port=$(printenv PGB_READ_PORT || true)
served="$PGB_DB_NAME,$session_db"
if [ -n "$read_host$read_port" ]; then
  if [ -z "$read_host" ] || [ -z "$read_port" ]; then
    echo "website-pgbouncer: set both PGB_READ_HOST and PGB_READ_PORT, or neither" >&2
    exit 64
  fi
  case "$read_host" in
    *[!a-z0-9.-]*) echo "website-pgbouncer: PGB_READ_HOST must be [a-z0-9.-]" >&2; exit 64 ;;
  esac
  case "$read_port" in
    *[!0-9]*) echo "website-pgbouncer: PGB_READ_PORT must be a number" >&2; exit 64 ;;
  esac
  served="$served,$read_db"
fi
# Console users get a random password nobody knows; hba lets them in over the
# local socket only.  Only the website role is reachable over TCP.
console_password=$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')
quote() { printf '%s' "$1" | sed 's/"/""/g'; }

{
  printf '"%s" "%s"\n' "$(quote "$PGB_DB_USER")" "$(quote "$PGB_DB_PASSWORD")"
  printf '"pgb_admin" "%s"\n' "$console_password"
  printf '"pgb_stats" "%s"\n' "$console_password"
} > "$conf/userlist.txt"

cat > "$conf/hba.conf" <<EOF
local pgbouncer pgb_admin trust
local pgbouncer pgb_stats trust
host $served all 0.0.0.0/0 scram-sha-256
EOF

upstream="host=$PGB_UPSTREAM_HOST port=$PGB_UPSTREAM_PORT dbname=$PGB_DB_NAME"
# min_pool_size stays 0.  PgBouncer 1.26.1 keeps refilling min_pool_size
# while a single database is paused (janitor.c check_pool_size only checks
# the global pause), PAUSE kills that login, and RESUME then fails waiting
# clients with "server login has been failing, cached error: pause mode"
# (seen on the 2026-12-08 dev rehearsal).
cat > "$conf/pgbouncer.ini" <<EOF
[databases]
$PGB_DB_NAME = $upstream pool_size=$PGB_POOL_SIZE min_pool_size=0 reserve_pool_size=$PGB_RESERVE_POOL_SIZE
$session_db = $upstream pool_mode=session pool_size=2 min_pool_size=0 reserve_pool_size=0
EOF
# The read alias lists dbname first on purpose: the cutover and rollback
# scripts (machine-management deployments/website-db-move) repoint the
# primary by rewriting "host=H port=P dbname=D " and must never match it.
if [ -n "$read_host" ]; then
  echo "$read_db = dbname=$PGB_DB_NAME host=$read_host port=$read_port pool_size=$PGB_POOL_SIZE min_pool_size=0 reserve_pool_size=$PGB_RESERVE_POOL_SIZE" >> "$conf/pgbouncer.ini"
fi
cat >> "$conf/pgbouncer.ini" <<EOF

[pgbouncer]
listen_addr = 0.0.0.0
listen_port = 6432
unix_socket_dir = /tmp
pidfile = $conf/pgbouncer.pid
auth_type = hba
auth_hba_file = $conf/hba.conf
auth_file = $conf/userlist.txt
admin_users = pgb_admin
stats_users = pgb_stats
pool_mode = transaction
max_client_conn = $PGB_MAX_CLIENT_CONN
max_db_connections = $PGB_MAX_DB_CONNECTIONS
reserve_pool_timeout = 2
server_connect_timeout = 5
server_login_retry = 1
server_lifetime = 3600
server_idle_timeout = 600
server_check_delay = 30
server_tls_sslmode = prefer
; New queries wait this long for a server connection, including during PAUSE.
query_wait_timeout = 30
client_idle_timeout = 0
; Rejected rather than silently dropped: see core.bootstrap pool_mode.
ignore_startup_parameters =
stats_period = 60
log_connections = 0
log_disconnections = 0
log_pooler_errors = 1
EOF

# Container restarts after an unclean shutdown (e.g. host reboot) leave a
# stale pidfile in $conf; start.sh is PID 1 so no PgBouncer is running yet.
rm -f "$conf/pgbouncer.pid"

exec pgbouncer "$conf/pgbouncer.ini"
