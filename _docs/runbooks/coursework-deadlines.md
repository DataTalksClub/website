# Coursework deadlines: what runs on its own and what waits for staff

## Automatic opening

Set `opens_at` on a closed homework or project to schedule submissions to
open. For coursework created through the CLI, pass `--opens-at` with an
ISO-8601 time and offset before the submission deadline. A homework
manifest can use `opens_at` with `initial_state: closed`. Import sets the
schedule when it creates the homework and warns about new closed live
homework with a future deadline and no opening date. Edit an existing schedule on the
coursework row in Django admin.

The worker checks every five minutes. It opens due schedules in started,
unfinished live cohorts while the submission deadline is still ahead,
clears the schedule, and records the transition in the audit log.
Unscheduled closed items wait for staff. An explicit state change through
the course API cancels the pending schedule.

## Automatic, 12 hours after a deadline

The worker fires `coursework.close_due_deadlines` every 5 minutes
(`WORKER_LOCAL_SCHEDULES` in `website/settings/worker.py`; the sweep is in the
`community-base` package, the site half is
`courses/services/deadline_automation.py`). For live cohorts it:

- scores a homework in state `OPEN` and mails the results;
- assigns peer reviews for a project in `COLLECTING_SUBMISSIONS` and mails the
  assignments;
- scores a project in `PEER_REVIEWING`, mails the results and issues
  certificates when the cohort's projects are settled.

Each step waits 12 hours after the published deadline; the learner forms stay
open during those 12 hours and close at the same moment
(`courses/services/deadline_availability.py`). The Studio and API actions
(Score, Assign peer reviews) stay available and share the follow-up mail keys,
so a manual press and the sweep never mail twice.

## What learners are told

The project page, the peer-reviews page, the cohort page's project rows and
the submission confirmation email read one timeline
(`courses/services/project_timeline.py`, issue #794) and say, per phase:

- before the deadline: submit by the deadline; peer review starts after the
  close of submissions (deadline + 12 hours); how many projects to review, on
  the peer-reviews page, and by when;
- after the deadline, while the form still saves: changes are accepted until
  the close;
- after the close, before the sweep has assigned reviews: submissions are
  closed, reviews are not assigned yet, where they will appear and by when
  they are due. No assignment time is promised, because the sweep can fail and
  retry;
- in peer review: k of N reviews done, the peer-review deadline, a button to
  the peer-reviews page;
- after reviews close (peer-review deadline + 12 hours): scoring runs after
  that instant and results appear on the results page;
- completed: a link to the results.

Those dated statements appear only for a project the sweep moves: live cohort,
deadline on or after `COURSEWORK_DEADLINE_START_AT`, automation on. The
peer-review deadline is shown before assignment only when it is later than the
close of submissions, because the sweep otherwise replaces it with a fresh
seven-day window. Everything else gets the sequence and the place ("after
course staff close submissions you review N projects on the peer-reviews
page") and no date. A manual "Assign peer reviews" in Studio resets the
peer-review deadline to seven days from the press, so pressing it on an
automated project before the sweep does changes a date learners were already
shown.

## What the automation does not cover

- A deadline before `COURSEWORK_DEADLINE_START_AT`
  (`website/settings/production.py`, `2026-12-10T00:00:00Z` unless the
  environment overrides it; an empty value pauses the automation). Such an
  item is never closed or scored automatically and its form keeps accepting
  late work until staff score it.
- A closed homework or project without a pending opening schedule.
- Everything while `COURSEWORK_AUTOMATION_ENABLED` is off (Studio settings).
- An item the sweep cannot transition, for example a project whose course has
  `project_passing_score` 0 or one with submissions but no peer reviews. The
  sweep logs `Coursework deadline transition failed`, the job run fails, and
  the next run tries again.

## The daily notice

`courses.overdue-coursework-check` (`courses/overdue_coursework_jobs.py`, daily
at 07:00 UTC on the worker) mails the ops mailbox (`OPS_ALERT_EMAIL`) a list of
live-cohort items whose deadline passed more than 13 hours and less than 60
days ago and that are still waiting: homework `OPEN`, project `CLOSED`,
`COLLECTING_SUBMISSIONS` or `PEER_REVIEWING`. It also lists closed coursework
due within seven days and unfinished live cohorts with projects and a
passing score of zero. It repeats every day until the list is empty.

When it arrives: open the cohort's Studio course page and press Score or
Assign peer reviews, open the project, or move the dates if the item should
not be due yet.
