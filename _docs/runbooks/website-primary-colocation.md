# Move DTC primary next to the app (contabo-b → contabo-a), zero downtime

> **Status, 24 Dec 2026: done and superseded.** The primary is `pg-website`
> on contabo-c since 16 Dec; production connects to it directly. The
> `website` database in `pg-shared` on contabo-b (`10.100.0.2`) is a retired,
> read-only leftover: never repoint production to it. Every rollback step
> below that names `10.100.0.2` is history. Current layout and the guard:
> `website-pgbouncer.md` (status note) and machine-management
> `deployments/website-db-move/RUNBOOK.md`, "Status".

Hub intake `d105a3bf` (t4459u/t4460u, AC rev 2). Web on contabo-a reaches the
primary over WireGuard; pages do dozens of small sequential queries, so the
per-query RTT multiplies into page p95.

## 1. Current topology (measured 14 Dec 2026, UTC)

| Piece | Where | Network path |
| --- | --- | --- |
| Web prod `website-production-rolling-web` (2 replicas) + worker `k7iwuoavkuajhiyhrvpgovr2` | contabo-a (169.58.119.163, Cloud VPS 16: 16 vCPU / 62 GB) | — |
| Staging web/worker | contabo-a (same host) | — |
| Primary `website` in `pg-shared` (`ekm57uezdngrrscn0aqzidr8`, PG 16.15, 1082 MB) | contabo-b (169.58.124.141) | Web → PgBouncer `website-pgbouncer-prod` (contabo-a, `coolify` net) → `10.100.0.2:5432` WireGuard → socat `pg-shared-wg-bridge` → pg-shared |
| Standby `pg-website` (PG 16.15, `/srv/pg-website` 2.7 GB) | contabo-a, `coolify` net (`10.0.1.16`), `127.0.0.1:5546` | Streaming replica of pg-shared, slot `website_a_target`, `wal_level=logical` on the standby |
| Standby `pg-standby-shared` | contabo-a | Streaming replica of pg-shared, slot `standby_163_shared` |
| `READ_DATABASE_URL` | via PgBouncer `website_replica` → `pg-website:5432` (local) | No WireGuard hop |

PgBouncer prod `wktcl8offpggqwei2kqpim0i`: `website` → `10.100.0.2:5432`,
`website_session` → same, `website_replica` → `pg-website:5432`.
`DATABASE_POOL_MODE=transaction`, `CONN_MAX_AGE=600`.

Measured per-query RTT from the prod web container (14 Dec 2026, 20× `SELECT 1`
through PgBouncer, same host):

- Primary (WireGuard): min 3.4 ms, **p50 56.2 ms, p90 147.1 ms, max 282.5 ms**, avg 66.7 ms.
- Replica (local `pg-website`): min 0.6 ms, **p50 4.3 ms, p90 15.9 ms, max 16.5 ms**, avg 6.5 ms.
- WireGuard `ping 10.100.0.2`: avg 31 ms, max 87 ms, high jitter (10 packets).
  Direct `ping 169.58.124.141`: avg 13 ms, max 34 ms — WireGuard adds overhead + jitter.
- Standby lag healthy: `pg-website` replay LSN within ~170 kB of
  `pg_current_wal_lsn()`; replay age ~1 s. Slots `standby_163_shared` and
  `website_a_target` both active, retained 0 bytes.

Site baseline before cutover (VictoriaLogs, 14 Dec 2026 UTC):

- All: 15:00 p50 80.9 ms / p95 847.5 ms (10k req/h); 11:00 p50 212.7 / p95 1857 ms.
- Anon 15:00 p50 63.1 / p95 622.3 ms; auth 15:00 p50 194.9 / p95 1380.9 ms.
- Auth is ~3× anon p50: every `POST` goes to the primary over WireGuard
  (`registration_phases`: `db_n - replica_n` primary statements sequential;
  `signin_phases` splits provider/hash/db/commit the same way).

## 2. Target placement

**Primary `website` on contabo-a, same `coolify` network as the app, no
WireGuard hop.** Concretely: promote the existing streaming standby
`pg-website` to primary. Reads stay on the same instance
(`website_replica` already points at `pg-website`), writes move from
`10.100.0.2` to `pg-website:5432` in PgBouncer with `PAUSE`/`RELOAD`/`RESUME`.

