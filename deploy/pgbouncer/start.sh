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
#
# Databases served:
#   <PGB_DB_NAME>          transaction pooling: web replicas and the worker
#   <PGB_DB_NAME>_session  session pooling: deploy migrations only
#                          (core.management.commands.web_bootstrap)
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

conf=/tmp/pgb
mkdir -p "$conf"
session_db="$PGB_DB_NAME"_session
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
host $PGB_DB_NAME,$session_db all 0.0.0.0/0 scram-sha-256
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

exec pgbouncer "$conf/pgbouncer.ini"
