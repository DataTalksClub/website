# PgBouncer in front of the website primary

> **Status, 24 Dec 2026: production no longer uses this PgBouncer.** Since
> 16 Dec the production web apps and the worker run on contabo-c and connect
> straight to the primary, `pg-website:5432` on the same host
> (`DATABASE_POOL_MODE` empty, `READ_DATABASE_URL` empty).
> `website-pgbouncer-prod` is stopped; staging still runs
> `website-pgbouncer-dev` on contabo-b. The `website` database left in
> `pg-shared` on contabo-b (`10.100.0.2`) is retired and read-only. On
> 15 Dec a host-side recreate of this PgBouncer picked up a stale on-disk
> `.env` with `PGB_UPSTREAM_HOST=10.100.0.2` and production wrote to that
> copy for seven minutes. Since then: `start.sh` refuses that address for
> the `website` database, and the `website-db-target` check in
> machine-management `monitors/README.md` pages when anything serving
> production points elsewhere than the live primary. Before any recreate,
> compare the service directory `.env` on the node with the Coolify env:
> Coolify rewrites that file only on its own deploy. The sections below
> describe the 8-16 Dec layout on contabo-a.

Hub intake `2c77c9e3` (website), serving the database move of intake `78768c42`
(machine-management `docs/website-db-colocation-2026-12-08.md`, option (a)).
The website reaches its **primary** through PgBouncer on contabo-a in
transaction pooling mode. Then the database cutover can `PAUSE` writes, promote
the new primary, repoint and `RESUME` with no failed request. Reads
(`READ_DATABASE_URL`) go through the same PgBouncer's read alias `<db>_replica`
to the local standby `pg-website`, so that after the cutover reads and writes
are on one instance, and a rollback moves reads with a `RELOAD` (see "Reads
through the read alias").

## Pieces

| Piece | Where |
| --- | --- |
| PgBouncer image | `edoburu/pgbouncer:v1.26.1-p0`, pinned by digest in `deploy/pgbouncer/coolify_service.py` |
| Config | rendered at start by `deploy/pgbouncer/start.sh` from the Coolify service env (`PGB_*`) into `/tmp/pgb` |
| Coolify services (project `dtc-prod`, server contabo-a, network `coolify`) | `website-pgbouncer-prod` (`wktcl8offpggqwei2kqpim0i`; prod web replicas + worker, db `website`), `website-pgbouncer-dev` (`i1hqnjp226yezghj85zwaatl`; staging web + worker, db `website_dev`) |
| Listen | `<service name>:6432` on the `coolify` network only; no published port, Traefik disabled |
| Limits | 1 CPU, 256 MiB, nofile 4096, `max_client_conn` 400; prod `pool_size` 16 + reserve 4, `max_db_connections` 24 (pg-shared has `max_connections=100`) |
| Health check | `psql -h /tmp -U pgb_stats pgbouncer -c 'SHOW VERSION'` every 10 s (independent of the upstream, so a PAUSE never marks it unhealthy) |
| Databases | `<db>`: transaction pool for serving. `<db>_session`: 2-connection session pool used only by deploy migrations. `<db>_replica` (when `PGB_READ_HOST`/`PGB_READ_PORT` are set): transaction pool to the standby, same database name and role, for `READ_DATABASE_URL`. `pgbouncer`: admin console |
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

The read alias line is written as `<db>_replica = dbname=<db> host=... port=...`
(dbname first) so that the cutover and rollback scripts, which rewrite
`host=H port=P dbname=<db> `, never touch it. Before the cutover it points at
`pg-website` (a standby of pg-shared); after promotion it is the primary
itself, so the read-your-own-writes check is always satisfied.

### Reads through the read alias (`READ_DATABASE_URL`)

The web apps' `READ_DATABASE_URL` is `<role>@website-pgbouncer-<env>:6432/<db>_replica`
with `READ_DATABASE_POOL_MODE=transaction`. That pool mode gives the `replica`
alias the same treatment as `default` (no startup `options`, server-side
cursors off, 600 s client lifetime with health checks), and `web_bootstrap`
refuses to start unless the read alias answers with the role timeouts. The
readiness check only covers `default`, so this keeps a broken read path out of
a rolling deploy. The router's pin check (`pg_current_wal_lsn()` on `default`,
`pg_last_wal_replay_lsn()` on `replica`) works unchanged through the pooler:
each is one statement.

Adding the alias to a running PgBouncer (no restart; contabo-a, root):