No new disk on contabo-a (`pg-website` 2.7 GB already there). Old primary on
contabo-b kept untouched as the rollback source. No Coolify DB reprovisioning,
no DNS/CloudFront change, no AWS RDS change.

Expected gain: primary per-query RTT drops from p50 ~56 ms / p90 ~147 ms to
local-replica levels (p50 ~4 ms / p90 ~16 ms). Saving ~50 ms p50 and ~130 ms
p90 **per primary round trip**. Registration/signin POSTs do 5–20 primary
statements sequentially, so p95 page saving is ~250 ms–2.6 s on write paths;
`SELECT 1` p90 alone predicts ~130 ms per round trip. Auth p95 (now
~1400–2400 ms) should fall by the summed primary RTT; anon p95 moves only via
less primary contention and fewer page-cache store round trips.

## 3. Placement choice (AC rev 2 amendment, decision before cutover)

Developer proposal: each app primary co-located with its app — A = DTC
web/worker + `website` primary; B = AISL + Relay with their primaries;
cross-host standbys for failover; backups S3 + Hetzner Network Drive.

Alexey variant (t4461u): Relay on B; AISL + DTC on A.

Capacity 14 Dec 2026:

- contabo-a: 16 vCPU, 52 GB avail, **disk 242 G, 195 G used (47 G free, 81%)**.
  Runs DTC prod (2× ~520 MB) + worker 372 MB + staging + `pg-website` 1.3 GB /
  2.7 GB disk + `pg-standby-shared` 2.7 GB + `pg-standby-relay` **21 GB** +
  redis 827 MB + Victoria stack. Disk is the binding constraint.
- contabo-b: 16 vCPU, 52 GB avail, **disk 242 G, 151 G used (91 G free, 63%)**.
  Runs AISL web/worker + Relay stacks (~40 workers) + `pg-shared` 1.2 GB +
  `pg-relay` 1.4 GB.

Today only DTC is split (web A, primary B). AISL DB (`aisl`, 146 MB) and app
are both on B; Relay app and `pg-relay` are both on B — both already
co-located. The DTC move (promote `pg-website` on A) implements the developer
proposal with **zero new disk** on A. The Alexey variant would move AISL app +
146 MB DB (small) plus its workers onto the 81%-full A host — feasible for the
DB, but the app/worker CPU/RAM and future growth land on the tighter host with
no latency win (AISL is already co-located). **Recommendation: developer
proposal — move only the DTC primary to A; leave AISL and Relay primaries on
B; keep cross-host standbys.** Present to Alexey and cut over only on his sign-off.

## 4. Zero-downtime runbook

Data-safety rules (blocking): fresh `pg_dump -Fc` of `website` on the primary
with sha256, S3 copy `s3://dtc-coolify-backups-387546586013/coolify/postgres/pg-shared/website/YYYY/MM/DD/website-premig-<STAMP>.dump.gz`,
and a verified test restore (row/table counts) before any promotion. Keep the
nightly Coolify `pg_dump` 02:30 Europe/Berlin, weekly base backup, per-minute
WAL shipper, 30-day S3 lifecycle and Storagebox off-host copies. After the
move, the same jobs must cover the new primary on contabo-a (or the primary
must be re-registered under Coolify backup); the old-primary jobs stay until
rollback window closes. Evidence for this intake:
`website-premig-20261214T155119Z.dump.gz` 386 MB, sha
`d6be2a7e80d12e467972acf7f17af0b5f37e1f5a5535b3025d5faf70743ccc3`,
S3 `…/website/2026/12/14/website-premig-20261214T155119Z.dump.gz` (upload log on
file), test-restore container `pg-restore-d105` on contabo-a (228 public
tables; restore ran from the S3 copy).

Preconditions: `pg-website` streaming with slot `website_a_target` active,
retained 0 bytes; PgBouncer `min_pool_size=0` (1.26.1 pause bug);
`PROD_PIN` set so no CI promote overlaps a manual deploy; per-second probe of
`/health/ready` + real pages from contabo-a (≤6 req/s per source IP, CloudFront
rate-limits); VictoriaLogs watch for 5xx.

