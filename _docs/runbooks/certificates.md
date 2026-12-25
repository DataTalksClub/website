# Automatic certificates

When a live cohort's last project is scored, every graduate without a
certificate gets one and is emailed its page. Nobody has to start it.

## How a certificate is issued

1. `coursework.close_due_deadlines` scores the last project 12 hours after its
   review deadline and queues `issue_certificates`.
2. `courses.services.certificate_queue` creates one `AutomatedCertificateIssue`
   row per graduate without a `certificate_url`. A certificate issued by hand has
   a URL, so it never gets a row, a render or a mail.
3. `courses.certificates-issue` jobs work through the rows, about 40 seconds at
   a time (two renders of about 8 seconds each per certificate). Each row is
   leased while it renders, so jobs never overlap on it and a killed job's row is
   taken over after 10 minutes.
4. When no row is due, one Relay batch notifies the students issued since the
   last batch. The delivery key holds the enrollment id: nobody is mailed twice.
5. `courses.certificates-reconcile` repeats steps 2 to 4 every 15 minutes for
   cohorts closed since the automation start, and restarts dead queues.

Row states: `pending`, `issued`, `failed` (with `attempts`, `last_error`,
`failing_since`). A failed row is retried for ever: after 1, 2, 4 ... minutes, at
most hourly. `dtc certificates list` shows the counts per cohort.

## What each cohort must have

| What | Where it comes from |
| --- | --- |
| Instructor name, title and signature | `dtc certificates signer <cohort> --name "..." --title "Lead instructor" --signature file.svg` |
| Course name printed | `dtc courses cohort-update <cohort> --certificate-course-name "..."`, else the cohort title |
| Date printed | `--certificate-date YYYY-MM-DD`, else the last project's submission deadline |
| Year in the URL | `--year YYYY`; refused once the cohort has certificates |

The signature file can be 45 KB at most, because a management request is limited
to 64 KB. Alexey's and Ivan's are in the banner-generator repository under
`examples/certificates/signatures/`.

The signer has no default and is not copied to the next cohort. Without one
nothing renders: not an issue, a preview or a name correction. Layouts with a
signature drawn in are refused as a course's `banner_template`. On 24 December
2026 such a layout put the wrong instructor on 52 Stock Markets Analytics
certificates.

After setting a new cohort up, look at one: `dtc certificates preview <cohort>
--name "Rick Astley"`.

## Manual commands

- `dtc certificates issue <cohort>` prints the plan. With `--yes` it queues the
  graduates without a certificate, and they are emailed.
- `--yes --enrollment-id N` renders those few inside the request, replaces their
  files and emails nobody. The server takes 3 per request because a request
  ends after about 76 seconds; the CLI splits a longer list.

## What is reported, and where

The dead-work notice (`dead-work-alert.md`) has a "Certificates" section:

- certificates failing for more than an hour, with the error: once in the hourly
  run, then in every daily digest until fixed;
- a cohort that closes a project within 21 days and has no signer;
- the `certificates-bot` API credential expiring within 14 days, or expired.

The worker uses no expiring credential. It runs inside the site with
`BANNER_GENERATOR_*` and `CERTIFICATE_AWS_*` from its environment. The
`certificates-bot` token is only for staff `dtc` commands.

## Why nothing was issued automatically before 23 December 2026

Checked against production on 25 December 2026, gate by gate.

| Gate | State | Evidence |
| --- | --- | --- |
| Deadline automation on | open since 10 Dec | `COURSEWORK_DEADLINE_START_AT` is 2026-12-10; every earlier cohort closed before it, the latest on 24 Nov. SMA 2026 (21 Dec) was the first one eligible |
| Certificate template exists | open | rows 1 to 6 cover all six Zoomcamps |
| Follow-up queued at scoring | open | job `4b8148c9`, `issue_certificates` for project 42, created 22 Dec 12:00 UTC |
| Worker may write to the certificate bucket | **blocked** | no `CERTIFICATE_AWS_*` on the worker, so S3 answered AccessDenied; the job died after 5 attempts. Fixed on 23 Dec |
| A dead follow-up is repeated | **blocked** | its deduplication key is spent, so nothing queued it again. Fixed by the reconcile schedule |
| Renderer answers for a whole cohort in one job | **blocked** | 12 reconcile jobs died on 23 Dec 09:39 to 12:16 UTC on renderer 502s; the 13th finished the cohort. Fixed by the queue above |
| `cb_curriculum_certificate` written | **not wired** | nothing wrote it before `cd7bf5a8`; 4,170 rows on 25 Dec |

The expired `certificates-bot` token (21 Dec) blocked only manual `dtc`
commands, never this path.
