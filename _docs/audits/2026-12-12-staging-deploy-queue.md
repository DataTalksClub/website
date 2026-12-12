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
