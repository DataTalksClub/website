# DTC Studio and CLI operations

Inventory as of 2026-12-10. The DTC site mounts the local Studio shell and
Studio Courses, plus Community Base 0.5.48 search and user tools, mail and
content sync. The route and permission sources are
[`website/urls.py`](../../website/urls.py),
[`studio/urls.py`](../../studio/urls.py),
[`studio_courses/urls.py`](../../studio_courses/urls.py), and the
[`management_api/urls.py`](../../management_api/urls.py) API router. The
operator entry points are the [dtc command groups](../../dtc_cli/dtc_cli/commands).
This inventory includes reads, exports and mutations, including multiple
actions under the same form or API endpoint. Redirects and dashboard links
lead to the corresponding rows. Package routes for other Studio installations
and break-glass Django admin live outside this site's Studio surface.

## Website Studio

| Area | Studio operations | dtc command or remaining work |
| --- | --- | --- |
| Studio access | Check access to Studio and the management API health endpoint | `whoami` checks the API with `studio.home.read`. |
| Slack applications | List queue by state, page results, inspect applicant questionnaire, sponsor reference and LinkedIn evidence | `slack applications list`, `slack applications show` |
| Slack applications | Approve or reject pending request, verify submitted LinkedIn checklist, record missing/private/mismatched evidence, read the outcome | `slack applications review`, `linkedin-verify`, `linkedin-correct`, `show` under `slack applications` |
| Slack invitation operations | View invite-destination status and rotate the write-only destination | Wrap `slack.destination.status` and `slack.destination.rotate`. Read the new destination from stdin. |
| Slack moderation | Preview invitation branch, confirm scoped branch suspension, record individual Slack member status | Wrap `slack.branches.preview`, `slack.branches.suspend`, `slack.members.slack_status`. Preserve the scope-token and count checks. |
| Slack joins and appeals | Browse join reports and callback observations, record enforcement outcomes, switch observation/enforcement mode, list appeals, decide an appeal | Wrap `slack.joins.report`, `slack.member_joins.report`, `outcome`, `mode`, and `slack.appeals.list` and `decide`. |
| Partner codes | List, inspect, create, update and disable codes | Add management capabilities and commands with the existing partner-code permission and secret handling. |
| Surveys | List/create, inspect/edit draft and aggregates, preview and validate draft, publish, close, reopen | Add management capabilities and commands for each operation. |
| Site settings | Read and update the announcement banner message and enabled state | Wrap `site.settings.read` and `site.settings.write`, preserving per-key revisions. |
| Site navigation | Read and replace navigation with ordered visibility, labels and targets | Wrap `site.navigation.read` and `site.navigation.write` with expected revision. |
| Site sponsors | List and create entries | `sponsors list`, `sponsors create` |
| Site sponsors | Inspect, update, archive, reactivate and export | Wrap the corresponding `site.sponsors.*` capabilities. Retain confirmation and reason on exports. |
| API credentials | List, issue, rotate and revoke | Wrap `management.credentials.*` as authorized operations with confirmation, scoped issuance and one-time secret handling. |
| Audit | Browse/filter, inspect an event, export a bounded selection | Expose the Studio-equivalent audit reads and export, including the export's reason and confirmation. |
| Event identities | List and inspect external event identity records | Wrap `events.identity.read` and `events.identity.detail`. |
| Events | List/filter, inspect, create, update, publish, cancel, complete, upload/stage banner, export registrants, import attendance, message registrants and set reminders | `events list`, `get`, `create`, `update`, `publish`, `cancel`, `complete`, `upload-banner`, `export-registrants`, `import-attendance`, `message`, `reminders` |
| Event media and speakers | Read event pictures, list/create speakers and update the speaker title | `events speakers list` and `create` cover two operations. Add pictures retrieval and speaker title update. |
| Event series | List, create, inspect, update, attach event, detach event | `events series list`, `create`, `get`, `update`, `attach`, `detach` |
| Event Q&A | Read session and questions, update controls/provision, moderate a question, retry provisioning, create/revoke cohost invite | Wrap the `events.qna.*` capabilities. |
| Course catalog and cohort projects | List/inspect/update courses, inspect/update cohort project settings | `courses catalog`, `show`, `update`, `project-show`, `project-update` |
| Course instructors and self-paced | Read/set instructor assignments, show/open self-paced enrollment | `courses instructors show/set`, `courses self-paced show/open` |
| Course peer reviews | Inspect peer-review assignments and assign reviews | `courses peer-reviews`, `courses assign-peer-reviews` |
| Course sponsors | Read assignments, add/remove sponsor, edit assignment note | `courses sponsors list/add/remove/note` |
| Certificates | List certificate candidates, preview and issue; read/write course certificate template | `certificates list/preview/issue` cover the cohort flow. Add template read/write via `courses.certificate_template.*`. |
| Project enrichment | Read/set enrichment, import rows, list missing values | `projects enrichment get/set/import/missing` |
| Project facets | Read, set, import, see vocabulary, read queue | `projects facets show/import/vocab/queue`. Add a direct single-project set command for the `courses.project_facets.write` operation. |
| Course launch reads | Lists/details for templates, versions, courses, cohorts, assignments, plans, announcements and schedules; timings and batch preview | Wrap the resources of `courses.launch.read`. |
| Course launch changes | Save, publish or archive templates; create course or cohort; save assignment/destinations; update timing; generate cohort launch; compose single or fan-out announcement; edit, approve or cancel | Wrap every `courses.launch.write` action. |
| Course launch dispatch | Test send, schedule, send now, launch and schedule a previewed batch | Wrap every `courses.launch.send` action, preserving confirmation and batch preview checks. |

