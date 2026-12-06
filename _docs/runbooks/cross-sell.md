# Cross-sell after registration

After someone registers on a course page (`/courses/<family>#register`), the
registered state and the confirmation email suggest other open courses. The
registered state shows them as one quiet line of links, "Also open for
registration: …", limited to courses with an open, non-application
registration and a real start date; there are no checkboxes, no per-row
Register buttons and no bulk action any more (owner decision 2026-12-06: the
old panel was "huge and confusing"). Code: `courses/services/cross_sell.py`;
line: `courses/templates/courses/_registration_done.html`.

## Relevance rule

The rule is deterministic, and everything it reads lives in the database.

1. **Candidates.** A candidate is an active `RegistrationCampaign` that passes
   all of these:
   - it is not the campaign just registered for, and not another cohort of
     the same course family;
   - it does not have `exclude_from_suggestions` set, and its slug is not in
     `CROSS_SELL_EXCLUDED_CAMPAIGNS`;
   - its cohort, if it has one yet, is visible, its family is visible, and
     the cohort is not finished. A "next cohort" campaign without a cohort is
     allowed;
   - the visitor is not already registered for it (by account or by email)
     and not enrolled in its cohort.
2. **Order.** The campaign's curated `suggested_campaigns` come first, then
   every other candidate. Within each group, campaigns are sorted by cohort
   start date (soonest first, undated last), then by slug.
3. **Limit.** The first `CROSS_SELL_MAX_SUGGESTIONS` (default 3) are shown.

The fallback means the block is never empty just because a campaign has not
been curated yet.

## Configuration

- **Per course:** Django admin → Registration campaigns → *Cross-sell*.
  - `suggested_campaigns` is the curated list for this course ("after
    registering here, also suggest …"). It is one-directional.
  - `exclude_from_suggestions` keeps a campaign out of every suggestion
    list.
- **Environment:**
  - `CROSS_SELL_MAX_SUGGESTIONS` (int, default 3).
  - `CROSS_SELL_EXCLUDED_CAMPAIGNS` (comma-separated slugs).

## One-click registrations made earlier

The success panel used to register a visitor for picked suggestions in one
click (`POST /courses/register/<slug>/also/`, removed with the panel). The
rows it made still exist (`source="xsell"`, `referred_by` = the source
registration), so two helpers stay:

- `cascade_confirmation`: the source's confirmation link also confirms its
  unconfirmed one-click copies.
- `follow_email_fix`: "Wrong email? Fix it" moves unconfirmed copies to the
  corrected address. Deleting the source deletes its unconfirmed copies.

## Tracking and conversion

`CourseRegistration.source` records where each registration came from:

| source | meaning |
| --- | --- |
| (empty) | the plain registration form |
| `xsell` | one-click from the old success panel (historical rows only; `referred_by` = the source registration) |
| `xsell-link` | registered after following an "Also open for registration" link (`?src=xsell`; the campaign URL counts the click, then 301s to the course page) |
| `xsell-email` | registered after following a link in the confirmation email (`?src=xsell-email`) |

The funnel is recorded through `record_event`. Event properties contain slugs
and ids only, never email addresses.

- `cross_sell.impression`: each render of the "Also open" line. Properties:
  `from_campaign` and the comma-separated `suggested` slugs.
- `cross_sell.click`: each campaign page visit with a recognised `src`.
- `cross_sell.registered`: historical; nothing records it any more.

**Measuring conversion.**

- Registrations per source: filter by *source* in the admin, or run
  `CourseRegistration.objects.values("source", "campaign__slug").annotate(n=Count("id"))`.
- Link click-through = `cross_sell.click` ÷ `cross_sell.impression`.
- Link conversion = registrations with source `xsell-link`/`xsell-email` ÷
  `cross_sell.click`.
