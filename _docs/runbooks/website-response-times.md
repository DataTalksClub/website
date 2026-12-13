# Website response times (real traffic)

Where the production latency record lives and how to query it.

## Source

- Gunicorn access log of the Coolify `website-production-rolling-web` containers
  (both replicas), shipped by Vector into **VictoriaLogs on contabo-a**,
  `http://127.0.0.1:9428` (~2 weeks of retention, oldest line 23 Nov 2026).
- Line format (`entrypoint.sh`, pinned by `core/source_policy.py`):

  ```
  [time] "GET /path HTTP/1.1" status bytes duration_us request_id="…" correlation_id="…" auth=user pcache=hit status=200 duration_ms=123 route="/courses/<slug:slug>/" authenticated=true
  ```

  - `duration_us`: gunicorn request time in microseconds (origin time, not CloudFront).
  - `auth` (since 7 Dec 2026, `core/access_log_context.py`): `user` = authenticated,
    `session` = session/CSRF cookie but no user, `anon` = neither, `-` = answered
    before Django's middleware (static files, apex redirects).
  - `authenticated` / `route` / `duration_ms` / `status` (since the t4291u deploy):
    `authenticated=true` iff the request resolved to a logged-in user (static files,
    which skip Django, use session-cookie presence); `route` is the URL template, never
    the concrete path; `static` is `/static/*`. The `auth` mode groups on `authenticated`.
  - `pcache`: anonymous page cache outcome, `hit` / `stale` / `miss` / `bypass`, or `-`.
    `stale` (since the stale-while-refresh deploy) is a stored page served past its
    invalidation while the worker re-renders it: a synchronous render is only `miss`.
- No cookie value, header or user id is logged.
- Traefik access lines (`message:traefik_access`, `duration_ns`, `request_path`) sit
  in the same store under `container_name:coolify-proxy`. They have no auth flag.

## Queries

`scripts/ops/response_times.sh` holds the LogsQL. Run it from any box with SSH to
contabo-a (measure from Hetzner, not the Grok box):

```sh
ssh contabo-a 'bash -s' < scripts/ops/response_times.sh hourly 24h   # p50/p95/p99 + count per hour
ssh contabo-a 'bash -s' < scripts/ops/response_times.sh auth 24h     # same, split by auth
ssh contabo-a 'bash -s' < scripts/ops/response_times.sh paths 1h     # 25 paths with most server time
```

An hourly report can call the `hourly` and `auth` modes with window `1h`.

## Sign-in phases

The password login POST and every `/accounts/<provider>/login/callback/` also
write one `signin_phases` app log line (`accounts/signin_phases.py`, intake
9faef1b6). It splits the request into the provider's HTTPS calls
(`provider_ms`/`provider_n`), password hashing (`hash_ms`), SQL (`db_ms`/`db_n`,
of which `session_db_*` is `django_session` + `accounts_usersession` and
`ratelimit_db_*` the login limiter), this site's `user_logged_in` receiver
(`signal_ms`, overlaps `db_ms`), transaction COMMITs (`commit_ms`/`commit_n`)
and the remainder (`other_ms`: Python, GIL and CPU waits). `replica_ms`/`replica_n`
is the share of `db_*` served by the local standby. Only the route template,
method and status are logged. To get
per-route quantiles of the provider and own shares:

```sh
printf '%s' '_time:2h label.coolify.projectName:"dtc-prod" "signin_phases route=" | extract "route=<route> method=<m> status=<s> total_ms=<total> provider_ms=<provider> " | extract "hash_ms=<hash> " | extract " db_ms=<db> " | math total-provider as own | stats by (route, m) count() n, quantile(0.5,total) total_p50, quantile(0.95,total) total_p95, quantile(0.5,provider) provider_p50, quantile(0.95,provider) provider_p95, quantile(0.5,own) own_p50, quantile(0.95,own) own_p95, quantile(0.5,db) db_p50, quantile(0.5,hash) hash_p50' |
  ssh contabo-a 'curl -s http://127.0.0.1:9428/select/logsql/query --data-urlencode query@-'
```

## Course registration POST phases

`POST /courses/register/<slug>/` writes the same line labelled
`registration_phases` (intake 488a5ac3). Its cost is sequential round trips:
every statement on a `POST` goes to the primary over WireGuard (TCP RTT p50
~6 ms, p90 ~29 ms from the web container), while campaign and family
configuration is read from the local standby through `core.db_router.replica_reads`.
Watch `db_n - replica_n` (primary statements), `db_ms`, `commit_ms` and
`other_ms`:

```sh
printf '%s' '_time:2h label.coolify.projectName:"dtc-prod" "registration_phases route=" | extract "total_ms=<total> " | extract " db_ms=<db> db_n=<dbn> replica_ms=<rms> replica_n=<rn> commit_ms=<cms> commit_n=<cn> " | extract "other_ms=<other>\"" | stats count() n, quantile(0.5,total) total_p50, quantile(0.95,total) total_p95, quantile(0.5,db) db_p50, quantile(0.95,db) db_p95, quantile(0.5,dbn) db_n_p50, quantile(0.5,rn) replica_n_p50, quantile(0.5,cms) commit_p50, quantile(0.95,cms) commit_p95, quantile(0.5,other) other_p50, quantile(0.95,other) other_p95' |
  ssh contabo-a 'curl -s http://127.0.0.1:9428/select/logsql/query --data-urlencode query@-'
```

`form_ms`/`save_ms` split `other_ms` into the member form's validation and
the registration write (both exclude their SQL, intake 28d500c6); `slow_ms`
and `slow_fp` name the three slowest statements per request as
`operation.table` fingerprints (no parameters or literals), so the p95 tail
attributes to a statement, a COMMIT (`commit_ms`) or the app. Top
fingerprints over the window:

```sh
printf '%s' '_time:2h label.coolify.projectName:"dtc-prod" "registration_phases route=" | extract "slow_fp=<fps>" | stats count() n by (fps)' |
  ssh contabo-a 'curl -s http://127.0.0.1:9428/select/logsql/query --data-urlencode query@-'
```
