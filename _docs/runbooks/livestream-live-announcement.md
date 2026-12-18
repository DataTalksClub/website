# Announce a DTC event in #announcements before it starts

About five minutes before the scheduled start of a public DTC event with a
prepared YouTube broadcast, the Website posts one announcement in DTC Slack
**#announcements** (`C01BQC114P2`) as the Au-Tomator bot. The host still
starts and ends the stream in Zoom and YouTube; the Website only posts. The
post follows the schedule: it does not wait for YouTube to report the
broadcast live.

## What is posted

```text
Starting in 5 minutes on our YouTube channel!

<event title>

Link: <prepared public YouTube watch URL>
```

Blank lines separate the three blocks. Link previews stay on, so the watch
link unfurls to the YouTube player card. The title is escaped for Slack
mrkdwn.

The headline is computed once, from the moment the row claims the post
(`announcement_claimed_at`), so a retry and every read-back use the same
text. Minutes left to the scheduled start are rounded up and kept between 1
and 5: `Starting in 5 minutes ...`, `Starting in 1 minute ...`. A claim at
or after the scheduled start says `Starting now on our YouTube channel!`.

## When it is posted

- Every minute the worker tick looks at prepared rows whose start is at most
  5 minutes away (`ANNOUNCE_LEAD`). The first such tick reads the exact
  prepared broadcast through Dapier's read-only `check` op, claims the post
  and sends it. With a per-minute tick the post lands between 5 and 4
  minutes before the start.
- A row that was not claimed in time (a slow tick, a retryable `check`
  failure, Slack access that appeared late) is still announced until 5
  minutes after the scheduled start (`LATE_GRACE`). After that an unclaimed
  row is `expired` and nothing is posted.
- The `check` read must return the row's own broadcast with provider privacy
  `public`; otherwise the row is `skipped` (`other-broadcast`,
  `not-public`). A broadcast YouTube already reports `complete` or `revoked`
  is `skipped` (`broadcast_finished`). A retryable `check` error is retried
  the next minute.
- `livestream_announcement_sent` logs `lag_seconds` from the claim to the
  confirmed post.

Only these rows are announced: `auto` mode, `public` privacy, published
event (not cancelled), prepared for the current start, whose stored link is
exactly its own broadcast, not a test-titled or hidden-series event, and
whose provider privacy still reads `public`. Nothing else is looked at, so
unlisted, private and unrelated uploads never match.

`EventLivestream.live_observed_at` belonged to the earlier go-live trigger.
It is no longer written and the inventory no longer prints it; the column
only holds values from before the change.

## It never posts twice

The row claims the announcement (`announcement_state = sending`) and commits
before the post. Later ticks of the same broadcast do nothing. If Slack's
answer is lost (`ambiguous`), the next tick reads the channel back for the
bot's exact message: found records the receipt and stops; absent allows one
more attempt (three at most); an incomplete page waits. Slack returns a
posted URL wrapped in angle brackets, so the read-back unwraps links before
it compares. A claimed row keeps this resolution until the event ends
(start + 1 hour when no end is stored), then closes as `failed`
(`window_closed`). `sent` keeps the provider receipt (`<channel>:<ts>`).
`failed`, `skipped` and `expired` are final and carry the reason in
`announcement_error`.

If two events are due in the same tick, each gets its own post, in start
order. A tick starts at most five posts; the rest follow next minute.

## Access

The post uses Dapier's `slack` connection (the Au-Tomator bot). The Website
mints the bot token from Dapier for one delivery and never stores it. That
needs a `use` grant on the `slack` connection for the Website's livestream
agent. Without it nothing is claimed: the row retries every minute until
the late grace ends and then expires, ops gets one alert a day
(`livestream announcement access missing`) and the next event after the
grant is announced normally. To add it:

```bash
dapier grants save - <<'JSON'
{"connection_id": "slack", "subject": "token:dtc-website-livestream",
 "agent": "dtc-website-livestream", "operations": ["use"]}
JSON
```

Dapier's Slack proxy (`/api/agent/slack/*`) is operator-only, so a machine
token can only reach Slack this way.

It posts from one site only: the one whose own URL equals
`EVENT_LIVESTREAM_ANNOUNCE_SITE_URL` (default `https://datatalks.club`) and
that reports `ENVIRONMENT=production`. Development is a production-shaped
deployment that also reports `ENVIRONMENT=production`; today it is inert
because it has no livestream Dapier connection, the same boundary the T-60
preparation and the T-10 notice already rely on. Do not give development the
live Dapier connection without checking its site URL, or set
`EVENT_LIVESTREAM_ANNOUNCE_ENABLED=false` there. That switch turns the whole
feature off; it is on by default and needs no setting of its own beyond the
livestream Dapier URL, token and agent. `EVENT_LIVESTREAM_ANNOUNCE_CHANNEL` (default
`C01BQC114P2`) and `EVENT_LIVESTREAM_SLACK_CONNECTION` (default `slack`)
name the one channel and the connection.

## Inspect

Read-only, on any target:

```bash
deploy/oneoff.sh run --name inventory-live-announcements --target production \
  --session <session-id> -- python manage.py livestream_announcements inventory
deploy/oneoff.sh run --name check-live-announcement-access --target production \
  --session <session-id> -- python manage.py livestream_announcements access
```

`inventory` lists the environment, whether the feature is on there, and the
events around now with their eligibility, claim window (from 5 minutes
before the start to 5 minutes after it), announcement state and receipt. `access` reports the bot, its workspace and
its membership in the channel; it posts nothing and prints no token. Verify a
real post with `dapier slack history --channel C01BQC114P2 --connection slack
--limit 5`.

## Earlier promotion

Dapier's `youtube-slack` workflow (v5) no longer reposts a stream's watch
link when the broadcast is created: it stops on `upcoming`, `live` and on any
record with `liveStreamingDetails`, and still posts ordinary video uploads.
Existing posts are untouched. The T-10 attendee email is unchanged.
