# Zero-downtime deploys on Coolify

One pattern for every public web app on the Contabo Coolify hosts: the DTC
website, AI Shipping Labs and Relay. The mechanism (follower, drain hook,
readiness agent, Traefik labels) is owned by `alexeygrigorev/machine-management`,
`deployments/coolify-rolling-web.md`. This page is the short contract an app
repository has to keep so that mechanism stays zero-downtime. AISL and Relay
mirror it.

## The pattern

1. **Public traffic goes to a native Coolify Application, never a Compose
   service.** Coolify runs Compose with `--force-recreate`: the old container is
   stopped before the new one starts, so every Compose deploy is an outage
   (measured on dev.datatalks.club, below). A native Application starts the
   replacement beside the current container and stops the old one only after
   the replacement is healthy. Release validation, migrations and workers may
   stay in a private Compose resource whose web has `traefik.enable=false`.
2. **Health gating.** Docker health command type, interval 2 s, timeout 3 s,
   retries 60, start period 45 s. The command (`/opt/coolify-healthcheck.py`)
   probes the app's readiness URL (website and Relay: `/health/ready`,
   AISL: `/ping`). Coolify waits for `healthy` before it removes the old
   container; a replacement that never becomes healthy is discarded and the
   old one keeps serving. **Website exception (since 15 December 2026):** the
   website web containers, production and staging, run without a Docker
   healthcheck (`docker inspect` shows `"Test": ["NONE"]`, `docker ps` shows no
   `(healthy)`). A probe every 2 s through `docker exec` was too expensive, so
   the pinned Coolify job gates a website replacement with a deployment-only
   HTTP check of the candidate (`/health/ready` and the readiness agent's
   `:8099/ready`) instead; see `coolify-rolling-web.md` in machine-management.
   Never select a website web container with `--filter health=healthy`: it
   matches nothing. Probe `/health/ready` and `:8099/ready` as
   `deploy/oneoff.sh` does.
3. **Proxy gating.** Traefik's active health check probes the readiness agent
   (`:8099/ready`, every 5 s, 3 s timeout), and Traefik only routes to a
   container Docker reports healthy. Keep the label namespace stable across
   image-only deploys: two containers advertising one service with different
   load-balancer settings make Traefik drop the service (2026-11-10: 42 origin
   503s).
4. **Drain, then stop.** Before Coolify terminates the old container, the drain
   hook marks it not-ready and waits 15 s (three proxy intervals) so Traefik
   withdraws it while in-flight requests finish. Then TERM, with a 45 s stop
   grace. Gunicorn's `graceful_timeout` (30 s, `gunicorn.conf.py`) must stay
   below that grace so workers finish their requests instead of being killed.
5. **Migrations never block the serving release.** The replacement applies its
   migrations before Gunicorn binds (`./entrypoint.sh web-migrate`), while the
   old release keeps serving. So every migration must be backward compatible
   with the release still running (expand, deploy, contract later), and it runs
   with `lock_timeout=5000` and `statement_timeout=120000`
   (`core/management/commands/web_bootstrap.py`): a migration that cannot get
   its lock within 5 s fails the replacement instead of queueing live queries
   behind it.
6. **Capacity for health.** Threaded Gunicorn workers (`--threads 4`), so slow
   page requests leave slots for the health probe. A saturated single backend
   still fails its Docker check after 60 × 2 s and drops out of Traefik — see
   the incident below.
7. **Nothing long-running inside web.** Imports, backfills and other one-off
   jobs run in their own container (next section). A process started with
   `docker exec` in web shares web's memory limit and is SIGKILLed (exit 137)
   when the next deploy stops that container.

## One-off jobs

Website: `deploy/oneoff.sh`. It runs the job on the host that serves the
target: production on `contabo-c` (web and workers moved there on 16 December
2026; `contabo-a` is the CI host and has no containers), `--target staging` on
`contabo-b`. Run it from a workstation that has those SSH aliases (Hetzner
does). `ONEOFF_HOST=<alias>` overrides the host for a recovery. `status` and
`logs` take the same `--target`.

```bash
deploy/oneoff.sh run --name eventbrite-registrants \
    --input ~/prod/dtc-data/registrants/eventbrite.json \
    -- python scripts/prod/import_event_registrants.py \
       --deployment-target website-production --allow-production-write website-production \
       --eventbrite-source /oneoff/input/eventbrite.json
deploy/oneoff.sh status
deploy/oneoff.sh logs website-oneoff-eventbrite-registrants-<timestamp>
```

Before it starts anything it looks for a web container that is serving right
now, newest first, on either production replica (`nax9srpks6z7w1jgpebiuwuo`,
then `d18vjytnnuq6xyzi71ulnnhk`). A container counts when it is running, its
app answers `http://<container address>:8000/health/ready` with 200 and its
readiness agent on `:8099/ready` does not answer 503 (503 means a deploy is
draining it). A container that still has a Docker healthcheck must report
`healthy`. With no such container the runner exits 69 with
`no ready <target> web container on <host>` and starts nothing: check that the
host is the one serving the target before anything else.

It starts `docker run --rm --detach` from the image of that currently serving
web container, with that container's runtime environment (copied by
variable name in memory, never written or printed), on the same network, with
labels `website.oneoff=true` and `agent.session=<id>` (`--session` or
`$AGENT_SESSION`), `traefik.enable=false`, its own swap-free memory limit
(default 2 GiB) and a low CPU weight so it cannot starve web. Inputs are copied
to the host and mounted read-only at `/oneoff/input/`. Output and the exit code
stay on the host in `/data/website-oneoff/<job>/out/`. A deploy replaces web
and leaves the job running. `--target staging` runs against dev.

