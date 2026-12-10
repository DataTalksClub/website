# Cohort referral rewards

Every cohort that takes registrations has an **Invite friends** page at
`/courses/<family>/<cohort>/invite`. Learners reach it from the cohort page nav,
from the "Your first steps" invite block, from the registration done state and from
the email confirmation page. The page shows:

- the learner's personal invite link (`courses.services.invite_links`);
- their verified invites for that exact cohort;
- how many friends are still waiting to confirm their email (a count, never
  names);
- the cohort's milestone rewards, grouped by threshold, when it has a
  published reward set;
- one line on where the learner stands, linking the invite leaderboard.

The invite leaderboard is its own public, noindex page at
`/courses/<family>/<cohort>/invite/leaderboard`. It is separate from the
course (score) leaderboard and shows display names only. It uses competition
ranking (1, 1, 1, 4); inside a tie, whoever reached the count first (the
latest confirmation among their counted invitees) is listed first. It shows
the top 25 and, below them, the viewer's own row.

Staff see one folded "Staff: reward setup" panel at the bottom of the invite
page listing what still blocks each reward, with a link to the reward set in
the admin. Learners never receive it.

One function counts verified invites:
`courses.services.referral_progress.verified_invites`. The page, the
leaderboard, the reward download and the referral-gated event registration
(`events.registration_rules`) all read it. An invite is counted when the
friend's registration meets all of these:

- it is on the same campaign;
- it is for the same cohort;
- its email is confirmed;
- it is not rejected;
- it did not come from a cross-sell;
- it is not the inviter's own account or address.

## Configure a cohort (staff)

Use either the Django admin ("Referral reward sets") or the command below. The
cohort is written `<family-slug>/<cohort-identifier>`.

```bash
manage.py referral_rewards configure <family>/<cohort> --campaign <campaign-slug>
manage.py referral_rewards add <family>/<cohort> --threshold 3 --kind event --title "..."
manage.py referral_rewards add <family>/<cohort> --threshold 10 --kind download --title "..."
manage.py referral_rewards add <family>/<cohort> --threshold 10 --kind event --position 1 --title "..."
manage.py referral_rewards show <family>/<cohort>          # what still blocks each reward
manage.py referral_rewards configure <family>/<cohort> --campaign <slug> --publish
```

- Two rewards may share a threshold, and rewards add up.
- A set stays a staff-only preview until `--publish`. Until a reward is
  ready, learners see it as "being prepared".
- **Event reward**: create and publish the event first, with its real date.
  Then run `link-event <reward id> <event public id>`. This also sets the
  event's registration rule to this cohort's referral gate at the reward's
  threshold, so the seat opens on the same count. Then run
  `release <reward id>`.
- **Download reward**: run `upload <reward id> <path>` with the finished file
  (at most 40 MB), then `release <reward id>`. The bytes are stored in the
  database. They are served only by
  `/courses/<family>/<cohort>/invite/rewards/<id>/download`, to a signed-in
  member who has reached the threshold, with `Cache-Control: private,
  no-store`. There is no public URL. A locked member gets 403. An unreleased
  or unpublished reward returns 404.
- `release <reward id> --undo` withdraws a reward.
