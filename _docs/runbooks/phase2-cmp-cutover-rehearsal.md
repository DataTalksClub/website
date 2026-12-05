# Phase 2 rehearsal: CMP freeze, backup, restore and courses ingress

Status: rehearsed read-only / in isolation on 2026-12-05. Nothing here was applied to live
CMP, DNS, the production database or production traffic. No secret values are recorded;
names and counts only. Evidence summary: end of this file.

## 1. Actual source and target (verified 2026-12-05)

| Role | Thing | Where |
| --- | --- | --- |
| Source | CMP prod web, `courses.datatalks.club` | contabo-a, rolling app `9gqubsq4lxubaxm27v1mtq9u` + stable web `web-avcfd5kwb7cj9r1tx4ygjs6v` (Coolify service 1 `cmp-staging`) |
| Source DB | database `cmp` | pg-shared (`ekm57uezdngrrscn0aqzidr8`), contabo-b, `10.100.0.2:5432` |
| Target | website prod web | contabo-a, rolling app `nax9srpks6z7w1jgpebiuwuo`, `/health/ready` source_sha `8d39b51d` |
| Target DB | database `website` | same pg-shared instance |
| Target worker | `worker-k7iwuoavkuajhiyhrvpgovr2` (Coolify service 8) | contabo-a, `website.settings.worker` |
| Ingress | Traefik file provider | contabo-a `/data/coolify/proxy/dynamic/` (root-only; use `sudo -n`) |
| Not in scope | AISL (`aishippinglabs.com`, Coolify service 3, contabo-b, DB `aisl`) | untouched |

Live state at rehearsal: the apex `datatalks.club` is still served by S3/CloudFront (phase 1
not done). `migration-apex` / `migration-www` Traefik routers for the new site already exist
on the website container. `courses.datatalks.club` is still CMP.

## 2. Worker freeze (reversible)

CMP has no read-only flag, so "freeze" means: stop CMP's product schedulers, then stop CMP
writes at the edge.

Schedulers: exactly three Coolify scheduled tasks on service 1 (read-only listing proven):

| id | uuid | job | cadence |
| --- | --- | --- | --- |
| 1 | `1uyereuryah2gkppequp4vjn` | `process_datamailer_outbox` (now Relay-backed) | every minute |
| 2 | `hhxzn2v587ml3a0tw87xbx79` | `monitoring_datamailer_health` | every 5 min |
| 3 | `qj3p3gksnxr74mvtqofqdm0k` | `send_deadline_reminders` | 09:00 UTC |

```bash
# Inspect (read-only; proven):
ssh contabo-a 'sudo -n docker exec coolify-db psql -U coolify -d coolify -Atc \
  "select id,uuid,name,enabled,frequency from scheduled_tasks order by id"'
# Freeze: Coolify API (token lives on the operator host, not on this one; UNPROVEN here).
# PATCH /api/v1/services/avcfd5kwb7cj9r1tx4ygjs6v/scheduled-tasks/<task uuid>  {"enabled":false}
# Unfreeze: same call with {"enabled":true}. Re-run the inspect query: enabled = t for all three.
# Silence the independent alarm during the window and restore after:
ssh contabo-a 'sudo -n mv /etc/cron.d/cmp-workers /root/cmp-workers.frozen'   # undo: mv it back
```

Do not freeze the website worker with `docker stop`: the watchdog may recreate it. During the
final delta, keep email sending off by the import tooling's own sending-disabled mode
(`_docs/runbooks/transactional-send-policy.md`), and run
`manage.py jobs_pending_check` before and after.

Write freeze for CMP (final delta only): add a higher-priority file-provider router for
`Host(courses.datatalks.club) && !Method(GET, HEAD)` pointing at the existing `noop` service
(returns 503). Create `courses-freeze.yml`, verify with `curl -X POST`, remove the file to undo.
Traefik reloads file changes without a restart.

## 3. Ingress (reversible, written but NOT applied)

Step 1, apex: no change in this repo. The Traefik routers exist; the DNS/CloudFront flip is the
operator's. Rollback: point CloudFront back at S3.

Step 2, courses redirect. Stage as a file so rollback is one `rm`:

```bash
ssh contabo-a 'sudo -n cp /data/coolify/proxy/dynamic/origin-enforce.yml \
  /data/coolify/proxy/dynamic/origin-enforce.yml.bak-courses-$(date -u +%Y%m%dT%H%M%SZ)'
# Write /data/coolify/proxy/dynamic/courses-redirect.yml (priority 300, above docker labels):
#   router  Host(`courses.datatalks.club`) && !PathPrefix(`/api/`)  -> redirectregex
#     ^https://courses\.datatalks\.club/(.*)  ->  https://datatalks.club/$1  (permanent)
# Keep /api/ on CMP until API consumers (section 5) are moved.
# Rollback: sudo -n rm /data/coolify/proxy/dynamic/courses-redirect.yml
```

