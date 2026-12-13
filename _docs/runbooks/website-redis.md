# Shared Redis cache for the website

Hub intake `758f25b5` (t4286u).  The default Django cache used to be
`LocMemCache` (one per gunicorn process: 2 replicas x 2 workers = 4 cold,
unshared caches, wiped on `max_requests` recycle and on every deploy) and the
anonymous page cache used `DatabaseCache` (every lookup a Postgres round trip,
every store a DB write).  Both now share one in-memory Redis on contabo-a,
so fragment/data caches are shared across workers and replicas and
page-cache traffic stays off Postgres.

## Pieces

| Piece | Where |
| --- | --- |
| Redis image | `redis:7.4-alpine`, pinned by digest in `deploy/redis/coolify_service.py` (7.4.12) |
| Coolify service (project `dtc-prod`, server contabo-a, network `coolify`) | `website-redis` (`wfgyzblxacx6u13g0clomb4r`); DNS name `website-redis:6379` on the `coolify` network. Created 13 Dec 2026 from the repo render, replacing the manually-run container (10 Dec, no health check, invisible to Coolify) |
| Server flags | `--save "" --appendonly no` (pure cache, no persistence), `--maxmemory 2gb --maxmemory-policy allkeys-lru`, `--loglevel warning` |
| Limits | container `mem_limit: 2560m` (above redis `maxmemory` so the kernel OOM killer never fires first), `cpus: 1` |
| Health check | `redis-cli ping` every 10 s (the 10 Dec 2026 manual container had none) |
| Exposure | no published ports, Traefik disabled; reachable only from the `coolify` network |
| Django wiring | `CACHE_REDIS_URL=redis://website-redis:6379/0` on the prod web apps and worker; the anonymous page cache derives DB 1 from it (`core/cache_backends.py::_derive_anonymous_pages_redis_url`). DB 0 = `default`, DB 1 = `anonymous_pages`, key prefixes `dtc:<env>:...` |
| Outage behaviour | `core.cache_backends.FailOpenRedisCache`: every operation has 0.5 s socket timeouts and fails open to a render (a miss) with a rate-limited warning. Covered by `core/tests/test_redis_caches.py::PageCacheRedisCacheFailOpenTests` (unreachable Redis still serves `/` with 200) |

The repository is the source of truth for the service compose, mirroring the
PgBouncer pattern (`deploy/pgbouncer/coolify_service.py`,
`_docs/runbooks/website-pgbouncer.md`):

```bash
python3 -m deploy.redis.coolify_service render --name website-redis
python3 -m deploy.redis.coolify_service apply --name website-redis
python3 -m deploy.redis.coolify_service point --app d18vjytnnuq6xyzi71ulnnhk
```

`point --direct` clears `CACHE_REDIS_URL` so an app falls back to LocMem +
DatabaseCache.  Env changes take effect on the app's next (rolling) deploy.
Staging intentionally sets no `CACHE_REDIS_URL` (it warms nothing and serves
almost no traffic); add a `website-redis-dev` service and point staging at it
the same way if staging ever needs the Redis path.

## Memory budget (AC4, with intake fe5a0b4b: 2 replicas plus limits)

contabo-a has 62 GiB RAM.  Observed live 13 Dec 2026 (`docker stats`):

| Container | Limit | In use |
| --- | --- | --- |
| prod web `d18vjytnnuq6xyzi71ulnnhk` (replica A) + `nax9srpks6z7w1jgpebiuwuo` (migrate/rolling replica B) | 8 GiB each | ~0.5-0.7 GiB each |
| prod worker `k7iwuoavkuajhiyhrvpgovr2` | 1 GiB | ~0.2 GiB |
| `website-redis` | 2.5 GiB (redis `maxmemory` 2 GiB, live ~0.7 GiB) | ~0.7 GiB |
| `website-pgbouncer-prod` | 256 MiB | ~8 MiB |
| `victoria-metrics` + `obs-*` + staging web/worker | ~4 GiB combined limits | ~1.2 GiB |

Reservations total ~23 GiB of 62 GiB, so the new 2.5 GiB service fits the
existing budget with headroom; no replica limit changes were needed.
`maxmemory 2gb` sits below the 2.5 GiB container limit on purpose.

## Operating

```bash
sudo docker exec website-redis redis-cli INFO memory | grep -E "used_memory_human|maxmemory_human"
sudo docker exec website-redis redis-cli INFO keyspace   # db0 = default, db1 = anonymous_pages
sudo docker exec website-redis redis-cli -n 1 DBSIZE
```

Evictions are expected once `used_memory` approaches `maxmemory`
(`allkeys-lru`); a rising `evicted_keys` with a falling hit ratio (below)
means the working set outgrew 2 GiB.  A lost container only costs a cold
cache: the site degrades to rendering and rewarms (page refresher in the
worker, `PAGE_CACHE_REFRESH`).

## Before / after (AC3)

`scripts/ops/response_times.sh pcache` reports anonymous traffic per hour and
pcache value (count + p50/p95/p99); `split` reports the whole-window
authenticated split.  Both accept an absolute `_time:[start,end]` window.
Measured 13 Dec 2026 (VictoriaLogs on contabo-a):

| Window (UTC, anonymous) | n | hit/(hit+miss) | anon p50 / p95 |
| --- | --- | --- | --- |
| Before (DB page cache): 8 Dec 14:00 - 9 Dec 14:00 | 150,417 | **47.3%** (20,641 hit / 23,007 miss) | 11.2 / 184.1 ms |
| After (shared Redis): 12 Dec 00:00 - 13 Dec 00:00 | 221,853 | **77.0%** (62,081 hit / 18,582 miss) | 48.6 / 496.6 ms |

The after window is not like-for-like latency: 12 Dec carried a rate-limiter
flood (`pcache=limited`, 70k, ~00-16h) and evening crawl bursts (`bypass`
16k/hr at 18-19h vs ~1.2k normal), and every cache-independent class is slower
too (`bypass` p50 7.4 -> 89.8 ms).  The host-level daytime slowdown (intake
`bc7fe144`) is still open, so absolute latency moved with the host, not the
cache.  Calm slices agree on the ratio and disagree on latency the same way:
9 Dec 09:00-13:00 hit ratio 40.4%, anon p50/p95 4.6/81.5 ms vs 12 Dec
20:00-24:00 hit ratio 67.1%, anon p50/p95 56.5/654.4 ms.

What the move bought regardless of host conditions: page-cache hits no longer
cost a Postgres round trip (DB era: SELECT 1 RTT p50 5.4 ms, p90 10.3 ms to
10.100.0.2), stores no longer write the `django_anonymous_page_cache` table,
and all workers/replicas share one warm cache (misses fell 23.0k -> 18.6k/day
while hits tripled 20.6k -> 62.1k/day).