`events update`, `events series update`, `courses update`,
`courses project-update` and `courses instructors set` have command parsers
but currently fail at the HTTP boundary. Restore the shared client's
`patch` and `put` methods and add transport-level tests. The same defect
affects the CLI-only resource update, submission-link, repository and cohort
format commands.

## Studio Courses

| Operations | dtc command or remaining work |
| --- | --- |
| Browse course administration and course detail | `courses catalog/show` expose catalog data. Add the operator's course and cohort administration read model, including its coursework and enrollment state. |
| Create/edit campaigns, stop/open registration, view campaign registrations | Add campaign reads and writes with the existing lifecycle rules. |
| Inspect course signup events, save the kickoff event and event series, open the CloudWatch dashboard | Add signup-event reads and writes. Provide equivalent metrics discovery through the authorized observability route. |
| Open/close homework, score/rescore, extend deadline, notify scores | Add one scoped operation per action, with the same validation, notifications and audit behavior. |
| Save homework answers, set or clear correct answers, list submissions and inspect/edit a submission | Add coursework answer and submission operations. |
| Assign project reviews, extend deadlines, score, list project submissions and inspect/edit one submission | `courses assign-peer-reviews` covers the management API assignment flow. Match the Studio Courses assignment behavior and add remaining project operations. |
| List enrollments, inspect/edit enrollment and toggle learning-in-public, list/resolve leaderboard complaints | Add enrollment and complaint capabilities that keep the same staff authority and revision checks. |

## Mounted Community Base tools

| Operations | Remaining work |
| --- | --- |
| Search, list/export users, inspect user detail, add/remove user tags, create/edit/delete member notes, start/stop impersonation | Track shared capability work for user operations and search. Design a supported impersonation workflow that preserves authentication, actor attribution, expiry and audit boundaries. |
| List mail deliveries and read delivery detail; list/inspect templates, preview a template, send a controlled test and publish a template version | Add or reuse shared mail capabilities. Preserve recipient redaction and the controlled test allowlist. |
| List/filter announcements and inspect delivery status, compose/preview audiences, save drafts and queue a send | Add or reuse the shared announcement capabilities. Keep audience and live-send confirmation in the CLI. |
| Browse content sources, edit a source, trigger a regular or forced sync, read history and worker state | Add or reuse shared content-sync capabilities at the site boundary. |

The [implementation checklist, #695](https://github.com/DataTalksClub/website/issues/695)
tracks the remaining work under [Studio management parity, #7](https://github.com/DataTalksClub/website/issues/7).
For [Slack onboarding, #670](https://github.com/DataTalksClub/website/issues/670),
add parity for the new manual-renewal and moderator outcomes as their scoped
API contracts land. Keep first-vouch invitation delivery a service-side
effect. Map each new Studio operation to its CLI command and include a scoped
refusal test, a controlled successful operation and readback where applicable.