```bash
# 1. store it for future restarts: compose from this repo + service env, app env
python3 -m deploy.pgbouncer.coolify_service --token-file $TF apply --name website-pgbouncer-prod --compose-only
python3 -m deploy.pgbouncer.coolify_service --token-file $TF point-read \
  --app nax9srpks6z7w1jgpebiuwuo --service-host website-pgbouncer-prod --read-host pg-website
python3 -m deploy.pgbouncer.coolify_service --token-file $TF point-read \
  --app d18vjytnnuq6xyzi71ulnnhk --service-host website-pgbouncer-prod
# 2. live: add the line + hba entry, RELOAD (pool sizes copied from the service env)
C=$(docker ps -q --filter name=website-pgbouncer-prod)
docker exec $C sed -i '/^website_session = /a website_replica = dbname=website host=pg-website port=5432 pool_size=16 min_pool_size=0 reserve_pool_size=4' /tmp/pgb/pgbouncer.ini
docker exec $C sed -i 's/^host website,website_session all /host website,website_session,website_replica all /' /tmp/pgb/hba.conf
docker exec $C psql -h /tmp -p 6432 -U pgb_admin pgbouncer -c 'RELOAD'
# 3. rolling deploy, web-migrate app first (its web_bootstrap checks the alias), then the other
```

Moving reads (rollback step 4 of machine-management
`deployments/website-db-move/RUNBOOK.md`, or a standby problem), no deploy:

```bash
docker exec $C sed -i 's/^website_replica = dbname=website host=pg-website port=5432 /website_replica = dbname=website host=pg-standby-shared port=5432 /' /tmp/pgb/pgbouncer.ini
docker exec $C psql -h /tmp -p 6432 -U pgb_admin pgbouncer -c 'RELOAD'
# persist for restarts (READ_DATABASE_URL is unchanged, so no app deploy):
python3 -m deploy.pgbouncer.coolify_service --token-file $TF point-read \
  --app nax9srpks6z7w1jgpebiuwuo --service-host website-pgbouncer-prod --read-host pg-standby-shared
```

PgBouncer closes the old server connections as they are released, so the move
completes within one transaction per connection. Fully back to direct reads:
`point-read ... --direct` and a rolling deploy of each web app.

Done on 2026-12-08: staging 18:49 UTC (also a PAUSE/RESUME with new client
connections arriving during a 1.87 s hold, 0 failed, and a read move by RELOAD
to `pg-standby-shared` and back under load, 0 failed). Production: alias added
by RELOAD at 18:55, then website 18:57:59-18:59:34 and website-b
19:01:13-19:02:49 UTC. Probe: 2042 requests, 0 failed. Access log 0 5xx.
`pg-standby-shared` `website_app` connections went from 15 to 0. Evidence is in
the intake `2c77c9e3` notes.

Probe rate: CloudFront rate-limits per source IP. A cache-busting probe of
7 req/s from the Hetzner host, on top of a 6 req/s probe, got that IP
403 at the edge for 4.5 minutes (the origin was unaffected). The origin itself
refuses requests that do not come through CloudFront. Keep the probes from
one IP at or below about 6 req/s in total, and run them from contabo-a as the
cutover runbook says.

### Restarts

Do not restart PgBouncer casually. Its persistent Django clients lose their
connection: the health check reconnects them at the next request, but a
request already in flight fails. Apply config with `RELOAD`. A compose change
needs `apply --compose-only` plus a deliberate restart, which on prod belongs
in a maintenance window.

## Introducing / removing it (zero downtime)

Pin production first, so that a CI promote cannot overlap a manual deploy
(`gh variable set PROD_PIN_VERSION --body <served version>`, and delete it
afterwards). On 2026-12-08 a manual deploy of the web-migrate app overlapped
a promote. Coolify skipped the promote's deploy for that app, and website-b
rolled a release whose migration had not run. Its candidate failed readiness
until the web-migrate app was deployed. Nothing was routed to it.

```bash
TF=<mode-600 Coolify token file>
python3 -m deploy.pgbouncer.coolify_service --token-file $TF apply --name website-pgbouncer-prod \
  --source-app nax9srpks6z7w1jgpebiuwuo --pool-size 16 --reserve-pool-size 4 --max-db-connections 24
# POST /api/v1/services/<uuid>/start, wait for healthy, test one read-only query through it
python3 -m deploy.pgbouncer.coolify_service --token-file $TF point \
  --app d18vjytnnuq6xyzi71ulnnhk --service-host website-pgbouncer-prod
# POST /api/v1/deploy?uuid=d18vjytnnuq6xyzi71ulnnhk (health-gated rolling); old container drains
# repeat for nax9srpks6z7w1jgpebiuwuo (web-migrate), then the worker service
# k7iwuoavkuajhiyhrvpgovr2 (point + POST /api/v1/services/<uuid>/restart)
```

Run a per-second probe (`/health/ready`, whose database and migration checks
use the default alias, plus real pages) during every step. Watch the access
log (VictoriaLogs, all real traffic) for 5xx. Roll back with
`point ... --direct` plus a rolling deploy of that app.

Done on 2026-12-08 17:30-17:35 UTC, in the order website-b, website, worker.
A probe of 3870 requests and 1010 real origin requests in the access log had
0 failures. pg-shared `website_app` connections fell from 25 to 7. Evidence is
in the intake `2c77c9e3` notes.
