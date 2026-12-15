# Announce a live DTC event in #announcements

When the YouTube broadcast prepared for a public DTC event actually goes
live, the Website posts one announcement in DTC Slack **#announcements**
(`C01BQC114P2`) as the Au-Tomator bot. The host still starts and ends the
stream in Zoom and YouTube; the Website only watches and posts.

## What is posted

The post is the live SOP template
(`sop.events.announce-event-in-slack-in-announcements` /
`template.community.slack.announce-event-in-slack-in-announcements-template`)
followed by the prepared public watch link:

```text
Join us for the "<title>" Event!

Speaker: <speakers>

Date: <Weekday, Month D, YYYY>

Time: <HH:MM> <CET or CEST, the event's own zone>

This event focuses on <first sentence of the event description>

Register here: <canonical DTC event URL>

Watch live: <prepared public YouTube watch URL>
```

Blank lines separate the blocks. Link previews stay on: the event URL unfurls
to the site's social image, so no banner is attached. A block with no value
(no speaker, no description) is left out.

## When it is posted

- The window opens 10 minutes before the scheduled start and closes with the
  event end (start + 1 hour when no end is stored).
- Every minute the worker tick reads the exact prepared broadcast through
  Dapier's read-only `check` op. The post happens the first time YouTube
  reports the broadcast `live` with an `active` feed.
- Expected lag is up to one tick (60 s) plus the read and the post, about a
  second. `livestream_announcement_live_observed` logs `delay_seconds` from
  YouTube's own `actualStartTime` to the tick that first saw the broadcast
  live, and `livestream_announcement_sent` logs `lag_seconds` from that tick
  to the post.
- A broadcast that completes before it was seen live is never announced late
  (`skipped: completed_unseen`); neither is one whose window passed
  (`expired`).

Only these rows are announced: `auto` mode, `public` privacy, published
event (not cancelled), prepared for the current start, whose stored link is
exactly its own broadcast, not a test-titled or hidden-series event, and
whose provider privacy still reads `public`. Nothing else is looked at, so
unlisted, private and unrelated uploads never match.

## It never posts twice

The row claims the announcement (`announcement_state = sending`) and commits
before the post. Later ticks of the same broadcast do nothing. If Slack's
answer is lost (`ambiguous`), the next tick reads the channel back for the
bot's exact message: found records the receipt and stops; absent allows one
more attempt (three at most); an incomplete page waits. `sent` keeps the
provider receipt (`<channel>:<ts>`). `failed`, `skipped` and `expired` are
final and carry the reason in `announcement_error`.

If two events go live in the same tick, each gets its own post, in start
order. A tick starts at most five posts; the rest follow next minute.

## Access

The post uses Dapier's `slack` connection (the Au-Tomator bot). The Website
mints the bot token from Dapier for one delivery and never stores it. That
needs a `use` grant on the `slack` connection for the Website's livestream
agent. Without it nothing is claimed: the row keeps watching, ops gets one
alert a day (`livestream announcement access missing`) and the next event
after the grant is announced normally. To add it:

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
events around now with their eligibility, window, announcement state and
receipt. `access` reports the bot, its workspace and
its membership in the channel; it posts nothing and prints no token. Verify a
real post with `dapier slack history --channel C01BQC114P2 --connection slack
--limit 5`.

## Earlier promotion

Dapier's `youtube-slack` workflow (v5) no longer reposts a stream's watch
link when the broadcast is created: it stops on `upcoming`, `live` and on any
record with `liveStreamingDetails`, and still posts ordinary video uploads.
Existing posts are untouched. The T-10 attendee email is unchanged.
