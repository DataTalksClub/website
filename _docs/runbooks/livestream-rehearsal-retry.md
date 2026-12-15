# Retry an expired isolated livestream rehearsal

Use the production one-off runner from a checkout with operator SSH access. The
website, its production worker and Dapier must all be running releases with
rehearsal retry support.

Run the read-only eligibility check with the original rehearsal UUID.

```bash
deploy/oneoff.sh run --name rehearsal-retry-check --target production \
  -- python manage.py livestream_rehearsal_retry <rehearsal-uuid>
```

Read the job's completion status and output from the path printed by the
runner. The check confirms the original waiting Zoom meeting, the upcoming
Unlisted YouTube broadcast and its existing idle stream binding. The output
includes the recorded cover, original scheduled start and preparation time.

When the operator is ready to host, open the 15-minute window.

```bash
deploy/oneoff.sh run --name rehearsal-retry-open --target production \
  -- python manage.py livestream_rehearsal_retry <rehearsal-uuid> --open
```

The command repeats the provider readback before opening the window. Save
`original_finished_at` and `retry_until` from its output with the original
schedule evidence. Open the same Zoom meeting using the authenticated Dapier
host-launch link before `retry_until`. The usual per-minute worker starts the
livestream only after Zoom reports that the host has started the meeting and
Dapier verifies the same Unlisted broadcast and stream binding again.

Use the existing rehearsal status command to observe `started_at` and
`live_at`. These can now occur after the original scheduled start and reflect
the retry. If the window expires without a start, it is consumed.
