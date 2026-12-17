# Design token, CSS reuse and course UX audit — 17 December 2026

Audit only. Nothing was changed in any repository. Source: `origin/main` at 31eea7607
(2026-12-17). Rendered checks: production (signed out, 78 URLs, GET only) and a local
server with synthetic data (signed in, 5 personas, real form submits). Viewports 390 and
1440 (1920 for home and Academy), light and dark. Paths are relative to the website repo.

The per-area agent reports, scanners and screenshots behind each section are kept outside this
repository in the owner's agent reports folder `dtc-website-design-audit-2026-12-17`.
This document is point-in-time: it records findings and proposals and authorizes no change.

## 1. Verdict

1. Colour, radius, shadow, border and spacing tokens hold. Rendered pages show 0 off-token
   colours and radii, and no raised shadow on any control. `--shadow-cta*` is gone.
2. Typography has no tokens at all, and no guard scans it. This is where almost all drift
   is: 684 raw `font-size` declarations (96 distinct values) in source; 75 distinct rendered
   sizes on public pages; 11 h1 sizes and 7 h1 left edges at 1440.
3. Other families with no tokens and no guard: weight, line-height, letter-spacing,
   breakpoints (26 to 35 distinct), z-index, motion, control heights, icon and avatar
   sizes, measures, opacity.
4. 43% of the site's CSS (about 10,900 of 25,300 lines) lives in template `<style>` blocks.
   An estimated 20 to 25% of all declarations are redundant (estimate, categories overlap).
5. The guards have holes exactly on the pages that matter: course journey pages
   (`extra_styles` / `auth_styles` blocks, 27 templates, 1,074 declarations),
   `course_platform_templates/`, and Academy (spacing test excludes it by a TODO).
6. Course journeys have real UX defects beyond styling (section 5).

## 2. Bugs found on the way (not style opinions)

| # | Where | What |
|---|---|---|
| 1 | `courses/templates/projects/eval_submit.html:229` | Peer review form is `novalidate`: an empty review is accepted, saved with `None` answers and counted as done (rendered, verified) |
| 2 | `courses/templates/projects/results.html:119-123`, `views/project_results.py:96-135` | Results page prints "Failed · 0 · reviewed enough peers: No" while the project is still in peer review (rendered, verified) |
| 3 | `core/static/core/css/design-system.css:2975, 2990` | `var(--text-sm)` is used but never defined; the email-confirm banner silently inherits 1rem |
| 4 | `design-system.css:35` vs 34 uses of `font-weight: 800` | Quicksand is declared 300 to 700, so 800 probably renders as 700 (inference, not measured) |
| 5 | `accounts/templates/account/verification_sent.html:20, 31` | Fallback chains to tokens that do not exist; paints a raw rgba |
| 6 | `academy/templates/academy/sessions.html:70` | `/academy/sessions/`: hero CTA "Choose my sessions" scrolls to an empty 50px card when no session is offered (screenshot verified) |
| 7 | `courses/templates/courses/_registration_state_member.html:100` | Verified members are told "we will email a confirmation link", but they are registered at once (code reading) |
| 8 | `courses/templates/courses/course.html:292` | Phone: cohort action chips are a 984px scroller in 358px; "Edit course profile" and "Your certificate" are off-screen |
| 9 | Signed-in homework | An unregistered signed-in user can submit homework and is silently enrolled |
| 10 | `course_leaderboard.py:78,163,168`, `course_enrollment.py:189`, account settings | Three saves give no confirmation; the leaderboard flash shows on the next page visited |
| 11 | `courses/templates/courses/enrollment.html:237` vs `:274-286` | Says the certificate name is managed in account settings, then shows an editable certificate-name field |
| 12 | `courses/templates/courses/course.html:410` | `total_score|default:"N/A"` prints "N/A" for a score of 0 |
| 13 | `templates/core/home.html:770` | Typo "Upskil yourself", pinned by `core/tests/test_homepage.py:288` |
| 14 | Footer, all pages at 1440 | "Version20261217-…" with no space |
| 15 | Homework and review forms, dark theme | Native radios and checkboxes render as solid light discs that look selected |
| 16 | HTTP 429 page | Bare monospace text on black, no site shell |
| 17 | `accessibility.css:26` vs `design-system.css:538` | `.skip-link` z-index 100 vs 200; wiki popover (20) sits under the docked player (40) |

