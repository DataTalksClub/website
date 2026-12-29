# Slack invite and approval flow

Owner direction: intake `be517170-c46d-41db-ac10-d0a4ebdcc924`, 16 November 2026,
points 1–6 and Orin notes t2545u, t2546u, t2547u. This direction supersedes the
automatic shared-link onboarding in `open-decisions.md` sections 19/21 and
`05-events-registration-email.md` only for the new website release candidate.

## Deployment boundary

The flow was built before go-live on a staging host that no longer exists (Completed 2026-12-05: the site is live on datatalks.club). It runs on `https://datatalks.club`. Do not change
`join.datatalks.club`, current signup emails, DNS, or Slack workspace settings.
Do not post to Slack or send test invites/emails to real people. Every controlled
test recipient must match `dev+...@dtcdev.click`. Preserve newsletter subscription
semantics; a Slack approval is separate from newsletter subscription.

## People, approval, and accountability

An authenticated applicant with verified email completes a private profile step
(owner clarification, intake 2955fb98): a short bio and optional LinkedIn, X and
personal website links. These are the account's own `LearnerProfile` fields,
prefilled from the profile and saved on it after a valid verified submission.
Name, work and study are never asked again; reviewers read them from the account.
Every other signup (course, event, worksheet, newsletter) asks the same step, and
the email-confirmation page echoes only these details. The account owns one
application and sees its pending, approved, joined, rejected, or banned state.
The request's private review data is visible only to the applicant and
authorized reviewers; the bio and links have the visibility of the profile, and
sharing a vouch request publishes nothing by itself. A request made before the
profile step keeps the answers it was given: staff still see them, and nobody is
asked again.