Prove after apply: `/de-zoomcamp-2026/` follows to the new site's `/courses/de-zoomcamp/2026`.
Measured on `prod.datatalks.club`: legacy `/de-zoomcamp-2026/` is a 301 to
`/courses/de-zoomcamp/2026`, `/register/de-zoomcamp/` is a 301 to
`/courses/register/de-zoomcamp/`. The apex redirect will therefore add one hop; flag for
decision whether to redirect straight to the final path.

## 4. Backup and website restore rehearsal

Existing backup: daily `30 2 * * *` Berlin dump of `cmp aisl website biz_metrics` on contabo-b
to `/var/backups/coolify-postgres` and `s3://dtc-coolify-backups-387546586013/coolify/postgres/pg-shared/<db>/YYYY/MM/DD/`.
Latest dump at rehearsal: 2026-12-05 01:30 UTC, ALL_DONE; `cmp` 92 MB, `aisl` 13 MB,
`website` 65 MB. Only 2 local copies are kept, so take a fresh pre-cutover dump after the
freeze (`ssh contabo-b sudo /usr/local/sbin/coolify-pg-dump.sh`) rather than relying on 02:30.

Isolated restore (proven; ran on contabo-b with `--network none`, 1 GB, removed afterwards):

```bash
F=/var/backups/coolify-postgres/website-pg-shared-<STAMP>.dump.gz
docker run -d --rm --name rehearsal-website-restore --network none \
  -e POSTGRES_HOST_AUTH_METHOD=trust --memory 1g --cpus 2 postgres:16
docker exec rehearsal-website-restore psql -U postgres \
  -c 'create role biz_ro nologin' -c 'create database website_rehearsal'
zcat $F | docker exec -i rehearsal-website-restore pg_restore -U postgres \
  -d website_rehearsal --no-owner --exit-on-error
docker rm -f rehearsal-website-restore
```

Finding: the dump grants to `biz_ro`; restore fails with `role "biz_ro" does not exist` unless
that role is created first. `website_app` already exists in the image defaults.

## 5. Datamailer and API producer inventory

Decision (accepted, checked in): Datamailer is retired. `_docs/architecture/app-boundaries.md`
(D1.2ca deleted the client, D1.2cb dropped storage) and `_docs/specs/05-events-registration-email.md`
("Datamailer and direct Amazon SES are never fallback senders, including during rollback").
CMP itself already talks to Relay (`RELAY_*` env keys present on the live container; its
`*datamailer*` command names are historical). The only mail path is Relay.

| Producer / consumer | Today | After cutover |
| --- | --- | --- |
| CMP outbox, health, reminders (Coolify tasks 1-3) | CMP to Relay client `dtc-courses` | frozen, then retired; website jobs go to Relay |
| Relay `cmp-callbacks` (contabo-b, both relay stacks) | calls CMP with `RELAY_WEBHOOK_TOKEN` | must be repointed at the website before CMP is retired. Open item |
| CMP public API `/api/health/`, `/api/courses/<slug>/course-criteria.yaml`, `leaderboard.yaml`, `graduates`, `certificates`, `/api/openapi.json` | CMP | already routed by the website `api/urls.py` |
| Bot and staff tokens (`AUTH_TOKEN`, `CMP_BOT_READ_TOKEN`) | CMP env | consumers' hostnames need an owner decision |

Read-only parity probe (status codes), `courses.` vs `prod.`: `/api/health/` 200/200,
`/api/openapi.json` 401/401, `course-criteria.yaml` (bad slug) 404/404,
`/api/courses/de-zoomcamp-2026/leaderboard.yaml` 200/200, `/accounts/login/` 200/200.

## 6. AISL course paths

Request: "confirm 5 AISL course paths keep existing operation". The repo and the parent brief do
not name five. Live `aishippinglabs.com/courses` lists three: `ai-buildcamp`, `aihero`,
`python`, all 200 now. `ai-dev-tools` and `ml-engineering` (names seen in AISL previews) are 404.
None of the changes above touch an AISL host, router or database (`aisl` DB, Coolify service 3).
**The five paths need the owner's list before this can be called proven.**

## Evidence summary (aggregate)

- Live read-only: Traefik rule inventory, container topology, three scheduled tasks, dump log
  (pg-shared `ALL_DONE` 2026-12-05 01:30 UTC), `/health/ready` ready at `8d39b51d`.
- Isolated restore of the `website` dump: gzip OK, restore rc 0, 185 public tables,
  166 migrations, 44,588 course registrations, 56,607 event registrations. Live had 189
  tables, 172 migrations, 44,588 and 56,940. The dump is behind, so a fresh dump is required.
- Not proven: Coolify API freeze/unfreeze (no token on this host), applying the Traefik files,
  the exact five AISL paths.
