# PgBouncer in front of the website primary

Hub intake `2c77c9e3` (website), serving the database move of intake `78768c42`
(machine-management `docs/website-db-colocation-2026-12-08.md`, option (a)).
The website reaches its **primary** through PgBouncer on contabo-a in
transaction pooling mode. Then the database cutover can `PAUSE` writes, promote
the new primary, repoint and `RESUME` with no failed request. Reads
(`READ_DATABASE_URL` -> `pg-standby-shared`) stay direct.

## Pieces

| Piece | Where |
| --- | --- |
| PgBouncer image | `edoburu/pgbouncer:v1.26.1-p0`, pinned by digest in `deploy/pgbouncer/coolify_service.py` |
| Config | rendered at start by `deploy/pgbouncer/start.sh` from the Coolify service env (`PGB_*`) into `/tmp/pgb` |
| Coolify services (project `dtc-prod`, server contabo-a, network `coolify`) | `website-pgbouncer-prod` (prod web replicas + worker, db `website`), `website-pgbouncer-dev` (`i1hqnjp226yezghj85zwaatl`; staging web + worker, db `website_dev`) |
| Listen | `<service name>:6432` on the `coolify` network only; no published port, Traefik disabled |
| Limits | 1 CPU, 256 MiB, `max_client_conn` 400, `max_db_connections` 28 (prod; pg-shared has `max_connections=100`) |
| Health check | `psql -h /tmp -U pgb_stats pgbouncer -c 'SHOW VERSION'` every 10 s (independent of the upstream, so a PAUSE never marks it unhealthy) |
| Databases | `<db>`: transaction pool for serving. `<db>_session`: 2-connection session pool used only by deploy migrations. `pgbouncer`: admin console |
| Console users | `pgb_admin` (PAUSE/RESUME/RELOAD) and `pgb_stats` (SHOW only), unix socket inside the container only (hba `local ... trust`); TCP is refused |
| Stats | `SHOW POOLS`, `SHOW STATS`, `SHOW SERVERS`, `SHOW CLIENTS` on the console; `stats_period = 60` writes a stats line to the container log every minute |

## Django side (`DATABASE_POOL_MODE=transaction`)

`core/bootstrap.py` changes the `default` alias when the app env has
`DATABASE_POOL_MODE=transaction`:

- `DISABLE_SERVER_SIDE_CURSORS = True`, so `QuerySet.iterator()` no longer opens
  named cursors that would outlive their transaction.
- No `options` startup parameter. PgBouncer rejects startup parameters it
  cannot track, and PostgreSQL does not report these timeouts, so PgBouncer
  could not re-apply them per client. The serving timeouts are role defaults
  instead:

  ```sql
  ALTER ROLE website_app IN DATABASE website SET statement_timeout = '30s';
  ALTER ROLE website_app IN DATABASE website SET lock_timeout = '5s';
  ALTER ROLE website_app IN DATABASE website SET idle_in_transaction_session_timeout = '1min';
  -- same three for website_dev IN DATABASE website_dev
  ```

  `web_bootstrap` refuses to start a pooled release unless `SHOW` returns
  exactly these values.
- `CONN_MAX_AGE = 600` and `CONN_HEALTH_CHECKS = True`. The client connection
  goes to a PgBouncer on the same host and is cheap to reopen. A PgBouncer
  restart or a dropped client then costs a reconnect, not a 500.
- Deploy migrations (`web_bootstrap`) connect to `<db>_session` and run
  `SET statement_timeout = 120000` on that session. In the transaction pool
  that `SET` would leak to other clients.

Without `DATABASE_POOL_MODE` the old direct behaviour is unchanged. The env
var must be set together with a `DATABASE_URL` that points at PgBouncer
(`coolify_service.py point` sets both).

The Hetzner `coolify-rolling-web` follower syncs only
`VERSION`/`SOURCE_SHA`/`IMAGE_DIGEST` and its own config env into the prod
apps. `DATABASE_URL` is destination-owned, so it keeps whatever the app has.

