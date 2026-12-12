# Staging deploy queue: Build and Certify replacing each other

Recorded 12 Dec 2026 for intake `4860a609`. All times are UTC. Source: GitHub
REST reads of `actions/runs`, `actions/jobs`, `check-runs/{job_id}/annotations`
and `actions/concurrency_groups/{group}`; nothing was dispatched, cancelled or
re-run to produce it. The rules that follow are in the "staging queue" section
of [`coolify-production-deployments.md`](../runbooks/coolify-production-deployments.md).

## Symptom

`deploy` (Build & Deploy Dev) and `certify-release` (Certify Green Release
Digest) in `.github/workflows/deploy-coolify.yml` share one concurrency group
with `cancel-in-progress: false`, yet waiting jobs were cancelled. Each one
carries the annotation `Canceling since a higher priority waiting request for
website-coolify-dev-env exists` and never received a runner (`runner_name` is
empty, `steps` is empty). Between 08:30 and 11:35, 27 group jobs were cancelled
that way across 20 runs.

## Cause

GitHub's default `queue: single` keeps one pending job per group and cancels it
when another job arrives; `cancel-in-progress: false` only protects the job
that is running. Both directions occurred:

| Cancelled | Commit | Evicted at | By the arrival of |
| --- | --- | --- | --- |
| Certify, release already on `dev` | `8faa83b` | 10:40:03 | `669e59a` Build |
| Build, newest commit | `669e59a` | 10:46:37 | `e7409b6` Certify (superseded, built nothing) |
| Certify, release already on `dev` | `250caf0` | 11:22:27 | `16374d5` Build |
| Build, newest commit | `8f9ff0f` | 11:24:50 | `16374d5` Certify (superseded, built nothing) |

A superseded commit spends seconds in its build job and still gets a
certification job, so its certification could take the pending slot from the
newest commit's build. `669e59a` built nothing; its content reached `dev` only
inside the next push, 22 minutes later.

## Change 1: `queue: max` on the shared group (`dce1ed4e`, pushed 11:52:39)

Four pushes overlapped: `dce1ed4e`, `54acb23a` (50 seconds later), `0f7da6cb`,
`8ec5fd42`. The group readback, polled every 15 seconds, shows the queue
holding and serving first-in first-out:

| Time | Group |
| --- | --- |
| 11:52:50 | certification of an older run running; `dce1ed4e` Build waiting |
| 11:53:37 | `54acb23a` Build arrives: two Builds waiting, neither cancelled |
| 12:02:03 | older certification ends; `dce1ed4e` Build, waiting longest, admitted |
| 12:08:41 | `0f7da6cb` Build arrives: three jobs in the group |
| 12:17:28 | `dce1ed4e` Build ends as superseded; its Certify arrives while the `0f7da6cb` Build waits and is appended behind it |
| 12:17:32 to 12:29:49 | `0f7da6cb` Build runs 8m17s and succeeds |
| 12:20:12 | `54acb23a` Certify arrives: two certifications waiting |
| 12:29:49 | `0f7da6cb` Certify arrives behind the waiting `8ec5fd42` Build |

A superseded predecessor's certification now waits behind the newest commit's
build instead of cancelling it, and a newer build no longer cancels a waiting
certification. No job of these four runs was cancelled by another of them.

## What `queue: max` could not fix

A re-run keeps the workflow file it was created with. At 12:21:37 a run created
at 08:46 (`48954037073`, commit `affb0b9`) was re-run. Its jobs still carry the
single pending slot, and GitHub applies the rule of the arriving job:

| Time | Archived job arriving | Cancelled |
| --- | --- | --- |
| 12:21:40 | its Build | `dce1ed4e` Certify, `54acb23a` Certify |
| 12:32:40 | its Certify | `0f7da6cb` Certify, `8ec5fd42` Build (the head of `main`) |

One re-run of an archived run reproduced the whole incident, including the
cancellation of the newest commit's build. Runs had been re-run three times in
the previous 80 minutes, each time to rescue a commit this defect had
cancelled.

