# Dead-work alert

A durable job or an email delivery that goes `dead` is never retried. This
alert tells the ops mailbox when that happens, with counts by job handler and
mail purpose and the error stored for them.

## How it travels

The production host (contabo-c) runs `/usr/local/sbin/dtc-website-dead-work-alert`
from `/etc/cron.d/dtc-website-dead-work-alert` at minute 5 of every hour. The
script asks the running worker container for the notice
(`manage.py dead_work_alert`) and mails a non-empty answer with the host's own
`msmtp` account `alerts`, which talks to SES directly, from
`alerts@dtcdev.click` to `dev@dtcdev.click`. It does not use Relay: the website
to Relay mail path is what the alert watches. The older `ops-alert` mails
(`accounts.services.newsletter_sync_health`, `core.operator_alerts`) do travel
through Relay and died with the mail they were reporting in December 2026.

Source: `deploy/monitors/dead-work-alert.sh`, `dead-work-alert.cron`,
`install-dead-work-alert.sh`; the notice itself is built in `core/dead_work.py`.

## When it fires

- Hourly: a group (job handler with its error, or mail purpose with its
  reason code) that died 3 times or more in the UTC hour just ended, and more
  often than in all the 24 hours before it. A new incident or a burst is
  reported once, not every hour.
- Daily, in the 07:05 UTC run: everything that died in the last 24 hours. An
  incident that keeps going is repeated once a day.
- When the check cannot run (no worker container, the command fails), the
  script mails that instead, at most once a day.

## Reading a line

```
   133  mail  event-registration-confirmed  relay_http_error
            133 x HTTP 400 validation_error context.slack_url=required
```

The second line is the Relay answer stored at the moment of the failure
(`core.RelayRequestFailure`, written by `core/relay_diagnostics.py`): HTTP
status, Relay's error code and the refused fields, or the start of an edge
page for a non-JSON answer (`[Error from cloudfront] 403 ...` is the Relay
edge refusing the request). `no stored Relay answer` means the row died
without an HTTP failure, for example `malformed_send_response`.

## Operating it

```bash
deploy/monitors/install-dead-work-alert.sh            # install or update on contabo-c
ssh contabo-c 'sudo DRY_RUN=1 /usr/local/sbin/dtc-website-dead-work-alert --digest'  # print, send nothing
ssh contabo-c 'sudo /usr/local/sbin/dtc-website-dead-work-alert --drill'   # mail a labelled drill
ssh contabo-c 'sudo tail /var/log/dtc-website-dead-work-alert.log /var/log/msmtp.log'
```

The dead rows themselves: `manage.py transactional_dead_deliveries`, or the
Studio delivery views. A dead delivery is re-sent only on the owner's word.

For a dead bulk Relay batch job (`coursework.deadline_reminder` or
`coursework.deadline_action`), always check Relay's aggregate batch readback
(`course_management.relay_campaigns.get_transient_batch(idempotency_key)`, counts
only, no recipient addresses) before considering any replay: Relay creates the
entire transient list atomically and may have already accepted and sent the
batch if an upstream edge timeout cut the client connection after commit.

## `coursework.deadline_action` dead with `handler_error` (issue_certificates)

2026-12-22 case: `issue_certificates` for project 42 (sma-zoomcamp-2026) died
after 5 attempts. The worker had no `CERTIFICATE_AWS_ACCESS_KEY_ID` /
`CERTIFICATE_AWS_SECRET_ACCESS_KEY`, so boto3 used the ambient
`dtc-website-prod-media-reader` identity, which cannot write to
`certificate.datatalks.club` (S3 AccessDenied). The code now fails fast with
`certificate_aws_not_configured` before any render.

Fix: set both variables in the production worker's environment (a user that can
`s3:PutObject` on the certificate bucket, plus `cloudfront:CreateInvalidation`
if the template has a distribution) and redeploy. A dead job is not retried and
its idempotency key (`coursework.deadline:issue_certificates:<project>`) blocks
a plain re-dispatch, so replay is needed once credentials are in place: re-queue
the action under a new key, or use Studio's certificate issue button for the
cohort. This action sends no Relay batch (the `get_transient_batch` check is for
`deadline_reminder`, and for the follow-up `certificate_notices` job); the dead
run published nothing and set no `certificate_url`, so replaying it is safe.
