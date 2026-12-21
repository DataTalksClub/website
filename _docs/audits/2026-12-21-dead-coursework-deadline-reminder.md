# Dead `coursework.deadline_reminder` job audit (2026-12-21)

## Alert

- Notice: `[datatalks.club] dead work: 0 email deliveries, 1 jobs (24h digest)` at `2026-12-21T07:05:06Z`
- Window: `2026-12-20 07:00` to `2026-12-21 07:00 UTC`
- Reported group: `1  job  coursework.deadline_reminder  handler_error`

## Production evidence (`contabo-c` and `contabo-b`)

- Dead `JobIntent` row on `contabo-c`:
  - `id`: `48c2c4ff-746f-4be3-ae7a-f3eae7f1e647`
  - `handler`: `coursework.deadline_reminder`
  - `status`: `dead`, `attempts`: `5`, `max_attempts`: `5`, `last_error`: `handler_error`
  - `created_at`: `2026-12-21T00:00:15.670208+00:00`
  - `updated_at`: `2026-12-21T00:02:49.665147+00:00`
  - `payload`: `stage=homework`, `target_id=116` (`Production AI Agents for Generative Media`, `module3`), `checkpoint=day_before`, `deadline=2026-12-21T23:59:59+00:00`
  - Relay batch `idempotency_key`: `coursework-reminder-homework-116-20261221235959000000-day-before`
- Sibling `JobIntent` queued in the same sweep (`2 ms` later):
  - `id`: `58ce52c2-be84-4789-a493-5304cfa97307` (`target_id=115`, same cohort, same `2026-12-21T23:59:59+00:00` deadline, `900` recipients)
  - `status`: `succeeded` on attempt `5` at `2026-12-21T00:02:34.639892+00:00`

## Root cause

Two failure modes compounded when both `coursework.deadline_reminder` intents for the same cohort ran concurrently on `JOBS_PARALLEL_HANDLERS`:

1. **Concurrent cohort `Contact` row-lock contention on Relay (`HTTP 409 database_lock_timeout`)**:
   - Relay's `POST /api/transient-recipient-lists/transactional-send` upserts every recipient `Contact` inside one outer `transaction.atomic()` (~0.11–0.14 s per member: `123.55 s` for Homework `115`'s `900` recipients, `111.52 s` for Homework `116`'s `1,036` recipients).
   - Running both batches in parallel caused Homework `116` to collide with Homework `115`'s `Contact` row locks and fail with `HTTP 409` (`database_lock_timeout`, `119` bytes) on attempts `1` through `4` (`00:00:19Z`, `00:01:01Z`, `00:01:16Z`, `00:01:39Z`).
2. **CloudFront `30 s` origin response timeout vs. blind retry without batch readback**:
   - Production `RELAY_BASE_URL` (`https://relay.datatalks.club`) traverses CloudFront, which terminates origin waits at `30.0 s` (`HTTP 504`, `traefik_access` `status=499` at `30.016 s` and `29.998 s`) even though the Python client timeout was `120 s` and Relay's Gunicorn worker continued running the transaction to completion.
   - Homework `115` timed out at CloudFront at `00:00:46Z`, collided with its own still-running attempt-1 transaction on attempts `2`–`4` (`HTTP 409`), and succeeded on attempt `5` (`00:02:34Z`) only because its `900`-member idempotent replay finished in `15.0 s` (`< 30 s`) right after attempt `1` committed at `00:02:19.85Z`.
   - Homework `116` acquired Relay's locks on attempt `5` (`00:02:19.88Z`) and Relay committed and sent the batch at `00:04:11.19Z` (`202`, `111.52 s`), but CloudFront cut attempt `5` at `30.0 s` (`00:02:49.67Z`). `submit_transient_list` raised `RelayCampaignError`, exhausting `max_attempts=5` and marking the `JobIntent` `dead` (`handler_error`) with no `RelayRequestFailure` row recorded.

## Fix

- `course_management/relay_campaigns.py`:
  - Serialize in-process `submit_transient_list` calls with `_TRANSIENT_SUBMIT_LOCK` while keeping both the `jobs_worker` heartbeat file and active `JobIntent` lease fresh during waits, so sibling cohort reminders/scores on `JOBS_PARALLEL_HANDLERS` never collide on Relay `Contact` locks or block serial worker ticks.
  - When an in-flight `POST /api/transient-recipient-lists/transactional-send` is cut off by an upstream gateway/network timeout (`HTTP 502`/`504`/`524` without Relay's `database_statement_timeout` rollback envelope, or `requests.RequestException`), poll `GET /api/transient-recipient-lists/batches/{idempotency_key}` until Relay's atomic commit becomes visible instead of blind-reposting into active locks.
  - Retry transient `HTTP 409 database_lock_timeout` from external writers with keepalive pauses and readback checks.
  - Classify unrecovered retryable Relay errors via `RelayTransientCampaignError` (`relay_gateway_timeout`, `relay_lock_timeout`, `relay_statement_timeout`, `relay_unavailable`, `relay_timeout`, `relay_transport_error`) and record `RelayRequestFailure` diagnostics so dead bulk jobs never lose their HTTP/Relay error details behind generic `handler_error`.

## Dead-row disposition (no replay required)

Read-only Relay verification (`get_transient_batch("coursework-reminder-homework-116-20261221235959000000-day-before")`) on `2026-12-21` confirmed Relay accepted and completed the entire batch:

- `message_count`: `1036`
- `status_counts`: `{"sent": 1023, "skipped": 13}`
- `skip_reasons`: `{"global_unsubscribe": 11, "hard_bounce": 2}`
- `pending_count`: `0`
- `template_keys`: `["deadline-reminder"]`, `template_versions`: `[5]`
- `first_created_at`: `2026-12-21T00:02:19.882958Z`, `last_updated_at`: `2026-12-21T06:50:39.546052Z`

**Disposition**: **Do NOT replay or resend.** All `1,023` deliverable learners already received the reminder (`13` suppressed contacts properly skipped). Dead `JobIntent` `48c2c4ff-746f-4be3-ae7a-f3eae7f1e647` requires no mail replay; its `updated_at` (`2026-12-21T00:02:49Z`) ages out of the 24-hour `07:00 UTC` digest automatically before `2026-12-22T07:00Z`.