Of web's bind mounts a job shares two: `MEDIA_ROOT`, and the file of
`DJANGO_SETTINGS_MODULE` when it is mounted into web, read-only. Production
runs with `website.settings.cdn`, a host file on `contabo-c`
(`/data/coolify/rolling-assets/dtc-cdn.py`, `dtc-worker.py` for the worker)
that is not in the image or in this repository; without the mount every Django
command in a job ends with `No module named 'website.settings.cdn'`.

AISL and Relay: same shape — `docker run --rm` from the serving image, the
serving container's environment, the app network, a labelled name, its own
memory limit, no Traefik route.

## Relay newsletter sends and website deploys

Owner rule: if Relay is sending a newsletter, postpone the deploy. For **Relay's
own** deploys that guard belongs in Relay's release path. A **website** deploy
does not touch a Relay send:

- Newsletter sends run on Relay's workers against Relay's audience
  (`accounts/services/newsletter_relay.py`: "Relay owns send-time subscription
  truth"); the website only pushes consent changes as leased, retried jobs.
- Relay's delivery callbacks to the website (`/internal/mail/callback`) come
  from a durable outbox with retries (`relay: mailing/services/client_callbacks.py`),
  so a rejected callback is redelivered, not lost.
- The website's boot steps touch Relay only through `import_mail_templates`
  (website transactional templates, published only when changed) and, on dev
  only, `sync_relay_schedules` (production sets `RELAY_SYNC_SCHEDULES=false`).
- The production website worker is a separate resource that the web rollout
  does not restart.

What a send does depend on is the website **serving**: recipients click through
to datatalks.club pages and tracking routes. That is what zero-downtime
deploys protect; a pre-deploy wait would not. Relay has no API that lists
in-progress campaign sends today; if one is added for Relay's own guard, the
website's production follower can reuse it.

## Verify

Production acceptance (machine-management): `deployments/verify-coolify-rolling.py
--app website --url https://datatalks.club/health/ready --deploy`. It samples
public readiness every ~300 ms across a native redeploy and fails on any
non-200, and checks the Docker lifecycle order start → healthy → drain → stop.

Any app, by hand: poll a real page and the readiness URL once a second across a
deploy and count non-200s. The answer must be zero.

```bash
while sleep 1; do
  for path in / /health/ready; do
    printf '%s %s %s\n' "$(date -u +%T)" "$path" \
      "$(curl -s -o /dev/null -m 10 -w '%{http_code}' "https://datatalks.club$path?zd=$(date +%s)")"
  done
done | tee .tmp/zero-downtime-poll.log
```

## Incident 2026-12-05 (release 20261205-221851-01bef9f)

Times UTC. Traefik access log, VictoriaLogs and Coolify deployment records.

- ~22:10 a registrant import is started with `docker exec` in the production web
  container. The container sits at its 1 GiB limit; its swap grows from 31 MB to
  374 MB by 22:35.
- 22:28:49 a single crawler (one user agent, through CloudFront) starts fetching
  uncached podcast pages at ~45 req/s against ~10 req/s of capacity. CloudFront
  gives up after 30 s (5,882 `499`s in ten minutes).
- 22:31:37 the backlog is full and Traefik's 1 s dials fail: `504` after ~10 s
  (two stacked retry middlewares, 3 × 3 attempts). 1,383 `504`s.
- 22:33:37 after 60 × 2 s failed checks Docker marks the old container unhealthy,
  Traefik drops it, and the service has no server: 376 `503`s until 22:34:16.
- 22:33:37 → 22:34:23 the replacement (deployment `cxsslmzaljsbbk4vkb6agtdv`,
  built from 22:31:52) boots, becomes healthy and takes traffic; the old
  container is drained (22:34:24), sent TERM (22:34:44) and stopped (22:35:17).
  The exec'd import dies with it (exit 137).

The rolling replacement worked as designed and ended the outage; it was not its
cause. The causes were a memory-starved single backend (the in-web import) meeting
a crawler burst. Fixes: the one-off runner, and a crawler rate limit at the edge
(website routers have none; AISL's `aishl-rate-limit@file` is the model) owned by
machine-management.

## Dev is not zero-downtime

dev.datatalks.club is served by `website-staging`
(`wodajblzizrjunwme3ossav3`), a Compose application, because it is the release
source the production follower promotes from. Each staging deploy stops the
old web and worker (22:29:56 → 22:30:47 on 2026-12-05), starts the new ones
(22:30:50) and admits traffic once healthy (22:31:24): about 85 s without a
dev backend. `start_interval: 2s` in `docker-compose.coolify.yaml` shortens the
admission part; removing the gap needs a native dev Application fed the same
way as production (machine-management change).

A dev 502 during `Deploy Website Coolify (Contabo)` is this gap, not a crash,
when the new `web-wodajblzizrjunwme3ossav3-<ts>` container is running and
`/health/ready` serves the new `source_sha` afterwards. Run 50699610859
(21 Dec 2026, contabo-b dockerd journal and web log): old worker stopped
00:18:52-00:18:57, old web 00:19:05-00:19:25, new containers started
00:19:32, `web_bootstrap` done 00:19:47, Relay mail-template import 00:19:59,
Gunicorn listening 00:20:15, first request served 00:20:20. The
`DTC readiness` probe saw 502 at 00:19:18. The Relay schedule sync and
mail-template import now run after Gunicorn serves (`core/post_start_sync.py`),
which takes them out of the gap. `/health/` serves the readiness report, so
an uptime probe on that path gets 200 instead of 404 when dev is up.