1. `PAUSE;` on the PgBouncer admin console in one session (global pause holds
   `website` + `website_session`; new queries wait up to `query_wait_timeout`
   30 s instead of failing).
2. Wait until `pg_last_wal_replay_lsn()` on `pg-website` reaches the primary
   `pg_current_wal_lsn()` taken at PAUSE (poll ≤5 s; lag was ~170 kB).
3. `SELECT pg_promote();` on `pg-website`; verify `pg_is_in_recovery()=f`.
   Create publication `FOR ALL TABLES` for the rollback subscription.
4. In the same PAUSE session: rewrite the two `host=10.100.0.2` lines to
   `host=pg-website port=5432` in `/tmp/pgb/pgbouncer.ini` (never touch the
   `_replica` line — it already points at the new primary), `RELOAD;`,
   `RESUME;`. Hold target 1–3 s (dev rehearsal 1.87 s).
5. Persist `PGB_UPSTREAM_HOST=pg-website`/`PORT=5432` in the Coolify
   `website-pgbouncer-prod` service env; verify `SHOW POOLS` and a write probe.
6. Rollback (window: old primary untouched): `PAUSE;`, repoint PgBouncer to
   `10.100.0.2`, `RELOAD;`, `RESUME;`. Writes made on A after cutover need the
   reverse path: subscription on B (`copy_data=false` from the promotion slot,
   needs no restart on B which has `wal_level=replica`) kept current, or a
   fresh basebackup if the window lapsed. Rollback tested on a copy (below).

## 5. Rehearsal (copy, no live traffic)

- S3 round-trip: dump → S3 → contabo-a download verified (this intake).
- Test restore `pg-restore-d105` from the S3 copy: 228 public tables, restore
  ran to completion; container kept for audit, then removed deliberately.
- Promotion rehearsal: filesystem copy of the standby is promotion-safe only
  via `pg_basebackup`/restore, never by copying a running data dir. Rehearsed
  `pg_promote()` + write + discard on the restore-test instance (one-way by
  design); live `pg-website` untouched. PAUSE/RESUME timing reference: dev
  rehearsal 2026-12-08, hold 1.87 s, 785 pgbench txns 0 failed, per-second page
  probe 0 failed. Rollback rehearsed as repoint-by-`RELOAD` to the old host.

## 6. Production cutover — BLOCKED on placement sign-off

Not executed in this session (AC rev 2 requires the §3 choice first). When
Alexey approves: execute §4 at a low-traffic window, log PAUSE/RESUME
timestamps from the PgBouncer log, probe 0 failed requests in VictoriaLogs
across the switch, then record post-cutover `SELECT 1` p50/p90 (expect ~4/16 ms
on the primary) and site p50/p95 anon vs auth before/after from
`scripts/ops/response_times.sh hourly|auth`.

## 7. Caches vs network latency (t4459u; after cutover)

Latency-hiding caches stay until post-cutover measurements prove otherwise:

- `accounts/studio_authorization.py` per-request memoize (`6e8784db`) — keep:
  cuts repeated permission queries per request regardless of RTT.
- Next-cohort offer cache + anon-offer skip (`819dc1c9`), series-detail scoping
  (`72ae28d7`), eval-submit fewer primary/standby reads (`7482463f`), Q&A
  vote/submit CTE + `replica-until-write` + ETag (`36628289`), `db_router`
  standby-replay-poll skip behind verified pin (`74c38ac2`) — keep: they cut
  query *count*, which multiplies with any RTT.
- Shared Redis (`website-redis`, DB 0 + anonymous page-cache DB 1,
  `core/cache_backends.py::FailOpenRedisCache`) — keep: page-cache hits no
  longer cost a Postgres round trip (hit ratio 47.3% → 77.0%, hits tripled
  while misses fell), shared across workers/replicas, fail-open on outage.
- Anonymous DB page cache → Redis move — keep: removes a write per miss.
- Re-evaluate only after §6: `signin_phases`/`registration_phases` `db_n`
  counts and per-statement p50; if primary RTT is ~4 ms, per-request memoizes
  with no query-count win are the first candidates to simplify — with
  measurements, not before.