## 3. Off-token findings by area

### 3.1 Shared sheet and feature sheets
- `design-system.css` outside palette blocks: 0 raw colours, 0 raw shadows; 158 font-size
  declarations (38 distinct), 80 font-weight, 41 line-height (17 distinct), 15 z-index
  (8 distinct), 4 spellings of one fast duration (0.12s, 0.14s, 0.15s, 120ms), 22 distinct
  media/container conditions.
- Meta text band 0.78 to 0.95rem: 10 values in 96 uses. Card-title band 1.02 to 1.22rem:
  7 values in 27 uses. The guide licenses this with ranges ("Meta 0.85–0.92rem").
- Tap target `2.75rem` is a literal 44 times in shared sheets (78 across the site).
- Feature sheets re-invent the page h1 three times (podcast player, Q&A, Q&A room) and the
  band h2 four times.
- `content/faq_assets/css/main.css` and `syntax.css`: no template links them; they carry
  107 raw colours and 86 of the colour allowlist entries.
- Hard-offset shadows: only `core/static/core/css/event-art.css:85, 121, 185`, inside the
  drawn event artwork, sanctioned by the guide and `test_design_border_tokens.py:255`.

### 3.2 Course pages
- No course page uses Tailwind. Tailwind, `courses/static/courses.css`, FontAwesome and
  Inter load only from `course_platform_templates/base.html:20-32`; no reached learner page
  (91 captures) links them.
- `courses.css`: 2,475 lines, 614 raw values, 114 of 196 classes referenced nowhere. Before
  deleting, check which community-base package URLs still render that shell.
- Live course CSS: 713 raw values, almost all unscanned families (font-size 239 with 52
  distinct, weight 108, sizes 181).
- 7,142 lines of CSS inside course templates vs 1,760 in the 7 course feature sheets.
  14 pages are fully on the design system, 33 are hybrids. Worst: `courses/dashboard.html`
  (868 lines, 116 raw), `homework/homework.html` (536), `projects/site_gallery.html` (494),
  `courses/course_list.html` (421), `accounts/account_settings.html` (286 lines, 66 raw).
- `courses/_module_rail_styles.html` (749 lines) is inlined on every module, lesson,
  homework and project page; it should be a feature sheet.
- Same thing, several stylings: note paragraph (11 classes, 9 identical), field error (4,
  two in olive instead of danger), notice box (4), text field (same rule rewritten 3 times
  plus `cb-input`), tables (4, no shared table), toggle switch (2 to 3), progress bar (3),
  page hero (none shared; `.auth-hero` identical in 7 files).
- Rendered: h1 has 8 sizes and 5 left edges across one course; inputs have 4 heights
  (44, 50, 52, 55px); three control families (`.field-input` + `.cta`, `.cb-input` +
  `.cb-button`, Tailwind `h-4 w-4` checkboxes).

### 3.3 Landing and Academy
- `academy/templates/academy/_styles.html`: 781 lines, 157 off-token values, 92 raw spacing
  literals (51 are 1:1 swaps to existing tokens). 149 of 181 rules are page-local and
  re-implement shared pieces (hero, section, person chip, stat tiles, closing panel).
- Academy blocks differ page to page: h1 (2 sizes, neither the site h1), form container
  (3), form padding (1.5 / 1.35 / 1.25rem), card titles (4 sizes), closing CTA (3 drawings,
  absent on sessions), chapter frame (2).
- Rendered Academy: hero facts strip is six 121px columns at 1440/1920 ("Format" wraps to
  5 lines; the guide says two rows of three); syllabus card fills 544 of 848px; programme
  cards on `/academy/` have no button; Bildungsgutschein card order swaps between rows.
- `templates/core/home.html`: 428 lines, 62 off-token values, 26 rules restyle shared
  classes unscoped (`.featured`, `.catalog-scroller`, `.sponsor-card`). The closing CTA is
  written three times (home, tour, shared `.tour-cta`); the hero duplicates
  `.landing-hero-*`.
- Rendered home: the primary button is drawn five ways and six green buttons show in one
  scroll; the hero primary is "Explore free courses", the closing primary is "Create free
  account"; "Latest" cards start at different heights; carousel arrows sit bottom right
  (guide: top right of the band head); dark theme keeps sponsor tiles cream.