An existing, verified, active Slack member can sponsor an applicant through an
invitation or a shareable vouch-request link. A site account alone does not prove
Slack membership. A member may vouch for a pending applicant they have not met,
after checking that the applicant's public profile belongs to a real person. The
vouch page must display this before the checkbox and the confirmation button
(#670), with the owner's exact wording:

> If you know this person, vouch only if you trust them to join. If you haven't
> met them, look at their public profile and check that it belongs to a real
> person before you decide. If you're unsure, leave the request unconfirmed. By
> vouching, you take responsibility for this person with your own Slack account.
> If someone you vouch for is confirmed to be a spammer, both accounts can be
> suspended.

The required acknowledgement then reads “I've checked who this person is and
accept responsibility for vouching for them.” The member invitation page and the
vouch page of a join-flow appeal keep the wording for a member who knows the
person: both still need one.

The pending request page provides a copyable public post using the per-request
vouch link, never a single-use invitation. It keeps the profile details
private. The applicant supplies the public introduction and can share their
profile so that a voucher can check it.

A pending request that still awaits either route may receive one transactional
follow-up explaining both, in the owner's wording
(`email_templates/slack-pending-reminder.md`). It is not newsletter enrollment
and does not recur: an operator submits it only for the batch the owner
approved, as one Relay transient-list request that refuses the whole batch if
any request changed since approval (`_docs/runbooks/slack-pending-reminder.md`).

Vouching requires an explicit acknowledgement and a CSRF-protected authenticated
POST. Self-vouching, banned sponsors, replay that changes the accountable sponsor,
and unverified accounts are denied. Anonymous visitors may reach the shareable
page and sign in, but cannot vouch. A token alone cannot approve or join Slack.
An active, matched member's first explicit vouch for a pending, eligible
applicant with verified email approves the application and emails its first
invitation. Approval records the voucher as the actor. A repeated vouch adds
no decision or email. Previously sponsored pending applications stay in the
staff queue. A shareable member invitation can attach a sponsor when an
application is created and still goes through staff review.

An applicant who does not know a current member can instead prove ownership of
a verified LinkedIn profile (#670). Each request has one short one-time code
(`DTC-` plus six characters, unique by construction, stored as is because it is
published). The request page shows the owner's exact post template with the
code on the final line:

> I'm applying to join the @DataTalksClub Slack to [say what you want to learn or discuss].
>
> Join the community at https://datatalks.club/slack
>
> Verification code [code]

and asks the applicant to select the DataTalksClub company page from LinkedIn's
mention suggestions, set the audience to Anyone, publish from their verified
profile and submit the published post URL (`/posts/...` or
`/feed/update/urn:li:...`, required) and optionally the profile URL (`/in/...`),
both `https://` on `linkedin.com`; query strings are dropped. The page says the
team reviews applications once a day, to leave the post public until approval,
and that it may be deleted once approved. No email address or private
information is required. Once a day a reviewer opens the post, then its author's
profile, and checks the SOP (#670 "Daily application review"): the post is
public; the post's author is the applicant (it matches the claimed profile if
one was given; otherwise the reviewer checks the post author's own profile for
LinkedIn verification); the profile displays LinkedIn identity verification; the post matches the approved template
with the request code on the final line. The reviewer either verifies it
(recording reviewer and time) or marks it mismatched with a reason (`missing`,
`private`, `mismatched`, `unverified`); a mismatched request stays pending and the
applicant sees the reason and can resubmit. A reviewer can also revisit the
existing evidence. Each verdict is audited, and changing the mismatch reason
on a pending request sends an updated correction email. `unverified` records
that the profile displays no LinkedIn identity verification. A work-email (workplace)
verification alone does not count, and the applicant is told to complete LinkedIn
identity verification and resubmit, or ask a member to vouch. Verified evidence
does not approve on its own.

Approval happens on the website, with a staff-only review queue and explicit
approve/reject actions. Staff approval requires a member vouch or
reviewer-verified LinkedIn evidence; a LinkedIn approval records
`approval_source="linkedin"`, has no voucher and creates no invitation edge.
Join-flow appeals also require an explicit staff decision. Course enrollment or registration, events, downloads,
newsletter signup, partner codes and campaign timing never approve a Slack
request; an application created alongside them stays pending until staff
decide. (The earlier course auto-approval, last changed in 4cb89631, is
removed; rows approved by it keep `approval_source="course"` as history.) A ban
always overrides an approval. Record approval source, actor, time, and
accountable inviter/voucher where one exists. Do not send repetitive
approval-request emails to Alexey by default.

Persist the inviter-to-invitee chain. Banning a member revokes their website Slack
access and every descendant's access, transitively, and prevents further inviting
or vouching. Since #670 the scope is the incident's branch: the direct voucher when
known (otherwise the incident member) and all downstream invitees, never further up
and never unrelated branches (`slack_access/graph.py`). Apply the mutation atomically and safely on repeated requests. Retain
the chain for review; do not erase its evidence by reparenting an approved member.
This explicit website moderation action is separate from read-only Slack join
monitoring. Actual Slack account deactivation must be reported separately from
website access revocation and cannot be claimed without provider evidence.

## Link delivery and join detection

Only an approved, unbanned applicant receives a site-owned DTC invite: an
account-bound, single-use, opaque redirect link. A first explicit vouch or staff approval mints it and
sends it in one transactional email (`email_templates/slack-access.md`, one per
approval); the same invite is available on the signed-in request page. It
expires 24 hours after issue in both places. Only its SHA-256 digest is stored;
the raw token exists only in the approval email, so the email is recorded at
mint time. After an automatic vouch invitation expires unused, the signed-in
applicant can request manual addition once. Studio shows the same application
with its original vouch and the renewal request. Review it in the daily Slack
queue. Approval emails one new invitation. For
other approvals, the approved applicant can reissue an expired, unused link
from the request page without another email. GET/HEAD previews and mail scanners must not consume it:
the emailed link opens a page with a confirm button, and an explicit
authenticated POST confirms. Before recording it, the server rechecks the approval
state, bans, identity (the signed-in account is the bound account, with a
verified email, active) and expiry. Wrong-account access, rejection,
and bans fail closed; responses are `no-store`. Disable outstanding links as
soon as a matching Slack join is detected.

The DTC invite never leads to Slack (owner decision, 25 December 2026: nobody
enters the workspace without an effective platform approval, and a join may
complete only for the approved application the invite was issued to). A shared
Slack invite link admits anyone who holds it, and a redirect shows it to the
browser, so it can be copied and passed on; it cannot bind a join to one
application and is not a join path. The workspace is on Slack's Free plan,
where no API invites a person by email (`admin.users.invite` needs an
Enterprise organisation, SCIM needs Business+, and `users.admin.invite*`
accept only a signed-in admin browser session). The one Slack invitation tied
to a person is the one Slack emails to a single address, sent by a workspace
admin by hand.

So the confirmed click of the signed-in, approved account opens one request
for that invitation (`request_invite_review`, at most one per confirmation)
and returns to the request page, which names the address Slack will write to.
An operator invites exactly the listed address in Slack (`dtc slack recover
preview`, `open_review_requests`). After Slack confirms the direct addition,
the Dapier trigger reports the email and confirmation time to
`POST /api/slack/direct-addition`. The website records that mark on the matching
current request and lists it in `invited_review_requests`. A read-only Slack
lookup can also classify unmarked requests with an existing pending
invitation. If that lookup later confirms the invitation is gone, an unmarked
applicant with no recorded join returns to the open queue. The join
report closes the request when a verified address of the approved account
joins; a join under any other address is `outside_flow` and is banned. The
worker alerts operations once per UTC day for open requests that have waited
more than 24 hours for an operator.

Residual risk, stated plainly: Slack's emailed invitation is itself a link, so
whoever controls the approved mailbox can accept it; an operator can invite
the wrong address; and any member whom the workspace lets invite people or
create invite links can still let someone in outside this flow. Join
monitoring and the ban are the net for those, after entry. The workspace
setting that requires admin approval for invitations should be on, and no
shared invite link should exist in Slack.

The Studio destination setting (`/studio/slack/destination/`, admin API
`/api/v1/admin/slack/destination`, `SLACK_INVITE_URL`) is no longer read by
the join flow. Operator invite recovery still requires it to resolve before
it mints anything, so with no usable value recovery fails closed. Do not save
a new shared link there.

## Read-only join monitoring

Probe existing dataops-managed credentials without printing values. Determine
the actual workspace plan and effective token scopes through safe read-only
provider calls. Investigate `team_join`, available admin invite data,
`admin.inviteRequests`, and Audit Logs API. Do not change app scopes, event
subscriptions, workspace settings, or membership to make monitoring work.

Record each observed Slack join idempotently by workspace/member/event identity.
Classify it as website-approved, outside website approval, or unresolved when
identity/approval/provider evidence is insufficient. Keep observed inviter
evidence distinct from the website sponsor; a missing inviter must remain
unknown. Expose an authorized on-site report/alert for outside-flow joins and
unresolved evidence. The monitor never approves, bans, kicks, invites, posts,
or changes Slack settings. Reporting ingestion gaps and unavailable inviter
attribution is required; silence is not proof that no bypass occurred.

The final report states which plan/scopes were actually observed, which APIs
worked, which returned permission/plan restrictions, whether join ingestion is
live, and whether inviter attribution is available. No tokens or member emails
appear in reports. Reserve a section for Orin's separate investigation of how
banned accounts got in; do not invent her findings.

## Slack join check

Dapier forwards new workspace joins to the website callback. The callback
matches the member to the website approval database and immediately creates
one durable ban request for a confirmed unapproved join. Approved and roster
baseline members keep their access. Incomplete identity evidence goes to
staff review. The Moderator queue records the request, and the website records
deactivation after Slack confirmation. Staff can inspect coverage, decisions,
and confirmed outcomes in Studio, the authenticated API and the management CLI.

## Verification and delivery

Focused tests cover approval and permission denial, that course enrollment and
registration never approve,
the exact vouch warning and acknowledgement, banned/self sponsors, cascade bans,
repeatable redemption until the join, join-triggered invalidation, idempotent monitoring,
and approved/outside/unresolved classification without automatic action.
Inspect application, vouch, and review/report pages at desktop and mobile sizes.
Verify private responses and redirect responses are no-store.

Create a PR, obtain independent tester and PM acceptance, require green checks
on its exact head, merge, deploy to the RC, and verify with a controlled test
applicant. Record exact commit/PR/check/deployment identities and limits in
`~/tmp/agent-reports/2026-11-16-slack-invite-approval.md`. Do not mark unfinished
provider integration or unavailable live verification as passed.

## Questions for Alexey

- Who should have ongoing approval/moderation responsibility beyond existing
  authorized site reviewers?
- If the existing plan/tokens cannot expose inviters or joins, which additional
  access or plan change should be authorized, and by whom?
- Does “banned too” require immediate Slack account deactivation as well as
  website access revocation? Which provider capability is approved for that?
- Is the unavoidable browser visibility of a redeemed shared Slack destination
  acceptable, or is a per-person Slack invitation mechanism required?
- What should Orin's separate banned-account investigation change, once her
  findings are available?
