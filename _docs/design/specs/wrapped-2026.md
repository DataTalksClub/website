# DataTalks.Club Wrapped 2026 — design and source matrix

Wrapped is the site's year in review. It grew out of the Course Management
Platform (CMP) Wrapped; 2026 makes it site-wide and shareable by members.

## Three journeys, three pages (one primary goal each)

| Page | URL | Audience | Primary goal / CTA |
|---|---|---|---|
| Community aggregate | `/courses/wrapped/<year>/` | public | See the community's year; CTA: explore courses |
| Member private page | `/courses/wrapped/<year>/<student_id>/` | the member (and staff), signed in | Review my year; CTA: **Create a share link** (once shared: copy link, secondary *Stop sharing*) |
| Shared page | `/courses/wrapped/<year>/s/<token>/` (+ `card.png`) | anyone with the link, signed out | See one member's safe summary; CTA: explore courses |

## Sharing rules

- Opt-in: nothing is shared until the member presses *Create a share link*.
  Revocable: *Stop sharing* kills the link; sharing again mints a new token, so
  an old link never revives.
- The token is random (`secrets.token_urlsafe`), never the account id.
- The shared projection is a whitelist (`shared_wrapped_projection`): the
  generated pseudonym, hours, homework and project counts, peer reviews,
  certificates, course titles, event registrations/attendance. It never holds
  email, account id, enrollment ids, rank, points per course or any link into
  the private pages. Shared pages and the card are `noindex`.
- Campaign controls on `WrappedStatistics` (admin): `is_visible`,
  `sharing_enabled`, `is_final`. Sharing is off until an operator opens it.
- `is_final` is false until the year is closed and checked; until then every
  page says "So far in 2026 · data through <date>" and never calls the figures
  final. The card says the same.

## Source matrix (calendar 2026 only)

| Source | Table / field | Counted as | Not inferred |
|---|---|---|---|
| Homework | `Submission.submitted_at` in year | homeworks submitted | — |
| Projects | `ProjectSubmission.submitted_at` in year | projects submitted | — |
| Peer reviews | `PeerReview.submitted_at` in year | reviews given | — |
| Hours | self-reported lecture/homework/project time, capped 100h per entry | hours learning | missing time is 0, shown as N/A when 0 |
| Certificates | `Enrollment.certificate_url` on an enrollment active in the year | certificates on courses worked in the year | no issue date exists, so this is **not** "issued in the year" |
| Site events, registered | `events.EventRegistration` (`confirmed`/`attended`), event starts in year | events registered for | a pending/cancelled/expired registration |
| Site events, attended | `EventRegistration.attended_at` set / status `attended`, event starts in year | events attended | attendance is never taken from registration |
| Imported event registrations | `event_registrants.EventRegistration` via `identity.account`, status not `declined`, event starts in year | events registered for (historical Luma/Eventbrite) | **attendance** — provider status is registration only; identities with no account stay disconnected and are never matched by name |
| Course registrations | `CourseRegistration` | not used | not activity |
| Leaderboard / points | `Enrollment.total_score` | unchanged CMP behaviour | — |

An event present in both event sources counts once. A member with only event
activity gets a Wrapped row too (site-wide), with zero course figures.