- Phone: actions not full width, tap targets 19 to 27px on name and section links, consent
  dialog covers "Create account" on `/accounts/signup/`.

### 3.4 Other public pages
- Family landing `/courses/de-zoomcamp`: three widths on one page (848 column, stage cards
  broken out to 1168, 704 FAQ, 480 registration panel).
- The two family landings draw "How the course works" differently (chips above headings,
  heading size, card heights, button sizes); the Production AI Agents h1 carries a year.
- Component variants across families: chips 6, status 5, secondary button 3, disclosure 4,
  table heads 4, arrow-link sizes 5, band h2 7 sizes.
- Leaderboard: unexplained star discs, score column left-aligned, 100 of 129 phone tap
  targets under 44px. Homework stats table is cut off at 390 with no scroll cue.
- Horizontal page overflow: 0 on every capture (content is clipped instead in three places).

## 4. Token library

### 4.1 What exists
125 tokens on `:root` in `design-system.css`: colour, art, code, chart, space (8 steps plus
9 roles), radius, border, shadow, shell widths, fonts. 49 of them are not in the guide; the
guide's dark column is stale for 23 of 28 colours; its type table still documents uppercase
chips that the same guide bans. There is no single token reference and no rendered
styleguide route.

### 4.2 Proposed additions (about 80 names, absorbing about 1,750 raw declarations)

Fixed type (step = most frequent value in its cluster; 267 of 522 sites move, nearly all
by 0.65px or less):

| Token | Value | Absorbs |
|---|---|---|
| `--text-2xs` | 0.72rem | 0.6–0.75rem, 11px, 12px |
| `--text-xs` | 0.8rem | 0.78, 0.8, 0.8125, 0.82, 0.84 |
| `--text-sm` | 0.85rem | 0.85, 0.875 |
| `--text-md` | 0.92rem | 0.88, 0.9, 0.92–0.95 |
| `--text-base` | 1rem | 0.98, 1, 1.02 |
| `--text-lg` | 1.05rem | 1.05, 1.08 |
| `--text-xl` | 1.125rem | 1.1–1.22 |
| `--text-2xl` | 1.35rem | 1.25–1.35 |
| `--text-3xl` | 1.6rem | 1.5, 1.6 |

Fluid type:

| Token | Value | Sites |
|---|---|---|
| `--text-lede` | `clamp(0.95rem, 1.5vw, 1.05rem)` | 30 |
| `--text-lede-lg` | `clamp(1.05rem, 2vw, 1.2rem)` | 2 |
| `--text-h3` | `clamp(1.15rem, 2.4vw, 1.55rem)` | 10 |
| `--text-h2` | `clamp(1.4rem, 3vw, 1.87rem)` | 15 |
| `--text-title` | `clamp(1.7rem, 3.4vw, 2.5rem)` | 20 |
| `--text-h1-detail` | `clamp(1.9rem, 4.2vw, 2.75rem)` | 13 |
| `--text-h1` | `clamp(2.1rem, 4.9vw, 3.4rem)` | 13 |
| `--text-display` | `clamp(2.5rem, 5.6vw, 4.25rem)` | 1 |

Other families:

