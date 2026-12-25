# Website Slack access

The approved design is `_docs/specs/slack-invite-approval.md` (issue #521).

Entry: the Join Slack section of the public landing, `/slack?join=1#join`
(intake 2955fb98; banner simplified by beac9f0a to one primary action).
Signed out, the hero and closing banners offer only **Create a free account**
(primary), returning there with any `invite`, `partner`
or `code` query; there is no anonymous form. The private (`no-store`)
section shows workspace access to a current member (`existing_member.current_member`:
the trusted roster's linked, present, unbanned, unsuspended membership with an
active baseline-validated roster row in `SLACK_WORKSPACE_ID`, a verified active
account and no conflicting join identity; read-only, nothing written or sent),
the status of an existing request, or the profile-completion form: a required
short bio plus optional LinkedIn, X and personal-website links, saved on the
account's `LearnerProfile` (the same fields Account settings edits; visibility
unchanged) and posted back to `/slack` through the onboarding engine's
`start_intent` (CSRF, rate limit, account-email verification link, newsletter
consent, invite and partner code). Name and company come from the account and its profile.
`/onboarding/slack/` no longer exists (404). `/community/slack/` stays the
request page and its actions; without a request it redirects to the join
section. Review: `/studio/slack/applications/`; report:
`/studio/slack/joins/`; branch preview and website suspension:
`/studio/slack/members/ban/`; protected upstream invite: `/studio/slack/destination/`.
The public `/slack` page links to the application. No existing signup mail,
join.datatalks.club route, or Slack workspace setting is changed.

Deploy migrations normally. Resolve these **secrets only at runtime**:

- `SLACK_INVITE_URL`: fallback HTTPS `join.slack.com/t/...` destination, used
  only while no Studio value exists (see below).
- `SLACK_MONITOR_TOKEN`: existing token with `users:read` and `users:read.email`.
- `SLACK_WORKSPACE_ID`: expected workspace identity, checked by `auth.test`.

The roster poll alerts the developer and Alexey when it finds a new member
and no `team_join` callback arrives within `SLACK_JOIN_FEED_SILENCE_MINUTES`
(60 by default). It sends one alert per recipient until a callback arrives.
The roster observation time is when the poll saw the account. Slack's
`users.list` does not report when the member joined.

An unapproved person (no approval in the Dapier DB) is banned right away.
When Moderator accepts the request, the website immediately wakes Orin through
the existing Slack moderation mailbox. Orin reads the current authorization in
Moderator before using the Slack admin browser and confirms the result in Slack.

A reviewer needs an active staff session, `core.access_studio`, and explicit
`slack_access.review_applications`. Website bans additionally require explicit
`slack_access.ban_members`. Superuser status alone grants neither permission.

