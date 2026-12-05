# Campaign invitations

A member who registered for a campaign gets a personal invite link to share.
Each friend who registers through it and confirms their registration counts as
one confirmed invite, and a campaign leaderboard ranks members by confirmed
invites. An invite is a count, never a course point: nothing here reaches
`Enrollment.total_score`, the cohort leaderboard or Wrapped, and nothing here
sends email.

Code: `courses/referrals.py` (rules), `courses/models/referral.py` (three
models), `courses/views/referrals.py` (public pages),
`studio_courses/views/campaign_referrals.py` (operator page). The tests that
hold each rule up are `courses/tests/test_referrals.py` and
`courses/tests/test_referral_pages.py`.

## Off until an operator turns it on

Invitations are a per-campaign program (`ReferralProgram`, one per
`RegistrationCampaign`). A campaign with no program row runs no invitations at
all, which is every campaign's default: no code creates a row for any live
campaign. An operator creates and switches one on in Studio:

`/studio/courses/registrations/<slug>/referrals/` → *Invitations are on* →
*Save invitation settings*. The same right as the campaign's other Studio pages
(`course_operator`) is required, and the change is written as an audit event.

Two switches:

- **Invitations are on** (`is_enabled`): links resolve and confirmed
  registrations are credited. While it is off, the invites page is a 404 and
  an opened link lands on the course list, the same as an unknown link.
- **Leaderboard is public** (`leaderboard_published`): everyone, signed-in or
  not, sees the campaign's invites page and leaderboard. While it is off, only
  a member holding a link sees the leaderboard. Publishing needs invitations
  to be on (a database check holds the pair consistent).

Turning invitations back on re-checks every invite that waited while it was
off, so nothing is lost by switching the program off for a while.

## Who may invite

Only a registration that is both **email-confirmed** and **approved** in the
program's own campaign gets a link (`registration_qualifies`). An open campaign
approves at submit, which on its own proves nothing about who typed the
address, so approval alone is never enough. A member who is excluded by an
operator keeps their registration but is offered no link.

## The link

`/courses/invite/<token>/` (`referral_invite`). The token is 128 random bits
(`secrets.token_urlsafe(16)`) and encodes nothing: not the member, not the
campaign. A member's link is created the first time one is needed (the invites
page, or the registration success panel) and never changes.

An opened link lands on the campaign's course family page, whose call to
action is the registration; a campaign that promotes no cohort yet lands on
its own registration page. Only `utm_*` query parameters travel on to the
landing: marketing attribution stays in the URL, the invitation does not.

An unknown token, a switched-off program, a closed campaign, a member who lost
their place and an excluded member all behave the same (redirect to the course
list), so none of them can be told apart from the outside.

## Attribution

1. Opening a live link writes the invite to the server-side session, keyed by
   campaign: `{campaign_id: {link, at}}`. It is kept for 30 days and replaces
   any earlier invite for the same campaign. It is separate from cross-sell
   memory and from every `utm_*` value.
2. The invite is stamped on the **next registration created** for that same
   campaign, from the session record alone. It is never read from a form field
   and it never changes afterwards: one row per invitee registration
   (`ReferralAttribution.registration` is unique).
3. The memory is consumed when it is stamped, whether or not the invite ends
   up credited, so one opened link attaches to one registration.
4. Nothing is stamped for: another campaign's link, the inviter's own account
   or address, a member who was already registered (a re-submission or
   duplicate POST creates no registration), or a cross-sell copy (one-click
   registration never reads the invite memory).

Because the memory lives in the session it travels with the browser through
sign-in and sign-up, including the email confirmation that logs a new member
in, and it leaves with the session at sign-out. The link itself is the only
place a token ever appears.

## Credit

An invite is credited once, at the moment the invitee's registration is both
email-confirmed and approved, and only while the program is on and the inviter
still holds a confirmed place and is not excluded. The timestamp
(`credited_at`) is set once under the attribution row's lock; every later call
is a no-op. Credit is re-evaluated from three places: the invitee's email
confirmation, an operator's approval of either registration, and the moment
the attribution is stamped (a registration whose address was already verified
is credited at once).

A pending or rejected registration, or an expired confirmation link, earns
nothing.

## What a member sees

`/courses/register/<slug>/referrals/` (`referral_dashboard`), linked from the
registration success panel (*Your invites →*). The page's one goal is to get
the member to share their link: the link and its copy button are the primary
action. The member sees two figures, **confirmed** and **waiting for
confirmation**, and never who the invitees are.

The registration success panel (`_registration_done.html`) adds one secondary
row, *Invite a friend*, with the same copy button, for a confirmed, approved
registration on a campaign with invitations on.

## Leaderboard

The leaderboard lists members by confirmed invites, up to 25 rows, with equal
counts sharing a position. A row shows a **reviewed alias** and nothing else:

- a member opts in by typing a name or handle on the invites page; every new
  text waits for review (`pending`), and resubmitting an approved name changes
  nothing;
- `clean_alias` refuses an email address, a link or a row of digits;
- only an operator's *Approve name* puts it on the board, and a member with no
  confirmed invite, or one who is excluded, is not listed.

No contact detail reaches the board. An operator can reject a name at any
time.

## Operating a program

Studio: `/studio/courses/registrations/<slug>/referrals/`, reached from the
campaign's *Edit landing page* and *Registrations* pages (*Invitations*).

- **Counts** (`program_aggregates`): invite links, excluded members, invited
  registrations, confirmed invites, names awaiting review, names approved. The
  page states each once; they identify no one.
- **Members**: everyone holding a link, with their requested name, their review
  state, their confirmed and waiting counts, and the three decisions:
  *Approve name*, *Reject name*, *Exclude* / *Restore*. The list never shows who
  the invitees are.
- **Exclude** (`excluded_at`): the link stops resolving, nothing more is
  credited and the member leaves the leaderboard. Credits already earned stay
  recorded. *Restore* re-checks the invites that waited.

Every decision goes through the service with an audit event:
`courses.referral_program.created` / `.updated`, `courses.referral_link.alias_decided`,
`courses.referral_link.exclusion_changed`.

## Tracking

Recorded through `record_event`. Properties hold slugs and ids only, never an
email address.

| Event | When | Properties |
| --- | --- | --- |
| `referral.invite_opened` | every request to an invite link | `resolved`; with it, `campaign_slug`, `link_id` |
| `referral.attributed` | an invite is stamped on a new registration | `campaign_slug`, `registration_id`, `link_id` |
| `referral.credited` | an invite is credited | `campaign_slug`, `registration_id`, `link_id` |

**Measuring.** Confirmed invites per member:
`ReferralLink.objects.filter(program__campaign__slug="<slug>").annotate(n=Count("attributions", filter=Q(attributions__credited_at__isnull=False)))`.
Invited registrations per campaign: `CourseRegistration.objects.filter(referral_attribution__isnull=False, campaign__slug="<slug>")`.

## Data Engineering campaign (checked 2026-12-05)

The new site's Data Engineering registration campaign is `de-zoomcamp`
(`/courses/register/de-zoomcamp/`); the family's *Register interest* action
leads there. Its copy still offers the next edition and promotes no cohort, so
its launch cohort is not attached yet. Invitations are therefore left off: turn
them on from Studio once the cohort is attached (or right away, if registering
interest is what the campaign should count). An invite belongs to the campaign,
not to the cohort the campaign promotes at the time, so turning the program on
now or later credits the same registrations.