| Family | Tokens |
|---|---|
| Weight | `--weight-regular` 400, `--weight-body` 500, `--weight-medium` 600, `--weight-bold` 700 (absorbs 800) |
| Leading | `--leading-none` 1, `-heading` 1.12, `-snug` 1.3, `-normal` 1.5, `-body` 1.6, `-reading` 1.75 |
| Tracking | `--tracking-display` -0.03em, `-heading` -0.015em, `-normal` 0 |
| Layers | `--z-below` -1, `-base` 0, `-raised` 1, `-sticky` 20, `-dropdown` 30, `-docked` 40, `-banner` 50, `-nav` 60, `-dialog` 90, `-skip` 200 |
| Motion | `--motion-stagger` 25ms, `-fast` 120ms, `-base` 180ms, `-enter` 240ms; `--ease-standard`, `--ease-out` |
| Sizes | `--control-height` 2.75rem, `-lg` 3.25rem, `-sm` 2.25rem; `--icon-sm/md/lg` 1 / 1.25 / 1.5rem; `--dot-size` 0.7rem; `--disc-sm` 1.75rem; `--avatar-md/lg` 2.5 / 3rem |
| Widths | `--measure-title` 20ch, `--measure-narrow` 32rem, `--entrance-width` 27rem, `--panel-width-sm` 12rem, `--panel-width` 20rem (existing `--form-measure` 46rem and `--reading-width` 44rem are written as literals 20 times) |
| Edges | `--edge-thin` 1px, `--edge-thick` 2px |
| Misc | `--opacity-disabled` 0.5, `--opacity-pending` 0.78, `--underline-offset` 0.2em, `--focus-offset` 2px, `--focus-offset-inset` -3px |
| Colour gaps | `--logo-plate` (#fdfaf3, or reuse `--chart-ground`), `--olive-hatch`, `--scale-indigo-1..5`, one home for `--cert-*` (declared twice) |
| Breakpoints | Fixed list, enforced by a guard because `@media` cannot read custom properties: 36, 40, 48, 62, 69rem |

Delete rather than tokenise: 39 copies of `:root { --page: var(--lavender) }` (flip the
default), up to 18 `box-shadow: none` resets, `font-weight: 800`, 8 dead page-local
tokens, 9 local aliases of global values, px font sizes in `dashboard.html:182, 199, 764`.


### 4.2a Decision recorded
Owner, 2026-12-17: the three hard-offset shadows inside the drawn event cover
(`core/static/core/css/event-art.css:85, 121, 185`, `--art-shadow`) are approved artwork and stay.
The 2026-12-16 ban on raised shadows covers controls only.

### 4.3 What makes it a library agents actually use
1. `_docs/design/tokens.md` generated from the `:root` blocks (token, light, dark, role,
   use count), with a test that fails when it is stale.
2. A `/styleguide/` route (staff or DEBUG) rendering swatches in both themes, the type
   scale, the spacing ruler and every shared component.
3. Guards per new family with per-file ratchets; a "every `var(--x)` resolves" test; a
   "every token is documented" test.
4. One line in the website `AGENTS.md`: consult `tokens.md` before styling; a new token
   goes into `design-system.css` plus the reference in the same change.

## 5. Course UX (owner priority)

### Sign up and register
- Email registration is 5 screens, 4 submits and one email round-trip. Email is asked
  twice and a "Short bio" is required. No step indicator. After confirming, the learner
  lands back on the marketing landing; on a phone the success block is about 2,950px down.
- Five different "check your email" screens; the resend control has 8 labels.
- Register vs enrol is explained in one branch only (`course.html:645`).
- `_registration_panel.html:38-45` hard-codes one course's prerequisites for every
  application course.

### Deadlines
- Member home at 390: "Due soon" starts at y=1693 of 3131, below onboarding, confirm-email
  and the course list. Cohort page at 390: Homework at y=1551, Projects at y=2205, below
  the "Your first steps" promo.
- The peer-review deadline is missing from the project page and the review list; it shows
  only inside each review form. The project hero keeps the submission deadline during
  peer review.
- Five rendered date formats and two time zones; the project form shows "Last saved" in
  UTC; results print an unformatted server-time date. The zone is never named next to a
  deadline. Over ten format strings in templates against one documented rule.
- What works: each row has a date plus "N days left", the hero has "Open current
  homework", a calendar feed exists (as a bare link at the foot of the cohort page).

### Homework
- "Save" is final on the classic form ("Save submission") and a draft on the module page
  ("Save answers"; only "Submit homework" counts).
- Errors show twice (inline text under a browser bubble), only the first invalid field is
  reported; on the homework page all messages render as info.
- Closed, unsubmitted homework is a dead end (one line). Closed-but-submitted looks
  editable. The scored view shows "Score 4" with no maximum.
- Four systems for required/optional marks; the learning-in-public field is drawn 4 ways.

### Project and peer review
- The project form is the vendored `cb-*` class system: no required markers, olive errors,
  no error summary, no sticky save on phone (button at about y=2120), a plain "Remove"
  button directly under "Update submission", duplicate notices.
- A completed project page has no link to its own results.
- Peer review is named five ways (peer reviews, Evaluations, Review progress, evaluations
  done, Evaluate/Review X's submission); the peer has two names (display name in the
  list, alias in the form). 4 screens per review.
- Phone review form clips the repo URL and commit hash.

### Scores, certificate, settings
- "Course dashboard" is cohort statistics, not the learner's progress.
- One page has three names: "Edit course profile", "Edit enrollment details", "(change)".
  Certificate name is editable in three places.
- "Passed" is drawn three ways (pill, dot, bar segment) with two pill tones.
- A finished cohort still shows "Your first steps 0 of 3".
- Twelve state labels (Open, Not submitted, Review, In review, To review, Scored (4),
  Scored · 4, …).

### Vocabulary (uses / files)
register 91/29, apply 23/11, join 17/12, enrol 13/7, sign up 10/9 · sign in 53/29, log in
46/14 · deadline 36/18, due 12/10 · review 42/17, evaluate 28/7, peer review 19/11 ·
cohort 60/19, edition 14/6.

### Shared pieces the flows are missing
`courses/_deadline.html` (replaces 12 hand-written lines), `core/_messages.html` (replaces
4 renderers), one `forms/_field.html` (replaces 4 partials, with a local override of the
package project form), `courses/_score.html`, the state pill extended to projects and
reviews, a shared `.data-table`, a shared `.page-hero`.

## 6. CSS to reuse (prioritised)

| # | Shared primitive | Replaces | Est. lines |
|---|---|---|---|
| 1 | Delete dead legacy in `courses.css` | 95 unreferenced classes | ~870 |
| 2 | `.stack`, `.cluster`, `.cluster-between` | 83 rules that are exactly `display:grid; gap`, 142 flex-wrap rows; no layout utility exists | ~1,100 |
| 3 | `.page-hero` + `.lede` | 33 hero prefixes; breadcrumb block copied 23 times (22 byte-identical); 9 h1 clamps | ~450 |
| 4 | `.note`, `.num`; reuse `.mono-note` | 155 rules that only set muted colour plus a small size | ~400 |
| 5 | One auth/account stylesheet | `.auth-*` re-declared in 7 files; toggle written 3 times | ~350 |
| 6 | `.actions` | 57 `*-actions` names | ~330 |
| 7 | Responsive grid utilities | 70 rules that only switch columns at a breakpoint | ~240 |
| 8 | Merge `design-system.css` and `courses.css` forks | ~20 classes defined in both with conflicting values | ~200 |
| 9 | `.link-underline`, `.target-44`, `.btn-reset`, one focus ring | 28 + 63 + 16 + 10 rules | ~180 |
| 10 | One `wrapped.css` | 3 wrapped pages sharing 11 to 14 verbatim rules | ~160 |
| 11 | Use `.callout` (+ sand tone), `.card`, `.field-input`, `.sr-only`, `.status-pill` | 19 + 27 + 7 + 9 + 6 re-implementations | ~430 |
| 12 | `.list-plain`, `.section-seam`, `.cta-block` | 31 + 21 + 12 rules | ~250 |

Also: 121 likely-dead classes outside test references (561 declarations); 57 `!important`
(38 in `courses.css`); Tailwind leftovers with no sheet behind them (`mt-10`, `text-2xl`
in `templates/public/_body.html`; `h-4 w-4` in the registration panel). Check the dozen
Bootstrap-style names against course content before deleting them.


## 7. Guard debt and blind spots

- Ten count-ratchets tolerate 728 violations: 280 on in-scope pages (231 of them duplicate
  blocks), 284 in the legacy shell, 109 in the unused FAQ sheets.
- Not scanned by any guard: `extra_styles` / `auth_styles` blocks (27 templates including
  homework, project, gallery, eval, results); `course_platform_templates/` for spacing and
  borders; Academy for spacing; static `.css` for spacing and borders; `:root` blocks in
  any file count as token definitions (113 raw colours exempt outside the canonical sheet);
  `color-mix()`, gradients, SVG attributes.
- The spacing and border ALLOWED tables contain 12 dead and 3 stale rows.
- `ui_deslop_check.py` and `css_audit` disagree on `tabular-nums` (26 of its 27
  "monospace" findings).

## 8. Coverage limits

- Not reached: OAuth sign-in and social connect, password reset round-trip, the embedded
  and stepper homework UIs (the seed has no shared modules), the on-site certificate page,
  referral rewards, Slack access pages, late-submission and approval states, 1920px for
  signed-in pages.
- The landing/Academy agent viewed about 55 of 208 slices; the rest rests on probe numbers.
- Production served three build ids during the crawl, so measurements may straddle builds.
- Line-saving numbers and the 20 to 25% redundancy figure are estimates.
- UX items marked "code reading" were not all reproduced in a browser; items 1, 2, 6, 8 in
  section 2 were.