An active matched Slack member's first explicit vouch approves an eligible,
email-verified pending applicant and emails their first invite (#670). Staff
review existing sponsored requests, LinkedIn evidence, expired automatic
invitations after a manual addition request, and join-flow appeals. Course
enrollment or registration, events, downloads, newsletter signup and partner
codes leave a Slack request pending.

## LinkedIn ownership route (#670)

Every request gets one `LinkedInEvidence` row with a short one-time code
(`DTC-XXXXXX`, a bijection of the application pk, so unique without a lookup;
older requests get theirs from a POST on the request page). The request page
shows the exact post template with the code on the final line and the daily
review note, and takes the post URL (required) and profile URL (optional) (`services.clean_linkedin_url`: `https` on `linkedin.com`,
`/posts/` or `/feed/update/urn:li:` for posts, `/in/` for profiles; query and
fragment dropped). Reviewers verify (every `services.LINKEDIN_CHECKLIST` SOP item true, the
same keys as a `checklist` object in the API; reviewer
and time recorded) or mark mismatched with `missing`, `private`, `mismatched`
or `unverified` (the profile shows no LinkedIn identity verification; a
work-email verification alone does not count)
in the Studio queue or through
`POST /api/v1/admin/slack/applications/<id>/linkedin-review`
(`slack.applications.linkedin_review`, `slack_access.review_applications`). A
mismatched request stays pending and the applicant resubmits; an `unverified`
request also tells the applicant to complete LinkedIn identity verification or
ask a member to vouch. Approval on
verified evidence without a sponsor records `approval_source="linkedin"`, sends
the same approval email and 24-hour invite, and never creates an invitation
edge. The audit row and replay record carry no URLs or code.

Staff-ground approval (`approval_source="staff"`) is Alexey's personal vouch.
The reviewer must hold the existing review permission and own the verified
platform address configured in `SLACK_STAFF_APPROVER_EMAIL`. Studio uses its
signed-in reviewer and the API uses the human principal bound to that account.
An impersonated session cannot use staff approval or authorize a device for
Alexey. Other reviewers receive a 403, and the request records `deny_approve_staff`.

On approval the site mints one **DTC invite** (account-bound, single-use, valid
24 hours from issue) and records one `slack-access` approval email carrying it.
The same invite is on the request page, where the signed-in applicant can use
it without the token. Only its digest is stored. GET/HEAD never change it: the
emailed link lands on a confirm page and a signed-in POST opens it, after
rechecking approval, bans, identity (bound, verified, active account) and
expiry, and redirects to the upstream Slack destination. Opening is not
joining (intake 62522b65): the invite stays valid for the same account until it
expires or the Slack join is recorded (`observe_join`, reconciliation), which
clears the digest. That one join is what uses it up. `redirect_consumed_at` is
the first opening; `invite_status()` is `active` while the invite can still be
opened, `used` once an opened invite ran out without a join, `expired`
otherwise. The redirect leaves a form POST, so the site's
`Content-Security-Policy` `form-action` must list `https://*.slack.com`
(`core/middleware.py`): Chromium and WebKit refuse the redirect otherwise,
silently, after the server has recorded the opening. After an
automatic vouch invitation expires unused, the applicant can request manual
addition once from the request page. Studio reviews the same application with
its original vouch. An approval issues and emails the next invite. Other
approvals can reissue an expired unused invite from the request page without
another email. Joining invalidates any outstanding invite.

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

## Roster baseline (#670)

`uv run --frozen python manage.py slack_roster_baseline --dry-run|--import` reads
the complete roster with the same read-only token (`users.list`, `auth.test`; no
new scopes). Every human account is kept with its state, active or deactivated;
bots, apps, Slackbot, invited-but-not-joined accounts, strangers and other-workspace
rows are only counted. `--dry-run` writes nothing. `--import` writes one
`RosterSnapshot` run record (capture time, complete flag, aggregate counts) and
upserts one `RosterMember` per (workspace, Slack member ID) in the database only.
A failed or partial fetch is recorded as incomplete and never becomes the
baseline. Re-runs are idempotent and print a readback of the stored counts. The
first complete import is the baseline: active humans are baseline-validated,
deactivated accounts keep their suspended state, and existing website bans are
never cleared. A DTC account is bound only through a unique verified email;
ambiguous identities stay unmatched. Output is aggregate counts, the capture time
and the readback only.

This import is also the join monitor's only baseline: it records active humans as
historical joins and sets the monitor baseline. Run
`uv run --frozen python manage.py monitor_slack_joins` afterwards on a serialized
periodic schedule; it refuses to run without the baseline. It fetches every page
before any database mutation. A failed or incomplete fetch preserves the last
successful state. Output is aggregate counts only. Unseen members, including a
reactivated baseline suspension, appear in the authorized report. No emails, tokens, raw provider responses or snapshots
are logged or written to files. Existing members are bound only to a unique
verified website email. Missing/ambiguous identity never grants sponsor authority.

`users.list` does not prove actual join time. A timestamped observation can be
classified website-approved only if approval preceded the join. Poll-only approvals
are unresolved; joins without email are unresolved; other unapproved joins are
reported outside-flow. Ordinary-member inviter is unknown with the observed scopes;
documented guest inviter evidence is retained separately from website sponsors.
Review the report's last-success time: an old timestamp means a coverage gap.
A first snapshot and polling cannot recover join-and-leave activity between polls.

The monitor has no Slack write method.

## Invitation graph and branch suspension

`InvitationEdge` records voucher Membership -> invitee Membership when a vouched
applicant's membership is confirmed (source `vouch`), or from Slack's documented
guest inviter during an import (`historical_evidence`). Baseline members and
approvals without a voucher get no inferred edge. Edges are never reparented or
deleted on suspension. Suspended (website-banned) members and members whose Slack
account is recorded as deactivated cannot vouch.

A suspension starts from a confirmed incident. Its branch is the incident's direct
voucher when an edge is known (otherwise the incident) plus every downstream
invitee at any depth, deduplicated. It never walks above the direct voucher or into
unrelated branches; a member without an edge pulls in nobody. Pending vouched
requests of branch members are revoked with it. Preview returns a scope token; the
confirmation must repeat the count and token (409 `scope_conflict` if the branch
changed). Moderator uses the bearer API (explicit `slack_access.ban_members`):
`GET /api/v1/admin/slack/branches/<slack_user_id>/`,
`POST .../branches/<slack_user_id>/suspend`, and
`POST /api/v1/admin/slack/members/<slack_user_id>/slack-status` to record each
confirmed Slack outcome. Website suspension does not deactivate Slack accounts. HTTP redirects expose the Slack destination to the redeeming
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

## Dapier join callback (#670)

`POST /api/slack/member-joined` (`slack_access/join_views.py`) receives Slack
`team_join` from the Dapier workflow `website-slack-member-joined`:
`{"workspace_id","slack_user_id","event_id","event_time","email"|null}` with
`Authorization: Bearer <token>`. The token must belong to an active *service*
principal with explicit `slack_access.ingest_member_joins` and carry the
`slack.member_joins.ingest` scope. `201` new, `200` duplicate or delayed (stored
classification returned, nothing repeated), `400` schema, `401`/`403` auth,
`413` > 4 KiB, `415` media type, `422` other workspace (nothing recorded), `503`
`SLACK_WORKSPACE_ID` unset. One `MemberJoinEvent` per `event_id` and per
(workspace, member). The email is used only for matching and never stored or
logged. The policy and its reason codes are documented in `slack_access/joins.py`.

Dapier forwards Slack events. The website callback checks the approval in the
website database, where vouches and approved applications are recorded. It
keeps approved and baseline members in Slack. An ambiguous identity or an
unverified address requires staff review so an approved member does not lose
access because of incomplete evidence.

### Report and per-join decisions

Use a bearer credential with scope `slack.member_joins.report` and explicit
`slack_access.review_applications`. Pass `next_after` back as `after` until it
is null. `since` is an inclusive Slack join timestamp with an offset.

```bash
curl -fsS -G https://datatalks.club/api/v1/admin/slack/member-joins \
  -H "Authorization: Bearer ${DTC_TOKEN}" \
  --data-urlencode 'since=2026-12-11T22:54:15+01:00' --data 'limit=100'

uv run python manage.py slack_join_report --actor-id 123 \
  --since '2026-12-11T22:54:15+01:00' --limit 100
```

The management command runs on the website host as an active staff reviewer
with the same explicit permission. Use API parameter `join_id` or CLI option
`--join-id` for one decision. Filters constrain the list of joins. Totals and
agreement figures cover the complete report history. Each decision includes the
approval match, intended action, Moderator configuration, and queue item.
`queued_at` is when the website saved the durable ban request. `deactivated_at`
is when the website first confirmed Slack deactivation through Moderator.
`ban_delay_seconds` is elapsed whole seconds between those timestamps.
`pending_ban_age_seconds` is elapsed whole seconds since queueing while Slack
confirmation is still pending. Fields that do not apply are null. Studio shows
the same timing in the Recent joins table. Reviewers can record an outcome
via `POST /api/v1/admin/slack/member-joins/<id>/outcome` with scope
`slack.member_joins.outcome`, an `Idempotency-Key` header and
`{"outcome":"confirmed_legitimate"}` (or `confirmed_bypass` or `unknown`).
The CLI accepts the same outcomes, for example:

```bash
uv run python manage.py slack_join_report --actor-id 123 --join-id 42 \
  --record-outcome confirmed_legitimate --idempotency-key join-42-review
```

### Ban queue and appeals

Configure `MOD_API_URL` (HTTPS) and `MOD_API_TOKEN` (Moderator's scoped
website client credential) on both web replicas and the worker. Store the
token in deployment secrets. Moderator stores only its SHA-256 hash under
the website client in `MOD_TOKEN_HASHES`.

The policy requires banning anyone without approval in the Dapier DB right away.

1. The callback immediately writes a durable ban request for a confirmed
   unapproved join. After commit the job submits it to Moderator with an
   opaque website reference and decision evidence. Duplicate deliveries
   reuse the same request. The job checks for approval again before
   submission. If Moderator is unavailable, the job and reconciliation
   schedule retry. A protected member refusal is recorded on the join.
2. A Slack admin checks for any newer approval before deactivating the account.
   The `slack_access.join-enforcement-sync`
   schedule (every two minutes in the worker's `WORKER_LOCAL_SCHEDULES`) reads
   open items from Moderator. For pending bans without a deactivation result,
   the worker checks the exact account with read-only Slack `users.info` using
   `SLACK_MONITOR_TOKEN`. Once `slack_status` is
   `deactivated`, one transaction records the result on the join, suspends the
   website membership and Slack request with `suspension="join_flow"`, records the
   roster state `deactivated` (source `moderator`), opens a `JoinFlowAppeal`, and
   only then records one `slack-join-suspended` email to the matched account's
   verified address. No DTC identity, no verified address, or an existing abuse
   ban sends nothing; `notice` records why.
   After polling, the worker checks for ban requests older than five minutes
   with no Slack deactivation confirmation, including when Moderator is
   unavailable. Each overdue request queues one ops alert to the configured
   ops mailbox (`dev@dtcdev.click`) and one to `alexey@datatalks.club`.
   The alert includes the last recorded error, Slack status, or missing
   acknowledgement. Repeated polls reuse those deliveries. Confirmation or a
   Moderator dismissal clears the request from the overdue check.
3. The signed-in person appeals at `/community/slack/appeal/` with the same two
   routes as a request: a member vouch (suspended or deactivated members cannot
   vouch) or LinkedIn ownership evidence with the request's code. Without a
   request they complete the profile step first (the same one as a new request:
   a short bio and optional links); that request stays suspended and
   never enters the pending queue. Staff review at `/studio/slack/appeals/` or
   `GET /api/v1/admin/slack/appeals` and decide with
   `POST /api/v1/admin/slack/appeals/<id>/decision` (`slack.appeals.decide`,
   `slack_access.review_applications`). LinkedIn evidence uses the daily-review
   checklist (`slack.applications.linkedin_review`).
4. Approval needs a valid vouch or verified LinkedIn evidence. It restores the
   membership and request (`joined`, `approval_source="appeal"`), records the
   voucher edge (never for LinkedIn), and writes one durable reinstate job
   (`slack_access.join-flow-reinstate`) that calls `.../reinstate` with
   `appeal_ref` `dtc-appeal-<id>` once. The sync records the reactivation when
   Moderator reports `slack_status` `active` (or the reinstatement
   `reactivated`) and then sends one `slack-appeal-approved` email. A decline
   sends one `slack-appeal-declined` email at once.

Abuse bans (`services.ban`, `suspension="abuse"`) are never appealable here, and
an abuse ban on a join-flow suspended member closes its appeal.

Issue the Dapier token with
`uv run --frozen python manage.py slack_join_callback_credential [--revoke-previous]`:
the token is printed once on stdout, metadata on stderr; it expires after 89 days.

The Moderator reads one member's invitation lineage (`lineage` in the
`slack.branches.preview` response: the exact inbound edge voucher and the approver's own
linked Membership; roles are facts, never an exemption) with its own read-only credential:
`uv run --frozen python manage.py slack_moderation_lineage_credential --token-file PATH
[--revoke-previous]`. It uses the separate service principal
`service:slack-moderation-lineage` (never `service:development-automation`) and one scope,
`slack.branches.preview`. The token is written once to the new 0600 `PATH`, never to stdout,
a log or the audit trail. Holding that read scope needs the Slack moderation permission on the
principal; the credential cannot suspend a branch or record a Slack status.

## Already-member reconciliation (intake 10858875)

A pending request whose applicant is already a present, unbanned, active,
baseline-validated Slack member needs no approval and no invite. The review API
cannot say that without falsely declining or approving, so two capabilities
record it (`slack/reconciliation.py`, same service for Studio, the bearer API
and `dtc slack reconcile`):

- `slack.reconciliation.preview` (GET, read-only): `eligible_count`, aggregate
  `excluded` counts by reason, a page of eligible rows and a `scope_token`.
- `slack.reconciliation.apply` (POST, idempotency key required): takes
  `confirmed`, `expected_count` and `scope_token`. Under the graph lock it
  re-derives eligibility and refuses with `409 scope_conflict` unless the count
  and token still match the preview.

Eligible means all of: pending request; exactly linked `Membership` (the
account's own one-to-one link); present; not banned or suspended; a roster row
for the configured workspace and the same Slack ID that is active and
baseline-validated; a verified, active, eligible account; no reported join that
is ambiguous or names another account. Left alone, with a count per reason:
`timestamp_only` (a joined date but no exact membership), `unmatched`,
`not_present`, `banned`, `no_roster`, `not_baseline`, `slack_inactive`,
`workspace_mismatch`, `identity_ineligible`, `identity_ambiguous`.

Per request the effect is `state=joined`, an `already_member` `Decision` row and
a cleared invite digest. The actual `joined_at` (filled only from an observed
Slack join when missing, never invented), `approval_source`, `approved_by`,
`approved_at`, the sponsor and all earlier decisions stay as recorded. No mail,
invite, vouch or invitation edge, approval, roster change or ban. The result
reads the scope back in the same transaction (`remaining_eligible` must be 0
and every request must read as joined) or the whole command rolls back. A rerun
finds nothing pending, so it changes nothing.

### Operator handoff (reconciliation)

Engineering never runs `apply` against production. After deployment:

1. **Access.** The named reviewer needs `slack_access.review_applications` and a
   credential whose scopes include `slack.reconciliation.preview` and
   `slack.reconciliation.apply`. Existing credentials are not broadened; issue
   or extend one explicitly. Studio users with that permission use
   `/studio/slack/reconciliation/`. For `dtc slack reconcile`, save that
   credential under `DTC_PROFILE_PATH`: the command does not use the Slack
   reviewer profile of `dtc slack login`, and a refusal names this sign-in
   ([CLI runbook](../_docs/runbooks/slack-application-cli.md)).
2. **Dry-run (read-only, no writes beyond one audit row):**
   `dtc slack reconcile preview --limit 100`. Check `eligible_count` (expected
   53), the `excluded` reasons, and the sample rows. No applicant notice is
   sent by any step.
3. **Apply:** `dtc slack reconcile apply --expected-count <eligible_count>
   --scope-token <scope_token> --yes`. A `409 scope_conflict` means the data
   moved: preview again.
4. **Readback:** the apply result has `remaining_eligible: 0`; confirm with a
   fresh preview (`eligible_count` 0) and `dtc slack applications list --state
   joined`.

## Manual invite follow-up requests

An approved applicant who opened their invite and did not join can open it
again while it is valid, and can choose **Request manual addition** from the
application page (`POST action=request_invite_review` to
`slack-access:application`). `services.request_invite_review(user)` records at
most one `Decision` with `action="request_invite_review"` per first opening
(`created_at >= redirect_consumed_at`) and returns the application. The
application stays `APPROVED`: its digest, `redirect_consumed_at`, sponsor and
code reservation are unchanged, and nothing is minted or reopened. The request
is refused once the application is no longer approved (for example after the
actual join or an operator recovery invalidates the current consumption).

Requests appear in the existing Studio `slack-review` page as a separate
manual follow-up queue alongside pending requests, until the person actually
joins or an operator recovery invalidates the current consumption. Staff
follow up by hand; the request itself does not reissue an invite, does not
promise a reissue, and does not bypass any operator recovery guard.

## Operator invite recovery (intake f21bf1fc)

When the upstream Slack destination fails, approved applicants open their DTC
invite and land on a dead Slack link ("This link is no longer active"). After
the destination is rotated in Studio, an invite that is still inside its 24
hours works again as it is (`invite_active`; nothing to recover). Once it has
run out it is `used`, and neither `reissue` nor the vouch manual renewal (both
applicant-initiated, and both refuse an opened invite) can help.
`slack_access/invite_recovery.py` lets an operator send one fresh invite to one
such applicant.

The website cannot see Slack's page, only its effect. Every ten minutes the
worker (`invite_join_alert.alert_if_invites_not_joining`, run with the
join-enforcement sync) looks at the latest opened invites since the last
rotation: when three in a row, each opened at least 30 minutes ago, have no
join within two hours of the opening, it queues one ops alert per destination
and UTC day to the ops mailbox and `alexey@datatalks.club`, asking to check the
link and rotate it at `/studio/slack/destination/`. In Studio, open
**Slack applications** and choose **Preview invite recovery** on the applicant
in the follow-up queue or **Approved applications**. The bearer API
(`/api/v1/admin/slack/recovery/invites`) and `dtc slack recover` use the same
eligibility checks and transactional email.

- `slack.invite_recovery.preview` (GET, read-only): the destination's `source`,
  `usable` flag and `rotated_at` (never its value), `eligible_count`, aggregate
  `excluded` counts and a page of eligible rows, each with its own
  `scope_token`. `application_id=<uuid>` reads back exactly one application.
  `open_review_request_count` and `open_review_requests` (id, user_id, email,
  `requested_at`, `invite_consumed_at`, current `exclusion` or null) list every
  open manual follow-up request (see above): approved, not joined, no present
  membership, and a `request_invite_review` Decision at or after the latest
  `redirect_consumed_at`. A join or a recovery closes it. This is the
  operator's inbox for **Request manual addition**; the email is in the
  response only, never in the audit.
- `slack.invite_recovery.apply` (POST, idempotency key required): takes
  `application_id`, `confirmed` and that row's `scope_token`.

Both need `slack_access.review_applications` and the capability scope.
Eligible means all of: `approved`, no joined date; verified, active, eligible,
unbanned account; not a current active roster member (`slack_active`; Slack
accounts that are only invited are never active members) and no present
linked membership (`joined`); no active DTC invite (`invite_active`); the
original approval still stands: a sponsor that can still vouch
(`sponsor_revoked`) or verified LinkedIn evidence (`approval_unproven`); and,
for a `used` invite, either a Studio destination rotation after it was
consumed (the applicant hit the failed destination; uncapped) or, with the
destination unchanged, a consumption without a join (intake 62522b65: the
click-through spends our redirect before Slack's own sign-in, e.g. a Google
sign-in that never lands in the workspace). The destination is the shared
workspace link, reachable only through the per-application signed redirect,
so a fresh redirect exposes it no more than the first one. Same-destination
re-issues stop at `MAX_SAME_DESTINATION_REISSUES` (3) earlier `invite_recovery`
Decisions per application (`reissue_limit`; rows show `recovery_count`).
`destination_unchanged` stays in `excluded` for schema stability and is now
always 0.

Apply, under the graph lock in one transaction, refuses with `409
destination_unavailable`, `not_eligible` or `scope_conflict`; otherwise it
replaces the digest (the old token stops working), clears the consumption,
mints one account-bound, single-use, 24-hour invite, enqueues the existing
`slack-access` email under `slack-access:recovery-<replaced issue epoch>:<id>`,
writes one `invite_recovery` `Decision` and one audit event, and reads the
result back before commit. Approval source, approver, time and sponsor are
untouched. Results and audits carry no token, destination or email address.

### Operator handoff (invite recovery)

Engineering never applies this to real applicants. A Slack reviewer can
verify the destination and send the invitation from the Studio preview.
The CLI is also available:

An authorized Slack reviewer runs `dtc slack recover login --url https://datatalks.club`
and approves the **DTC Slack invite recovery** device in Studio. The credential has the two
recovery scopes and `studio.home.read`. Use `dtc slack recover whoami` to
verify that the CLI can preview recovery with the saved credential.

1. Rotate the destination at `/studio/slack/destination/` to a working Slack
   link and open it once in a private window to confirm it joins the workspace.
2. `dtc slack recover preview --limit 100`: check `destination.usable`, the
   eligible rows, the `excluded` reasons and `open_review_requests` (applicants
   who pressed **Request manual addition**).
3. Per applicant: `dtc slack recover preview --application-id <id>`, then
   `dtc slack recover apply <id> --scope-token <row scope_token> --yes` (the
   default idempotency key is derived from both, so a retry replays).
4. Read back with `dtc slack recover preview --application-id <id>`: it is now
   excluded as `invite_active`.