## Change 2: the queue moves to `website-coolify-dev-queue`

Concurrency groups are repository-wide, so no smaller change can keep new jobs
in the archived group's waiting line and survive an archived arrival: an
arriving single-slot job cancels every pending job of that group whatever
their own settings. The two jobs therefore queue in a group of their own.
Staging mutations stay serialized among all current runs. Archived re-runs
rejoin `website-coolify-dev-env` and cannot reach the queue. Those from before
`eab56926` cannot mutate staging at all, because their superseded check skips
the build of any commit that is no longer the head of `main`. The later ones
are not serialized with the queue by GitHub; the single `contabo-web` runner
runs them one at a time, which the runbook makes a condition of this design.

## After the move

Both groups were read back from 13:30, every 15 seconds from 13:37; earlier
rows are job timestamps.

| Time | Event |
| --- | --- |
| 13:21:59 | Archived run `48968226692` (`16374d56`, created 11:22:26) is re-run. Its Build joins `website-coolify-dev-env`. |
| 13:24:00 | `40451d63`, then the head of `main`, is pushed. Its Build waits in the queue for the runner. |
| 13:24:23 to 13:24:34 | The archived Build runs: superseded, builds nothing. |
| 13:24:35 | The archived Certify joins `website-coolify-dev-env`; the head's Build is still waiting. |
| 13:25:41 | The head's Build starts. Nothing was cancelled. |
| 13:35:53 | `40451d63` reaches `dev`; its Certify joins the queue. |
| 13:36:47 | `b331bdd4` is pushed; its Build joins the queue behind that certification. |
| 13:37:00 to 13:37:34 | The archived Certify runs in its own group: nothing to adopt, no artifact. |
| 13:37:32 to 13:38:52 | Readback: `40451d63` Certify holds the queue, `b331bdd4` Build waits. |
| 13:38:41 to 13:38:54 | `40451d63` Certify runs and succeeds. |
| 13:39:08 | `b331bdd4` Build holds the queue. |

Both earlier failures recurred here without loss: an archived certification
arrived while the head's build waited (13:24:35, as at 12:32:40), and a newer
commit's build arrived while an older release's certification waited
(13:36:47, as at 10:40:03 and 11:22:27). No job of a run created after the move
has been cancelled. `c2e0f0e2`, `26102761` and `40451d63` built, reached `dev`
and were certified (`certified-release` artifacts at 12:53:47, 13:15:00 and
13:38:50), each with all five core gates green.

A re-run of an archived run cannot change staging, whichever version it was
created with:

- Its build is skipped when its commit is not the head of `main`. Every
  version since 9 Dec 2026 (`23961ca6`) has that check; the 13:24 re-run logged
  it.
- Its reconcile of `dev` stops unless `dev` serves the failed commit
  (`noop_dev_moved_on`).
- Since `eab56926` its certification can only adopt, and adoption writes an
  artifact.

### What the queue does not cover

The queue decides the order. The single `contabo-web` runner decides when a
job starts, and production Promote jobs and Watch Staging Health share it.
Waits after the move:

| Job | Waited for the runner | Run |
| --- | --- | --- |
| `26102761` Certify | 6m45s (13:08:06 to 13:14:51) | `48976921935` |
| `26102761` Watch Staging Health | 6m37s (13:15:03 to 13:21:40) | `48976921935` |
| `40451d63` Build | 1m41s (13:24:00 to 13:25:41) | `48979441884` |
| `40451d63` Certify | 2m48s (13:35:53 to 13:38:41) | `48979441884` |

Both waits of `26102761` ended behind a production Promote job (13:09:13 to
13:14:38 and 13:16:10 to 13:21:39). The second one reaches production:
`fetch_certified_releases` lists completed runs only, so the release certified
at 13:15:00 could not be selected until its run completed at 13:21:53, and the
Promote job that started at 13:16:10 took `c2e0f0e2`. That delay is a separate
defect; it is recorded here and not fixed by this change.