## Operating

Admin console (on contabo-a):

```bash
C=$(sudo docker ps -q --filter name=website-pgbouncer-prod)
sudo docker exec "$C" psql -h /tmp -p 6432 -U pgb_stats pgbouncer -c 'SHOW POOLS'
sudo docker exec "$C" psql -h /tmp -p 6432 -U pgb_stats pgbouncer -c 'SHOW STATS'
```

### PAUSE / RESUME (the cutover hold)

Use the **global** `PAUSE;` / `RESUME;` in **one** console session. That
pauses `website` and `website_session` together, and it avoids the
`docker exec` start-up cost (~0.3-0.6 s per call) inside the hold:

```bash
{ echo 'PAUSE;'; sleep 1; echo 'SHOW POOLS;'
  # ... cutover steps here: wait for replay LSN, promote, edit host=/port= ...
  echo 'RELOAD;'; echo 'RESUME;'; } |
  sudo docker exec -i "$C" psql -h /tmp -p 6432 -U pgb_admin pgbouncer -At
```

`PAUSE` waits for in-flight transactions and closes the server connections.
New queries wait (`cl_waiting` in `SHOW POOLS`) instead of failing, for up to
`query_wait_timeout = 30` s. `RESUME` releases them. The PgBouncer log has
millisecond `PAUSE command issued` / `RESUME command issued` lines that
measure the hold.

`min_pool_size` must stay 0. PgBouncer 1.26.1 keeps refilling
`min_pool_size` while a single database is paused, because janitor.c
`check_pool_size` only checks the global pause mode. The pause kills that
login, and right after `RESUME` waiting clients fail with
`server login has been failing, cached error: pause mode (server_login_retry)`.
The dev rehearsal on 2026-12-08 hit exactly this, with one HTTP 500 at
RESUME + 80 ms.

Rehearsal on dev (2026-12-08 17:25 UTC, staging web + worker through
`website-pgbouncer-dev`, a per-second probe of 4 dev pages, pgbench 2 clients
at 20 tps through the pooler): `PAUSE;` at 17:25:55.497, `RESUME;` at
17:25:57.367 (hold 1.87 s). pgbench: 785 transactions, 0 failed. Probe:
every request from PAUSE - 19 s to RESUME + 21 s returned 200, slowest 2.8 s.
The script is in the intake notes.

### Repoint during the cutover

Inside one PAUSE: edit `host=`/`port=` on both database lines of
`/tmp/pgb/pgbouncer.ini` in the container, then `RELOAD;` and `RESUME;`. Then
set `PGB_UPSTREAM_HOST`/`PGB_UPSTREAM_PORT` in the Coolify service env, so
that a restart keeps the new target.

### Restarts

Do not restart PgBouncer casually. Its persistent Django clients lose their
connection: the health check reconnects them at the next request, but a
request already in flight fails. Apply config with `RELOAD`. A compose change
needs `apply --compose-only` plus a deliberate restart, which on prod belongs
in a maintenance window.

## Introducing / removing it (zero downtime)

```bash
python3 -m deploy.pgbouncer.coolify_service apply --name website-pgbouncer-prod \
  --source-app nax9srpks6z7w1jgpebiuwuo                 # creates the service, copies credentials
# start it in Coolify, wait for healthy, check SHOW POOLS through a test connection
python3 -m deploy.pgbouncer.coolify_service point --app d18vjytnnuq6xyzi71ulnnhk \
  --service-host website-pgbouncer-prod                 # sets DATABASE_URL + DATABASE_POOL_MODE
# deploy that app (health-gated rolling); old containers drain on their direct connections
# repeat for nax9srpks6z7w1jgpebiuwuo, then the worker service k7iwuoavkuajhiyhrvpgovr2
```

Run a per-second probe (`/health/ready` plus cache-busted real pages) during
every step, and watch the access log (VictoriaLogs, all real traffic) for 5xx.
Roll back with `point ... --direct` plus a rolling deploy of that app.
