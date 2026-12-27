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

The project and peer-review pages use the current phase and deadlines from
`courses/services/project_timeline.py`. The hero shows the current deadline
as a calendar date in the learner's timezone. The project notice can also show
the scheduled opening or late submission cutoff. Before review opens, the
review list explains that submissions must close and reviewers must be assigned.

Cohort project rows show one calendar date per attempt with a countdown while
the attempt is unfinished. The confirmation email links back to the saved
submission. A manual "Assign peer reviews" in Studio still sets the review
deadline to seven days from the press.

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
