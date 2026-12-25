# Course operations CLI (`dtc courses`)

Operators run cohort operations with `dtc`, never with `curl` against
`/api/courses/` (owner, 2026-12-18). If an operation has no command, add the
command in `dtc_cli/` in the same change; do not script the route.

Install and sign-in are in the [event CLI runbook](event-cli.md) (section 1).
The commands below call the staff REST API and need a credential with the
`compatibility.course_operations` scope. DataOps holds one as
`dtc-website.course-ops`, field `token`. Load it into a separate profile
without printing it:

```bash
export DTC_PROFILE_PATH="$HOME/.config/dtc/course-ops.json"
dataops secrets get dtc-website.course-ops --field token \
  | dtc login --url https://datatalks.club --token-stdin
```

`<cohort>` is the cohort slug, for example `ml-zoomcamp-2026`. A homework or
project is named by its slug or its numeric id. Times are UTC.

## Read

```bash
dtc courses cohorts [<course-slug>]          # every cohort, or one course's
dtc courses cohort <cohort> [--json]         # homeworks and projects: state, due dates, submissions
dtc courses homeworks <cohort>               # full homework records
dtc courses projects <cohort>                # full project records
dtc courses homework-show <cohort> <homework>
dtc courses homework-submissions <cohort> <homework>
dtc courses overdue [--cohort <cohort>] [--json]
```

`homework-submissions` emits JSON with the homework state and one row per
submission, ordered by submission time. Rows contain the internal student ID,
submission timestamp, and stored score components and total. Homework grading
state is shared across the rows, and scores default to zero before grading.

`dtc courses overdue` is the check for forgotten deadlines. It reads every
cohort (or one) and lists:

| Reason | Meaning | `next` column |
| --- | --- | --- |
| `open_past_due` | homework still `OP` after its due date | `dtc courses homework-score` |
| `peer_review_past_due` | project still `PR` after its review due date | `dtc courses project-score` |
| `submissions_past_due` | project still `CS` after its submission due date | `dtc courses project-assign-reviews` |
| `closed_in_unfinished_cohort` | project still `CL` in a cohort that is not finished | `dtc courses project-state ... open` |
| `closed_due_within_7_days` | closed homework or project due within seven days in an unfinished live cohort | check the schedule or use `dtc courses homework-state ... open` / `project-state ... open` |
| `project_passing_score_zero` | unfinished live cohort with projects and a passing score of zero | set the cohort's project passing score |

It changes nothing. A cohort that is over but not marked finished keeps
reporting its closed projects; mark it with
`dtc courses cohort-update <cohort> --finished`.

## Writes that print a plan first

These commands change nothing without `--yes`. Without it they read the item
and print what would happen: the item, its state, its due dates, the number of
submissions, whether learners get an email, and warnings (for example "The
due date has not passed yet"). Read the plan, then repeat the command with
`--yes`.

```bash
dtc courses homework-score <cohort> <homework> [--yes]
dtc courses project-assign-reviews <cohort> <project> [--yes]
dtc courses project-score <cohort> <project> [--yes]
dtc courses homework-state <cohort> <homework> open|closed|scored [--yes]
dtc courses project-state <cohort> <project> open|closed|peer-review|completed [--yes]
dtc courses homework-delete <cohort> <homework> [--yes]
dtc courses project-delete <cohort> <project> [--yes]
dtc courses package-mail test-send <cohort> --recipient <address> [--yes]
```

- `homework-score` scores every submission, sets the homework to `SC` and
  emails each submitter their score.
- `project-assign-reviews` assigns peer reviews, sets the project to `PR` and
  emails each submitter their assignments.
- `project-score` turns the peer reviews into scores, sets the project to `CO`
  and emails each submitter the result.
- `homework-state` and `project-state` only change the state and send no
  email. States also accept the codes: homework `OP`, `CL`, `SC`; project `CL`,
  `CS` (`open`), `PR`, `CO`. Setting `SC`, `PR` or `CO` by hand scores nothing
  and assigns nothing.
- The delete commands work only on a closed item with no submissions; the
  plan shows the server's blockers.

When the server refuses a score or an assignment (for example the project is
not in `PR`), the command prints the server's message and exits with status 1.

## Other writes

These apply at once, as they did before:

```bash
dtc courses cohort-create <cohort> --title "..."
dtc courses cohort-update <cohort> [--finished|--unfinished] [--visible|--hidden] [--project-passing-score N] ...
dtc courses set-format <cohort> legacy|modules|shared
dtc courses homework-create <cohort> --name "..." --due-date <ISO-8601>
dtc courses homework-deadline <cohort> <homework> --due-date <ISO-8601>
dtc courses project-create <cohort> --name "..." --submission-due-date <ISO> --peer-review-due-date <ISO>
dtc courses project-deadline <cohort> <project> --submission-due-date <ISO> --peer-review-due-date <ISO>
dtc courses questions list|add|update|delete <cohort> <homework> ...
dtc courses submission-link <cohort> <project> <submission-id> <github-link>
dtc courses submission-status <cohort> <project> <submission-id> --passed|--failed
dtc courses package-mail preview <cohort> [--purpose ...] [--recipient-name ...]
```

## API and CLI parity

`dtc_cli/course_api_parity.json` lists every `/api/courses/` route in
`api/urls.py` with each method its view accepts, and for each one the `dtc`
command that calls it or the reason it has none.
`tests_ci/test_course_api_cli_parity.py` fails when a route or a method is
added without an entry, and `dtc_cli/tests/test_course_ops_cli.py` fails when
an entry names a command that does not exist.

Routes with no command today, and why:

| Route | Method | Reason |
| --- | --- | --- |
| `course-criteria.yaml`, `leaderboard.yaml` | GET | public YAML exports read by course repositories |
| `projects/<slug>/submissions`, `graduates` | GET | learner data exports (names and emails) read by course tooling |
| `certificates` | POST | bulk write by the legacy certificate generator; operators use `dtc certificates issue` |
| `homeworks/by-slug/<slug>/`, `projects/by-slug/<slug>/` | PUT | create-or-replace used by the course repository sync |
| `homeworks/<id>/questions/<id>/` | GET | `dtc courses questions list` returns the same fields |
