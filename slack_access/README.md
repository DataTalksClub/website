# Website Slack access

The approved design is `_docs/specs/slack-invite-approval.md` (issue #521).

Entry: `/community/slack/`; review: `/studio/slack/applications/`; report:
`/studio/slack/joins/`; explicit website moderation: `/studio/slack/members/ban/`;
protected upstream invite: `/studio/slack/destination/`.
The public `/slack` page links to the application. No existing signup mail,
join.datatalks.club route, or Slack workspace setting is changed.

Deploy migrations normally. Resolve these **secrets only at runtime**:

- `SLACK_INVITE_URL`: fallback HTTPS `join.slack.com/t/...` destination, used
  only while no Studio value exists (see below).
- `SLACK_MONITOR_TOKEN`: existing token with `users:read` and `users:read.email`.
- `SLACK_WORKSPACE_ID`: expected workspace identity, checked by `auth.test`.

A reviewer needs an active staff session, `core.access_studio`, and explicit
`slack_access.review_applications`. Website bans additionally require explicit
`slack_access.ban_members`. Superuser status alone grants neither permission.

Approval is staff-only for everyone (#670). Nothing else approves: course
enrollment or registration, events, downloads, newsletter signup and partner
codes leave a request pending. Staff approval requires a member invitation or
vouch (`review()` refuses an application with no accountable sponsor).

On approval the site mints one **DTC invite** (account-bound, single-use, valid
24 hours from issue) and records one `slack-access` approval email carrying it.
The same invite is on the request page, where the signed-in applicant can use
it without the token. Only its digest is stored. GET/HEAD never consume it: the
emailed link lands on a confirm page and POST redeems, after rechecking
approval, bans, identity (bound, verified, active account) and expiry. If it
expires unused while the approval stands, the request page reissues it, which
invalidates the earlier token and sends no email. Consumption cannot be reset
through the applicant UI. Joining invalidates any outstanding invite.

The **upstream Slack destination** is a different thing with its own lifecycle
in Slack. Operators with an active staff Studio session and explicit
`slack_access.manage_invite_destination` (included in `site_admin`) set or
rotate it at `/studio/slack/destination/` or `POST /api/v1/admin/slack/destination`
without a deploy. The value is write-only: stored Fernet-encrypted
(`community_base.config.crypto`, key derived from `SECRET_KEY`), validated like
`destination()`, never rendered or returned, and audited by actor and time only.
`destination()` reads it first and falls back to `SLACK_INVITE_URL` only when
no Studio value exists; an undecryptable value (for example after a
`SECRET_KEY` change) fails closed until it is set again. Rotating here does not
deactivate the previous Slack link; do that in Slack.

Run `uv run --frozen python manage.py monitor_slack_joins` in the deployed
application environment on a serialized periodic schedule. It fetches every page
before any database mutation. A failed or incomplete fetch preserves the last
successful state. Output is aggregate counts only. The first complete fetch is
a historical baseline, never a mass bypass alert. Subsequent unseen members appear
in the authorized report. No emails, tokens, raw provider responses or snapshots
are logged or written to files. Existing members are bound only to a unique
verified website email. Missing/ambiguous identity never grants sponsor authority.

`users.list` does not prove actual join time. A timestamped observation can be
classified website-approved only if approval preceded the join. Poll-only approvals
are unresolved; joins without email are unresolved; other unapproved joins are
reported outside-flow. Ordinary-member inviter is unknown with the observed scopes;
documented guest inviter evidence is retained separately from website sponsors.
Review the report's last-success time: an old timestamp means a coverage gap.
A first snapshot and polling cannot recover join-and-leave activity between polls.

The monitor has no Slack write method. Ban is an explicit website operation,
including accountable ancestors and all descendants, and does not deactivate
Slack accounts. HTTP redirects expose the Slack destination to the redeeming
browser; consuming the website link cannot revoke a copied shared Slack URL.
Additional provider access and owner decisions are required for stronger guarantees.


Staff list/review, ban preview/confirmation, join reports and the upstream
invite status/rotation are registered
capabilities shared with `/api/v1/admin/slack/`. Both adapters use the same
services, explicit permissions, audit, idempotency and stale state/scope checks.
`site_admin` includes the two Slack permissions; `sync_studio_roles` applies the
reviewed role manifest after migration without choosing new group members.


GET and HEAD never change application state. Authenticated
website mutations admit at most 30 attempts per identity per minute using portable
database write fences. Throttles return 429 plus Retry-After, storage failure 503;
repeated vouch confirmation never appends another decision. Counter rows store
only a hashed subject/current window and expire after one day of inactivity.
