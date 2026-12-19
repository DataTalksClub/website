# Mail canary: is production mail still leaving?

From 16 to 18 December 2026 every Relay request above 8 KB from the new
production host (contabo-c) got a 403 from the Relay edge: the host's
addresses were missing from the trusted-caller IP sets. Score mails, deadline
reminders and announcements died for two days. Small mails passed, and the ops
alerts died on the same path, so nobody heard. Two guards now cover this.

## What runs

| Piece | Where | What it does |
| --- | --- | --- |
| `core.mail-canary` schedule (`core/mail_canary.py`) | production worker, minutes 5 and 35 | Minute 5 sends ONE real mail, purpose `ops-mail-canary`, to the ops mailbox (`OPS_ALERT_EMAIL`), with a request body above 16 KB, through the same Relay backend call as every other mail. Minute 35 reads that canary back from Relay and requires `delivered`; if the hour's canary was not accepted it sends it again under the same idempotency key (Relay never sends two). |
| `GET /health/mail-canary` | production web | The last verdict as JSON: `ok`, `failing` (with `stage`, `http_status`, `reason`), `stale` (no run for 100 minutes), `unknown` or `disabled`. Codes only, no address. Without a cached report (no shared Redis, a flushed cache) the newest canary delivery row and its recorded Relay failure answer instead (`source: deliveries`). |
| `mail-canary-watch.yml` (`ci/mail_canary_watch.py`) | GitHub runner, every 15 minutes | Reads the verdict from outside the host. Opens the issue "[Ops] Production mail canary failing" and mails dev@ once when the verdict turns `failing` or `stale`; closes it and mails RECOVERED once when it is `ok` again. |

The alert does not travel on the path it watches: the watcher mails through
the CI ops mail (`ci.heavy_failure_alert.deliver_ops_email`: Relay with the
CI's own key from the runner, msmtp straight to SES when Relay is unreachable)
and the tracking issue exists either way. To move the alert to another
channel, change `send_notice` in `ci/mail_canary_watch.py`; on the site side
the one hand-off is `publish_canary_report` in `core/mail_canary.py`.

The canary is on only where `MAIL_CANARY_ENABLED` is true: on by default in
`website.settings.production`, off in local and test settings, and switched
off for staging (dev.datatalks.club runs the production settings) in
`docker-compose.coolify.yaml`. `MAIL_CANARY_ENABLED=false`
on the production worker stops it; the verdict then reads `disabled` and the
watcher stays silent. `MAIL_CANARY_RECIPIENT` overrides the mailbox. The
recipient only ever comes from these settings, never from a database row.

## When the alert fires

Read the verdict first: `curl -s https://datatalks.club/health/mail-canary`.

| Verdict | Meaning | Do |
| --- | --- | --- |
| `stage: send`, `http_status: 403`, `reason: relay_http_error` | The Relay edge refuses large requests from this host | Run the live probe from the production host (below). If it says BLOCKED, add the host's IPv4 and IPv6 to `main/edge-live/relay_api_callers.json` in aws-infra and apply `main/edge-live` |
| `stage: send`, `reason: relay_ack_unknown` | The send timed out | Check Relay (`https://relay.datatalks.club/`) and the host's route to it |
| `stage: send`, `reason: relay_unavailable` or a 5xx status | Relay is down or unreachable | Relay runbooks; the next half-hour run sends the same canary again |
| `stage: send`, `reason: transactional_dry_run` | Production is in mail dry run | `transactional-send-policy.md` |
| `stage: send`, other 4xx | Relay refused the request (template not published, sender, key) | Run `manage.py import_mail_templates` in a one-off job; check the `ops-alerts` sender id |
| `stage: delivery`, `reason: not_delivered` or `relay_status_*` | Relay accepted the canary but it did not reach the mailbox within 25 minutes | Check SES and the Relay delivery events |
| `stage: config` | The recipient setting is empty or a person's address | Fix `OPS_ALERT_EMAIL` / `MAIL_CANARY_RECIPIENT` |
| `stale` | The worker stopped firing the schedule | Check the production worker and `WORKER_LOCAL_SCHEDULES` |

After the fix nothing needs resetting: the next run (minute 5 or 35) turns the
verdict `ok` and the watcher closes the issue and mails RECOVERED.

To run the canary by hand (it sends the hour's canary once, or nothing when
that one was already accepted), put this in a file and run it with
`deploy/oneoff.sh run --name mail-canary --input <file> -- python manage.py shell -c "exec(open('/oneoff/input/<file>').read())"`:

```python
from django.utils import timezone

from core.mail_canary import check, publish_canary_report

report = check(timezone.now())
publish_canary_report(report)
print(report)
```

Watcher drill (a marked test mail to dev@, no issue changes):
`gh workflow run mail-canary-watch.yml --ref main -f drill=true`.

## Trusted-caller check and live probe (aws-infra)

`main/edge-live/relay_api_callers.json` in aws-infra is the one inventory of
hosts the Relay edge trusts; `edge.tf` builds both IP sets from it. Its CI
check (`main/edge-live/check_relay_callers.py`) fails when the host that
serves the production website is not in it.

The live probe posts a 12 KB body with a dummy Bearer key to the mail path over
IPv4 and IPv6 from the production host: 401 means the edge let it through, 403
means the host is not trusted.

```bash
# from an aws-infra checkout
python3 main/edge-live/probe_relay_callers.py                 # production hosts
python3 main/edge-live/probe_relay_callers.py --host <new-host>
```

Before moving production to a new host, follow "Moving production to another
host" in `coolify-production-deployments.md`.
