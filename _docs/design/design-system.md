# The design system

This is the contract for building a page on DataTalks.Club. It covers the tokens,
the page shell, the bands and the shared primitives. Where a rule is enforced by a
test, the test is named — that test, not this document, is the thing that fails.

The system lives in three places:

- **`core/static/core/css/design-system.css`** — the shared stylesheet: tokens,
  reset, masthead, bands, cards and every shared primitive — plus the **feature
  sheets** beside it (`graph.css`, `graph-explorer.css`, `event-art.css`,
  `podcast-player.css`, `wiki-finder.css`) that only the pages drawing that
  feature load.
- **`templates/core/_site_shell_head.html`** / **`_site_shell_foot.html`** — the
  shared shell *markup*: skip link, dark-mode bootstrap, impersonation banner,
  masthead and announcement; footer, theme toggle and script set.
- **`templates/core/content_page.html`** — the parent template ordinary pages extend.

## How a page carries its stylesheet

The design system is a **hashed, immutable static file**, not inline CSS. Every
page writes one tag in its `<head>`, before its own `<style>`:

```html
{% load design_system %}
…
{% design_system_css %}            {# or {% design_system_css "graph" "wiki-finder" %} #}
<style>
  /* page-specific rules follow */
</style>
```

The tag (`core/templatetags/design_system.py`) emits the `<link rel="stylesheet">`
for `core/css/design-system.css` and then each
requested feature sheet **in the fixed `FEATURE_STYLESHEETS` order**, so the cascade
between sheets never depends on how a template lists them. For a signed-out visitor it
first writes a one-line script that marks the root `dark-mode-boot` when the stored theme
is dark, so the dark ground (`--page-dark`) paints from the first frame instead of after
the body bootstrap runs. A page loads a feature
sheet only if it draws that feature; an unknown name is a template error.

- **Why linked, not inlined.** The system used to be included into every page's
  `<style>`: ~213 KB of CSS (78 KB of it comments) in every HTML response, about
  50 KB gzipped, re-sent on every page view. As a static file it is downloaded once
  and every later page reads it from the browser cache
  (`Cache-Control: max-age=315360000, immutable` from WhiteNoise), and the HTML of
  the Data Engineering Zoomcamp article fell from 70 KB to 22 KB gzipped. The
  measured comparison with full inline and with a critical-inline subset is in the
  DTC-ZOOMCAMP-PERF evidence README: linked is clearly best on repeat visits (a
  throttled phone paints the article in ~0.35 s instead of ~0.75 s and transfers
  27 KB instead of 510 KB) and within ~0.1-0.2 s of full inline on a cold first
  visit; a critical-inline subset painted a cold phone visit faster still, but
  needs a per-template critical-CSS build and re-applies the whole sheet after
  load, so it is not used. Do not add a font preload: measured, it competed with
  this render-blocking sheet on a slow connection and delayed the first paint.
- **Comments are free.** `core.staticfiles.MinifiedCssManifestStaticFilesStorage`
  strips comments and collapses whitespace in `core/css/*.css` at `collectstatic`
  time, before the manifest hash — so write the *why* beside every rule; it costs
  the visitor nothing. The minifier never touches strings or the space around
  `:` `+` `>` `~`.
- **Cascade order is unchanged**: design system, then feature sheets, then the
  page's inline rules. Page styles come **after** the design system, so an
  equal-specificity copy of a shared rule silently overrides it. A page that
  restates a primitive to get a different value is drifting, not designing.
- **No `@import`, no second global sheet.** One render-blocking core request plus
  only the features a page uses; never chain sheets.
- A `url()` in a sheet is written as an absolute `/static/...` path; the manifest
  storage rewrites it to the hashed name.

Page-specific rules live in the page template; shared primitives live in the
design system. If two pages need the same rule, it belongs in the design system;
if one feature on a few pages needs it, it belongs in that feature's sheet.

Template source must satisfy the readability contract in
`content/tests/test_public_template_source.py`: one opening tag per line, and Django
structural tags (`{% include %}` and friends) alone on their line.

## CSS guardrails

`core/tests/test_css_guardrails.py` (run by the normal suite and `scripts/ci.py
test-ci`) scans every stylesheet the site ships — the shared sheets, app static CSS,
each template's `<style>` / `page_styles` block and style partial, and inline
`style=""` attributes — with the scanners in `test_support/css_audit.py`:

| Check | Fails when |
| --- | --- |
| Colour tokens | a hex / `rgb()` / `hsl()` / named colour appears outside the `:root` and `body.dark-mode` palette blocks (`transparent`, `currentColor`, `inherit` are fine) |
| Type tokens | a `font-family` (or `font` shorthand) is anything but `var(--font-sans)` / `var(--font-code)` / `inherit` |
| Monospace UI | `--font-mono` appears anywhere, or `var(--font-code)` / `monospace` / `ui-monospace` is used outside genuine code selectors (`.prose code`, `.prose pre`, `.admin-code`, `.inline-code`) |
| Fake-mono UI labels | `text-transform: uppercase` (especially paired with wide `letter-spacing >= 0.06em`) appears in UI chrome outside genuine certificate art (`.certificate-preview-sheet`) |
| Radius tokens | a `border-radius` is anything but a `--radius-*` / drawn-circle token, `0` or `50%` |
| Card spacing | a vertical flex card uses `space-between`/`space-around`/`space-evenly`, or any rule reserves multi-line `em`/`lh` `min-height` boxes that stretch internal spacing on shorter text blocks |
| Shared components | a page rule's selector is nothing but shared component classes (`.card`, `.chip`, `.cta-*`, `.pill-button`, `.pagination-*`, `.field-input`, `.form-control`, …), i.e. it forks the component |
| Duplicate blocks | a rule with 3+ declarations repeats, declaration for declaration, a block another file writes |
| Rules written twice | a shared sheet has the same selector list twice in one context |
| Bundle budgets | a shared sheet's minified or gzipped size passes its `BUNDLE_BUDGETS` entry |
| Page styles | a template not on `PAGE_STYLE_TEMPLATES` gains a `<style>` — new page CSS goes into a feature sheet |

Today's remaining violations (legacy course-platform CSS, the FAQ asset sheets, mail
templates) are allowlisted **per file with a count**. The counts are a ratchet: a
file may not exceed its count, and when a file improves the test fails until its
entry is lowered, so the gain is kept. A new file never gets an entry.

- **Need a colour?** Add a token to `:root` *and* `body.dark-mode` in
  `design-system.css` with a trailing purpose comment, rebuild `tokens.md`
  (`uv run python scripts/build_design_tokens_reference.py`), and use `var()`.
- **Need a size, weight, layer, duration or width?** The same: look it up in
  [`tokens.md`](tokens.md); if no step fits, add the token there and in the CSS in
  one change ("Token library" below).
- **A sheet must grow?** Raise its `BUNDLE_BUDGETS` entry in the same change and say
  why in the commit; the budgets sit about 2% above the size at the time they were set.
- **A page needs CSS?** Prefer an existing primitive; if the rule is page-specific,
  put it in the page's existing `<style>`, or in a feature sheet registered in
  `FEATURE_STYLESHEETS` if more than one page draws it.

### On-demand UI de-slop check

`scripts/ui_deslop_check.py` is a fast, standalone (zero-Django-boot) static analyzer
for auditing templates and stylesheets on demand — it is intentionally **not** wired
into regular CI. Run it before/during UI cleanup passes:

```bash
make ui-deslop
# or invoke directly with filters:
uv run python scripts/ui_deslop_check.py --summary
uv run python scripts/ui_deslop_check.py --category buttons --path "templates/core/*"
uv run python scripts/ui_deslop_check.py --json
```

It checks seven categories: `buttons` (raw `.cta` markup bypassing `core/_button.html` /
`{% button %}`, rogue variants like `.cta-ink` / `.btn-dark` / bare `.btn`, inline
button styles, submit controls — `<button type="submit">`, `<input
type="submit|button|image">` — that bypass the include, and non-interactive
status/badge/pill/chip selectors styled with the primary button fill),
`monospace_labels` (monospace/`tabular-nums` and uppercase + wide tracking outside code
or certificate art), `dashed_dividers` (dashed borders on form/action wrappers and stray
`<hr>` inside `<form>`), `hardcoded_stats` (hardcoded community counts instead of
`site_stats.*`), `inline_styles` (HTML `style="..."` overrides), `slop_copy` (`"Coming
Soon"`, timestamp boilerplate, legacy `"View on GitHub"` in course templates, em-dash
clutter in short UI captions), and `card_spacing_tokens` (hardcoded `px` spacing in card
grids plus raw `border-radius`/`box-shadow`). Pass `--fail-on-findings` to exit `1` when
any match is found.

## The ordinary content-page shell

Ordinary public course/platform pages **extend `templates/core/content_page.html`**.
The parent owns the document shell, the normal content width and the two surfaces:

- a cream `band-cream` header holding breadcrumbs, the title and header actions;
- a lavender `band-lavender` content surface holding the page body.

Children fill `document_title`, `metadata`, `page_styles`, `page_header`,
`page_content` and `page_scripts`, and preserve their view context, forms, metadata,
scripts and routes inside those blocks. They do **not** recreate the doctype,
masthead/footer or top-level bands, and do not create a competing normal width.

A genuinely wide table or diagram may use `.shell-breakout` inside the content
surface, with a page-specific reason. The breakout grows to the home shell's
content box (`--shell-content`) and never past it.

The only top-level layout exceptions are the **homepage** (`core/home.html`) and the
**authentication pages**. Auth may use its own entrance width and composition (one
centred card on a single lavender band), but its content surface stays lavender. A registration page, dashboard, enrollment page,
leaderboard, homework or statistics page, module/unit page and project page are all
ordinary pages and use the shared parent.

One child draws no cream header: the **signed-in home**
(`templates/core/member_home.html`) overrides the parent's `header_band` block with
nothing, so it opens on the lavender content surface under the masthead (the owner
struck its hero). It keeps a visually hidden `h1`. No other page uses
`header_band`; a page with a title fills `page_header`.

Enforced by `courses/tests/test_content_page_shell.py`.

## Token library

**One lookup: [`_docs/design/tokens.md`](tokens.md).** It lists every token of the
library — colour, type, spacing, widths, sizes, borders, radius, shadow, layers,
motion, opacity — with its light value, dark value, purpose and use count, plus the
fixed breakpoints. It is generated from the token blocks of
`core/static/core/css/design-system.css` by
`scripts/build_design_tokens_reference.py`, so it cannot drift from the CSS.

The rule:

1. **Consult `tokens.md` before styling anything.** If the value you need is there,
   use its token.
2. **A missing token is added to the library, never written inline.** Add it to the
   `:root` block of `design-system.css` with a trailing `/* purpose */` comment (and
   to `body.dark-mode` when it is a colour), then run
   `uv run python scripts/build_design_tokens_reference.py` and commit the rebuilt
   reference in the same change. A page's own `<style>` never declares a token and
   never carries the raw value.
3. **Pick the nearest existing step before proposing a new one.** A new step needs a
   reason the existing ones cannot carry; "0.02rem off" is not one.

The sections below explain how each family is used. The values live in `tokens.md`;
where this guide repeats a value in a table, a test keeps the two equal.

Enforced by `core/tests/test_design_token_library.py`: the committed reference must
match the CSS; every `var(--name)` in a stylesheet or template must resolve to a
declared custom property (a fallback does not make a token exist; the reviewed lists
are properties a script sets at run time and documented unset hooks); and no file may
gain a raw `font-size` — today's raw sizes are a per-file ratchet that only goes down
as pages move to the `--text-*` steps. The scanners for the other families without a
guard yet (weight, line height, letter spacing, `z-index`, motion, sizes, edges,
opacity, offsets) are `css_audit.RAW_VALUE_FAMILIES`; their ratchets arrive with each
family's migration.

## Colour tokens

**Every colour goes through a token.** Tokens are defined on `:root` and mirrored on
`body.dark-mode` in the partial. If the colour you need is not here, add a token —
never an inline hex in a page. Pairings that must not flip with the theme have their
own tokens (`--on-green`, `--on-ink`, `--on-ink-muted`, `--band-ink-bg`); no rule
carries a literal for them.

A new colour is added to the shared library, not to the page that first needs it
(see "Token library" above). A few older pages still carry a page-local `:root`
palette mirrored in `body.dark-mode` (the cohort dashboard's timing ramp, the
certificate sheet's `--cert-*`); those are debt to fold into the library, not a
pattern to copy. Wherever a colour is declared, the rule it cannot escape is the one
above: hexes live in a token block, never inline in a rule, and every text pair
holds 4.5:1 in both themes.

### Core tokens

| Token | Light | Dark | Role |
| --- | --- | --- | --- |
| `--cream` | `#fdfaf3` | `#222530` | page/band background, "paper" |
| `--lavender` | `#eff1fc` | `#1b1f2d` | content band, tinted panels |
| `--mint` | `#eff5ea` | `#1c2d26` | events band, "build" panels |
| `--card` | `#ffffff` | `#2a2f40` | card and control surfaces |
| `--ink` | `#1e2136` | `#f4f1ea` | headings, borders, the dark band |
| `--body-text` | `#4c5066` | `#cbd0de` | body copy |
| `--muted` | `#5c6076` | `#aab0c4` | secondary copy, metadata |
| `--line` | `#1e2136` | `#767f9c` | ink edge of `--border-strong` (buttons, drawn marks) |
| `--line-soft` | `#d6d9e8` | `rgba(203, 208, 222, 0.24)` | soft frames, rules and seams |
| `--green` | `#2b7a35` | `#2d7d38` | primary action, hub accents |
| `--green-bright` | `#3ea94b` | `#42b350` | live markers, progress fill |
| `--green-deep` | `#41704e` | `#96d9a2` | quiet green notes |
| `--indigo` | `#5a62c4` | `#b5bdf8` | links, time marks |
| `--indigo-soft` | `#c9cdf2` | `#38405c` | soft indigo fills, avatars |
| `--shadow-soft` | `rgba(30, 33, 54, 0.16)` | `rgba(10, 12, 20, 0.42)` | the popover blur |
| `--focus` | `#1e2136` | `#f4f1ea` | focus outline |
| `--page` | `var(--cream)` | `var(--page-dark)` | body background |

### Extended tokens

| Token | Light | Dark | Role |
| --- | --- | --- | --- |
| `--lavender-deep` | `#dfe2f7` | `#333a54` | status pills, player stripes |
| `--sand` | `#f3f0e8` | `#33302b` | waitlist/past pills, readonly fields |
| `--olive` | `#6b6034` | `#e2d3a6` | text on `--sand` |
| `--green-ship` | `#1f6b2c` | `#96d9a2` | "you'll ship" lines, mint-pill text |
| `--danger-text` | `#cf222e` | `#ffa198` | a form field's own error text (`.a11y-error`); dakit danger status, ≥ 5.3:1 on `--card` in both themes |
| `--bubble` | `#b9bff0` | `#3c4463` | brand bubble: play discs, number discs |
| `--on-bubble` | `#1e2136` | `#f4f1ea` | glyphs and digits on `--bubble` |
| `--clay` | `#e0847a` | same | YouTube platform dot |
| `--gold` | `#e2c67a` | same | RSS platform dot |
| `--graph-edge` | `#b9bfd8` | same | drawn edges of a knowledge graph |
| `--on-ink` | `#ffffff` | `#ffffff` | heading text on the ink closing band (`.tour-cta`, the homepage close, Wrapped) |
| `--on-ink-muted` | `#d7d9e6` | `#d7d9e6` | the quieter subline on the ink closing band |

The fixed marks (`--clay`, `--gold`, `--graph-edge`, the text on the ink band) are
one value in both themes; every surface and text token restates itself in dark.
**A surface and its text partner (`--sand` with `--olive`, `--bubble` with
`--on-bubble`) change together — never one of the pair alone.** The chart, event
art and code syntax tokens, and every non-colour family, are listed in
[`tokens.md`](tokens.md).

### Event art tokens

The event picture drawn in HTML (`public/_event_art.html`, the home event tiles)
takes its palette from `--art-<kind>-{ground,shape,pill,pill-ink,accent}` for the
four kinds (webinar, podcast, workshop, conference), plus `--art-line` (portrait
ring, pill outline) and `--art-shadow` (their offset shadow). Light values are
banner-generator `dtc-event-speaker`'s own, so the art matches the PNG. Dark
restates every one: a single ground a step lifted from `--card` (`#31364a`) so art
and tile read as one surface, a muted but clearly hued blob per kind (gold, not
brown, for podcasts), light pills under `#1e2136` text, date accents ≥ 4.5:1 on the
ground, the ring in the light ink and the shadow near-black.

It is the one picture of an event or a podcast episode on the site: the home
event tiles and the event page draw its top (`event=`), and passing `title=`
draws the whole square tile with the title at the bottom left (`.event-art-tile`),
the thumbnail of the `/events` timeline card and the podcast episode card. An
episode has no event record, so it passes `kind`, `pill` and `people` instead.
No card reads a stored picture; the PNG (`content.speaker_pictures`) is only for
off-site surfaces such as `og:image`.

Errors are carried by their words; colour is reinforcement. The error summary
reads as `--olive` inside its `--sand` surface (≈5.5:1 in both themes). A field's
own error (`.a11y-error`) uses `--danger-text`, the dakit danger status text, so it
never reads like the neutral hint (`.a11y-help`, `--body-text`) beside it
(designer review 620a9e02). `--danger-text` is for validation text only, never
decoration or borders.

Theme: a signed-out visitor's stored choice (`localStorage['darkMode']`) wins.
With no stored choice the OS `prefers-color-scheme` decides from the first frame
(the head boot mark, the body bootstrap and the toggle all read the same rule).
A signed-in member's theme is their account setting, rendered server-side.

## Typefaces and type scale

The faces are system stacks with one self-hosted variable face. **Do not add
`@font-face` rules and do not ship font binaries** — the two exceptions are the
Quicksand face itself and its **metric-matched fallback**, `"Quicksand Fallback"`:
two `local()` faces over Arial / Liberation Sans / Arimo (regular and bold) with
`size-adjust` 106.4% / 102% and Quicksand's ascent/descent (1000/250), limited by
`unicode-range` to exactly the Quicksand cut's character map. It stands in until
the woff2 arrives, so the swap
redraws letters without moving them: the article heading's 0.096 layout shift on a
throttled phone is gone. A glyph the cut lacks (an arrow, a non-Latin script)
still falls through to the system faces, as before.

| Token | Stack | Used for |
| --- | --- | --- |
| `--font-sans` | `"Quicksand", "Quicksand Fallback", ui-rounded, "Segoe UI", system-ui, …` | the whole interface, metadata included: labels, status pills, dates, times, counts, countdowns. Quicksand (variable, 300–700) is self-hosted at `core/static/core/fonts/quicksand-latin-var.woff2` and loaded by the partial |
| `--font-code` | `ui-monospace, "SF Mono", "Cascadia Mono", Menlo, Consolas, …` | **code only**: `pre`/`code` inside a rendered body (`.prose`) and the Studio's JSON/token block (`.admin-code`) |

**No monospace or fake-mono labels in the interface** (owner decisions 2026-12-06
and 2026-12-10). The site used to set machine-flavoured metadata — status pills,
spec labels, timestamps, due dates, countdowns, table headers, the events date
rail — in a monospace face, and later in tiny tracked-out ALL CAPS (`0.66rem`,
`letter-spacing: 0.1em`, `text-transform: uppercase`), which still read visually
like a fixed-width technical font. Both monospace fonts and fake-mono tracked
all-caps labels are banned in UI chrome outside genuine code blocks (and
certificate preview art `.certificate-preview-sheet`). Labels use normal,
readable `--font-sans` (`0.78rem`–`0.85rem`, weight `600`–`700`, normal
`letter-spacing`, natural case). Where metadata carries numbers or times it adds
`font-variant-numeric: tabular-nums`. Quicksand ships no tabular figures, so that
only takes effect in the fallback faces: number columns align by `text-align: end`,
never by switching face. `--font-code` is for code and nothing else; never reach
for it to make a number, id or label look technical. Enforced by
`core/tests/test_no_monospace_ui.py` and `core/tests/test_css_guardrails.py`,
which allow the code font only on genuine code selectors, reject the retired
`--font-mono` token, and ban `text-transform: uppercase` / wide-tracked fake-mono
labels in UI chrome.

The original mockups were set in different faces, so rendered type is close to them
but will never match exactly. **That is not a bug, and the scale must not be tuned
chasing a pixel match.**

The scale (16px root; computed size at 1440px in brackets):

| Level | Token | Rule | Notes |
| --- | --- | --- | --- |
| Page h1 | `--text-h1` | `clamp(2.1rem, 4.9vw, 3.4rem)` [54.4px] | hero/index titles; `--tracking-display` |
| Detail h1 | `--text-h1-detail` | `clamp(1.9rem, 4.2vw, 2.75rem)` | article, event and episode titles |
| Compact title | `--text-title` | `clamp(1.7rem, 3.4vw, 2.5rem)` | account, dashboard and entrance titles |
| Band h2 | `--text-h2` | `clamp(1.4rem, 3vw, 1.87rem)` [29.9px] | `.band-head h2` |
| Section h3 | `--text-h3` | `clamp(1.15rem, 2.4vw, 1.55rem)` | sub-headings of a band |
| Card h3 | `--text-lg` / `--text-xl` | `1.05rem` / `1.1rem` | card titles |
| Stat number | `--text-3xl` | `1.6rem` | `.stat-tile strong` |
| Body | `--text-base` | `1rem / 1.6`, weight 500 | the base (`--leading-body`, `--weight-body`) |
| Lede | `--text-lede` | `clamp(0.95rem, 1.5vw, 1.05rem)` | hero/lede paragraphs |
| Prose h2 / h3 | `--text-2xl` / `--text-xl` | `1.35rem` / `1.1rem` | headings inside `.prose` |
| Prose h4 | `--text-lg` | `1.05rem` | deeper source headings |
| Prose h5 / h6 | `--text-md` | `0.95rem` today, natural case, bold | the deepest source headings; never uppercase |
| Reading body | `--text-lg` | `1.05rem / 1.75` | `.prose-reading` — a page read end to end (`--leading-reading`) |
| Prose lede | `--text-lede-lg` | `clamp(1.05rem, 2vw, 1.2rem)` | `.prose-lede`, the standfirst |
| Meta | `--text-sm` / `--text-md` | `0.85rem` / `0.92rem` | sublines, notes, fineprint |
| Chip | `--text-xs` | `0.8rem` | natural case, normal letter spacing |
| Status pill | `--text-xs` | `0.78rem` today, weight 700 | natural case, normal letter spacing |

The Token column is the step each level belongs to. The type tokens were added on
2026-12-17 (design token audit); pages still write most sizes as literals, and where
a literal is a hair off its step ("today") the migration snaps it to the token. New
CSS uses the token. All steps, with the weight, line-height and letter-spacing
tokens: [`tokens.md`](tokens.md).

Headings are bold, `letter-spacing: -0.015em` (`--tracking-heading`),
`line-height 1.12` (`--leading-heading`; tighter at the biggest sizes). The sheets
still write `font-weight: 800` in places: Quicksand is a 300–700 face and 800 renders
exactly as 700 (measured in Chromium: identical advance widths and pixels), so
`--weight-bold` (`700`) is the heaviest step and 800 is not a separate weight. The
prose rows apply **only inside `.prose`**. A body's own headings stay below the band
`h2`, so a section of prose never competes with the heading of the band it sits in.

## Spacing

Every margin, padding and gap in page and partial CSS is a token from one scale,
defined once in `core/static/core/css/design-system.css` `:root`. Spacing has no theme,
so dark mode redefines nothing.

### The scale

| Token | Value |
| --- | --- |
| `--space-1` | `0.25rem` |
| `--space-2` | `0.5rem` |
| `--space-3` | `0.75rem` |
| `--space-4` | `1rem` |
| `--space-5` | `1.5rem` |
| `--space-6` | `2rem` |
| `--space-7` | `3rem` |
| `--space-8` | `4rem` |

### The roles

Reach for a role first. A role names *why* two things are apart, so the same
relationship gets the same distance on every page. A bare scale step is for
component internals no role names (a pill's padding, a table cell, a form row).

| Role | Value | Where it applies | Examples |
| --- | --- | --- | --- |
| `--space-inline` | `--space-2` | icon ↔ label, a row of chips or pills | `.past-supporters`, chip rows |
| `--space-tight` | `--space-2` | a heading ↔ its own subline; label ↔ value | `.band-head p`, `.band-head` row gap, `.card` gap (title ↔ text) |
| `--space-eyebrow` | `--space-3` | a page header's status pill or breadcrumb trail ↔ its `h1` — one value on every page header | `.*-hero h1`, `.person-identity h1`, `.article-hero .breadcrumbs`, `.course-hero .breadcrumbs` (the event page sets its trail flush on the title: `.event-title-head`) |
| `--space-stack` | `--space-4` | paragraph ↔ paragraph; `h1` ↔ hero lede; blocks inside a card | `.prose > * + *`, `.*-lede` |
| `--space-head` | `--space-5` | a heading block ↔ the content it introduces (including an FAQ block under its heading); hero lede ↔ hero actions | `.band-head`, `.article-faq`, `.sponsor-section-heading`, `.module-section-heading`, `.admin-head`, `.*-hero-actions` |
| `--space-grid` | `--space-5` | between cards in a grid, list or scroller of cards | `.card-grid`, `.catalog-scroller`, `.stories-scroller`, `.events-scroller`, `.featured-supporters`, `.episode-navigation` |
| `--space-card` | `--space-5` | card and panel padding | `.card`, `.catalog-card`, `.faq-panel` (block padding less the rows' own `--space-3`) |
| `--space-section` | `--space-7` | between sections inside one band | `.band-head-secondary`, `.family-chapter`, `.member-home-section + …`, `.docs-chapter`, `.course-certificate`, `.course-closing` |
| `--space-band` | `2.5rem`, `--space-7` at ≥62rem | a band's `padding-block` (and the page header, which is a band) | `.band`, full-bleed breakouts that act as bands (`.zoomcamp-steps`, `.courses-faq`) |

Two shapes recur and have one answer each:

- **Section seams.** A section divided from the previous one by a rule takes
  `margin-top: var(--space-section)` *and* `padding-top: var(--space-section)` —
  the section distance on each side of the rule. A section without a rule takes
  only the margin (`.band-head-secondary`).
- **Cancelling a band's padding.** An element that must run flush to its band's
  edge (an ink closing strip, a full-bleed last section) pulls itself out with
  `calc(var(--space-band) * -1)`, never with a copied literal, so it follows the
  band at every width.
- **Card internal spacing** (owner decision 2026-12-10). Inside any vertical
  card, text blocks (title, status, metadata, summary) stack cleanly from the
  top with a consistent flex/grid `gap` (`--space-tight` or `--space-3`). Never
  stretch gaps between text blocks with vertical `justify-content: space-between`
  or multi-line `min-height` boxes (`2.5em`, `2lh`, `calc(2 * 1.22em)`), which
  leave uneven empty gaps on shorter sibling cards. Only the bottom action or
  footer pins to the bottom (`margin-top: auto` or `align-self: end`). Enforced
  by `core/tests/test_css_guardrails.py::test_cards_stack_with_consistent_spacing_across_the_site`.

Prose is a typographic context, not a stack of sections: inside `.prose` a heading
sits `--space-6` (`h2`) or `--space-5` (`h3`–`h6`) below the block before it and
`--space-3` above the block it heads, and blocks are `--space-stack` apart.

### Rules

1. Every `margin*`, `padding*`, `gap`, `row-gap`, `column-gap` and `inset*` value in
   page and partial CSS is `0`, `auto`, a `--space-*` token, or an expression of
   tokens (`calc(var(--space-2) * -1)`, `clamp(var(--space-5), 4vw, var(--space-7))`).
2. Heading → content is always `--space-head`. Do not put a margin on a section `h2`
   to space it from its content; wrap it in `.band-head` and let the head carry it.
   Do not add a `margin-top` to the first block after a `.band-head`.
3. Sections inside one band are always `--space-section` apart.
4. A grid's column formula uses the same token as its gap
   (`calc((100% - 3 * var(--space-grid)) / 4)`), so the two cannot drift.
5. Off-scale literals are allowed only for hairline optical nudges of at most
   `0.15rem` / `2px`, and for reviewed optical alignments listed with a reason in
   the test's `ALLOWED` table (the wordmark's `0.28rem` lift). Component sizes —
   `min-height`, `width`, the 2.75rem target height, `font-size`,
   `scroll-margin-top` — are not spacing and are not scanned.
6. HTML email templates keep literal pixels: mail clients do not support custom
   properties.

### Enforcement

`core/tests/test_design_spacing_tokens.py` scans every template under
`templates/` and `*/templates/` (CSS comments stripped) and fails on any raw
`rem`/`px` literal in a spacing declaration outside the hairline limit and its
`ALLOWED` table. It also pins the scale values, the role names, and the structural
rules (`.band`, `.band-head`, `.band-head-secondary`, `.card-grid`) to their roles.
Adding an `ALLOWED` row is a design decision with a written reason, not a way to
silence the test.

## Shell, measure

- **Shell**: `.shell` centres content at `--shell` = `76rem`, `padding-inline:
  var(--shell-gutter)` (`var(--space-4)`, `var(--space-5)` at ≥40rem). The box
  inside that padding is `--shell-content` (`76rem` less two gutters, `73rem` on
  a desktop): the homepage's column, and the footer's.
- **Home shell = maximum content width; pages may be narrower, never wider.** No
  content on any page -- a breakout section, a wide table or chart, the inner
  column of a full-bleed band -- may start left of, or end right of, the home
  shell's content box. Full-bleed band *backgrounds* may run to the viewport
  edge; what sits on them is capped at `--shell-content` with
  `--shell-gutter` as the band's inline padding. `.shell-breakout` and the
  wide-table breakout are bounded by it, so a page cannot widen past it by
  using them. Enforced in a browser by
  `playwright_tests/test_shell_width_guard.py`, which measures every visible
  content box in `<main>` of every public page type at 1440, 900, 705 and
  390px against the footer's content box.
- **Measure**: `--measure` = `38rem`, about 70 characters. `.prose-reading` and
  `.prose-lede` are held to it. Ordinary pages use `--content-width` = `56rem`
  (the course platform's `.app-content-shell` width) through `.content-shell`
  rather than choosing a local max width; prose inside the column stays at the
  measure.
- **Reading measure vs card-list measure.** Reading text — an article body, a wiki
  topic's title, summary and body, an episode's hero and overview — holds the
  reading column, `--reading-width` (`44rem` shell, 656px of text at a desktop
  width): the blog article's measure, which the owner judged the better read.
  A list of cards under that text — the episode timeline ("Related episodes",
  "Podcast episodes about …"), topic cards, event/article/book cards — may take
  the wider card-list column, `--content-width` (`56rem` shell, 848px), so a
  card's platform links and tags fit on one line. Both columns are centred on
  the same axis, the way the homepage aligns its wide and narrow blocks. A card
  list in its own band uses `.content-shell`; one inside a reading column adds
  `.shell-breakout.shell-breakout-cards`. Enforced in a browser by
  `playwright_tests/test_shell_width_guard.py::test_reading_text_and_card_lists_hold_their_measures`.
- **Index and hub pages hold the content column too.** `/docs/`, `/wiki` (and its
  search and special pages), `/blog`, `/podcast`, `/events`, `/books`, `/people`,
  `/sponsors` and `/slack` all sit at `--content-width`, so their titles share one
  left edge with each other and with the docs and wiki pages a reader clicks into. A
  hub does not break its hero or card grids out to the full shell; a card grid picks
  a column count that fills its rows, or lets its last row stretch. Only the
  homepage and the `/courses` landing use the full `--shell`.
- **Index titles use `.page-title`** (the "Page h1" size above). Pages put the class
  on their `h1`; they do not restate the size in page CSS.
- **`.hero-split` / `.hero-art`** — an index hero with a drawing: the copy column and
  a fixed `15rem` picture column at the content column's right edge, so there is no
  dead band between words and picture. The drawing drops below `48rem`. The picture
  is a light/dark pair through `core/_hero_illustration.html` (`art=` names
  `core/illustrations/<art>.webp` and `<art>-dark.webp`).
- **Borders, radius and shadows** are the border system below — tokens, never raw
  values.

## Filling the box

Owner rule, 2026-12-09: content fills the box it sits in. A panel, card or band
column with its words bunched on one side and a third of it empty reads as broken,
at every width and most of all on a wide monitor. The fixes are primitives, not
per-page widths:

- **A picture + words panel uses `.media-split`** (`.media-split-art`,
  `.media-split-copy`). The picture takes a fixed track (`--media-split-art`,
  `22rem`) and the words take the rest. Nothing inside the copy holds a measure of
  its own: the track *is* the measure. A paragraph capped at `42ch` inside a wider
  track is what left the right third of the courses page's "Learn by building"
  panel empty. Below `62rem` the picture stacks above the words.
- **Two-track slabs never leave a track empty.** The featured slab without its
  "What you'll build" panel shows the course's own drawing (`.featured-art`) in the
  second track instead of stretching a short story across the whole slab.
- **A lone action is not a card.** A full-width frame around one button (the
  course page's roadmap-tracker download) is dropped; the action sits under the
  section head, hugging its words. A framed list of short rows (an episode's
  "Links mentioned") hugs its widest row with `width: fit-content` and caps at
  the column.
- **A measure-limited block in a wider column is centred on it, or the column
  shrinks to the block.** Never a narrow block on the left of a wide column with
  the right side empty (the old left-aligned FAQ).
- **Neighbouring sections share the page's column.** A closing stripe (the Academy
  stripe above the footer) takes the column of the page above it:
  `content-shell` on course pages, the full shell only on `/courses`, whose
  chapters compose on it. A page whose chapters break out to the shell breaks its
  hero out too (`/about`), so title and chapters share one left edge.
- **Nothing sits below the site footer.** A page shorter than the window grows its
  `main` (the body is a full-height flex column), and the room kept for the
  undecided consent banner is the footer's own bottom padding, not body padding that
  left a bare 367px band under the footer on every page (2026-12-10).
- **Nothing scrolls sideways unless it is a scroller by design** (code blocks, snap
  carousels). A table that needs a scrollbar at a desktop width is too wide for
  its column; fix the column, not the scrollbar.
- **Accepted by design:** a page header's title and lede on the column's left edge
  (the lede holds the reading measure under the title), the reading column
  narrower than the card-list column on the same axis, and equal-height cards in a
  row whose texts differ in length.

Enforced in a browser by `playwright_tests/test_layout_fill_guard.py`: at 1440 and
1920px it fails when a drawn box, a band's content column or a split's words track
leaves more than 25% (and more than 160px) of its width empty on one side, or when
any element other than a code block or snap carousel scrolls sideways. The probe is
`playwright_tests/layout_fill_probe.js`; mark a box whose emptiness is the design
(a map, a canvas) `data-layout-fill="ignore"`, and an intended scroller
`data-layout-fill="scroller"`, with a comment saying why.

## Borders

One rule decides every edge: **content sits in soft frames; only the primary
things you press are drawn in ink.** A card, panel, popover, image, table or
chart has a 1px `--line-soft` edge and no shadow — the `/events` and `/podcast`
cards are the reference. The 2px ink edge belongs to the primary action and to
the drawn marks that share its hand (numbered discs, toggles); a secondary
action wears the same flat light edge as a soft frame — card fill, 1px
`--line-soft`, like a filter pill (owner 2026-12-16: the heavy offset CTA
shadows are retired and the flat light-edge secondary is the approved secondary
button). Nothing on the site casts a shadow except the popover blur and the
event art's drawn offset. A person's portrait is content: it takes the soft
edge. Dashes mean a seam between parts of a page, nothing else.

Every `border`, `border-*`, `border-radius`, `box-shadow` and `outline` in page and
partial CSS is one of the tokens below, defined once on `:root, body` in
`core/static/core/css/design-system.css`. `core/tests/test_design_border_tokens.py`
fails on a raw width, radius or shadow anywhere else; the few shapes drawn out of
borders (a chevron, a tick, a chart key) are reviewed rows in that test.
`border-color` stays free for states (hover, invalid, active).

### Tokens

| Token | Value | Role |
| --- | --- | --- |
| `--border-soft` | `1px solid var(--line-soft)` | every card, panel, popover, media frame, chip, person portrait |
| `--border-strong` | `2px solid var(--line)` | buttons, CTAs, pill controls, toggles, progress tracks, numbered discs |
| `--border-field` | `1px solid var(--field-edge)` | text inputs, selects, textareas (`--field-edge` is ink at 52% on the card, full `--line` in dark) |
| `--border-quiet` | `1.5px dashed var(--line-soft)` | a placeholder or the quietest notice (`.entrance-notice`, empty states) |
| `--rule` | `1px solid var(--line-soft)` | a divider *inside* one block: list rows, table rows, FAQ items, disclosure folds, menu groups, a card's footer |
| `--seam` | `2px dashed var(--line-soft)` | the seam *between* parts of a page: band bottoms, masthead, footer, page sections and chapters, form action rows, `hr` |
| `--radius-sm` | `0.4rem` | status pills, inline `code`, small marks, the focus ring |
| `--radius-control` | `0.6rem` | CTAs, inputs, square buttons, nav links, option tiles, date tiles |
| `--radius-media` | `0.75rem` | images, video frames, tables, charts, code blocks, blockquotes, callouts |
| `--radius-card` | `1rem` | cards, panels, slabs, popovers and menus |
| `--radius-pill` | `999px` | pills, chips, round buttons, portraits (drawn discs use `--drawn-circle*`) |
| `--shadow-popover` | `0 0.75rem 1.75rem var(--shadow-soft)` | the one shadow: the blur under menus, popovers, the consent dialog, sticky save bar |
| `--outline-focus` | `3px solid var(--focus)` | every focus ring (with `outline-offset: 2px`) |

**The event-art shadows are approved artwork (owner decision, 2026-12-17).** The
three hard-offset shadows inside the drawn event cover (`--art-shadow`, in
`core/static/core/css/event-art.css`: the portrait and the kind pill) stay. The
2026-12-16 ban on raised shadows covers controls — buttons, pills, play discs,
cards, anything you press — not the drawing. `--art-shadow` is for that artwork
only; it is never a way to give a control a shadow.

The hard offset `--shadow-cta*` shadows are **retired** (owner 2026-12-16):
no button, pill, play disc or consent choice carries a shadow, at rest or on
hover. A control separates by fill and edge, never by a cast shadow; adding
the old tokens back is a regression, and `core/tests/test_design_border_tokens.py`
fails on the class of the name alone.

### Roles

| Role | Border | Radius | Shadow | Used by |
| --- | --- | --- | --- | --- |
| Card (static or link) | `--border-soft` | `--radius-card` | none | `.card`, `.event-item`, `.home-event`, `.stat-tile`, `.topic`, `.graph-frame`, `.newsletter-card`, `.featured`, `.panel-outlined`, `.featured-supporter`, `.course-specs`, `.lesson-list`, `.family-syllabus-list`, `.project-section`, `.event-register` |
| Interactive card hover | border tints to `--indigo-soft`, lift 2px, `→` cue | — | none | `.interactive-card.interactive-lift` |
| Popover / menu / dialog | `--border-soft` | `--radius-card` | `--shadow-popover` | nav menus, mobile nav, `.analytics-preferences`, country combobox, `.flag-dialog`, `.save-bar` |
| Media frame | `--border-soft` | `--radius-media` | none | `.prose img`, `.prose-chart-card`, `.prose-scroll` (tables), `.prose pre`, `.player-frame`, `.unit-video`, `.book-cover`, event media, instructor photos |
| In-content block | `--border-soft` (or `--border-quiet`) | `--radius-media` | none | `.callout`, `.prose blockquote`, `.cb-alert`, `.book-replies`, empty states |
| Input | `--border-field` | `--radius-control` | none | `.field-input`, `.form-control`, `.cb-field`, entrance and event-register fields; read-only values use `--border-soft` |
| Search field | `--border-strong` | `--radius-control` | none | `.search-row` (`core/_search_row.html`): the field takes its Search button's ink edge, radius and 3.25rem height so the pair reads as one control; focus is `--outline-focus`. Every search box is this partial. `.copy-field` is the same pairing joined edge to edge with Copy and takes its button's edge — soft with the flat light-edge secondary, ink when the joined button is the primary (the newsletter signup is the shared signup form, see Forms) |
| Button / CTA | primary: `--border-strong`; secondary/subtle: `--border-soft` | `--radius-control` or `--radius-pill` | none | `.cta` (primary green + ink edge, secondary the flat light-edge look), `.signup-button`, `.pill-button`, `.cohort-tab`, nav toggles |
| Filter pill / page number | `--border-soft`; the current one is filled `--ink` | `--radius-pill` (page numbers `--drawn-circle*`) | none; hover tints the edge to `--indigo-soft` | `.filter-pill` rows: podcast seasons, `/events` Upcoming/Past, course filters, and `.pagination` numbers. A choice among soft things, not a call to action |
| Carousel arrow | `--border-soft` | `--radius-pill` | none; hover tints the edge to `--indigo-soft` like a soft card | `.scroller-button`: it pages through soft cards, so it wears their edge, not the CTA's ink. Ink chevron, 2.75rem (44px) disc, shared focus ring. Every carousel puts its arrows at the top right of the band head |
| Chip / status pill | `--border-soft` | `--radius-pill` / `--radius-sm` | none | `.chip`, `.status-pill`, `.cb-badge`, past-supporter names, inline `code`; state variants change only `border-color` |
| Drawn mark | `--border-strong` | `--drawn-circle*` / `--radius-pill` | none | `.step-number`, `.module-number`, `.promise-mark`, `.play-disc`, `.progress` |
| Portrait | `--border-soft` | `--radius-pill` | none | every person's face: `.avatar`, `.person-chip-portrait` (and its initials disc), `.person-portrait`, `.article-portrait`, `.academy-person img`. A light ring that still separates a pale photo from the card; the 2px ink ring read as too heavy (owner feedback 2026-11-26) |
| Rule (inside a block) | `--rule` | — | — | `.row-list` rows, table rows, `.faq-list-item`, `.faq-fold`, menu groups, chapter rows |
| Seam (between page parts) | `--seam` | — | — | `.band`, `.masthead`, `.site-footer`, `.spec-strip`, page sections and chapters, `.cmp-form-actions`, `.prose hr` |
| Focus | `--outline-focus` | — | — | every `:focus-visible`, including whole-card focus |

What this rules out: an ink-bordered card or panel, a shadow on anything except
the popover blur and the drawn event-art offset, a solid ink rule between page
sections, a dashed divider inside a
card, a radius that is not one of the five steps.

### No accent left-borders

The system never marks a block with a single-side rail — no `border-inline-start`, no
`border-left`, no shorthand equivalent, however quiet the colour.

A block that has to stand apart takes **a surface and a full border**
(`background: var(--card)` with `var(--border-soft)`, the tint carrying the
tone — `--sand` for attention, `--border-quiet` for the quietest notice) or the
system's **dashed rule** above it.

A border that **separates siblings** (the dashed rule between spec cells), a table
cell rule, an input outline, or a shape drawn out of borders is not an accent rail
and is allowed. The difference is whether the border marks one block or divides two.

Enforced by `core/tests/test_design_accent_borders.py`, which fails on any new
`border-left` / `border-inline-start` that is not a removal or a reviewed structural
row in that test's table.

## The band system

A page is a stack of full-width `section.band` elements, each with a `.shell` inside.

| Class | Background | When |
| --- | --- | --- |
| `band-cream` | `--cream` | the hero — the first band on a page, and only that |
| `band-lavender` | `--lavender` | the content ground — every band after the hero |
| `band-mint` | `--mint` | an events *section* inside a page about several things |
| `band-ink` | `--ink` | the closing call-to-action band only |

Every band ends with the dashed separator (`border-bottom: 2px dashed
var(--line-soft)`); `band-ink` has none because it closes the page. **Do not invent
new band colours.**

**The hero keeps cream. Everything after it is lavender.**

- The **first band is the hero**: masthead-adjacent, breadcrumb, `h1`, byline. It
  takes the warm paper. Recolouring the ground directly under the shared masthead
  makes a page look like it belongs to a different site.
- **Every band after the hero is lavender.** A reader moving from `/events` to
  `/blog` to a person profile should meet the same ground under the same kind of
  content.
- **The warm band marks where the page starts; it is not the page.** Everything below
  the seam is content, and content is cool. Above it: the masthead, breadcrumb, title
  block and dateline, plus the actions and facts belonging to the title block (an
  event's links, a course's spec strip, an index's filter pills). A page whose
  heading block is shaped differently puts the seam somewhere else, not nowhere.
- **Consecutive lavender bands are expected.** What separates two sections is the
  heading and the space, not the colour — give every band after the hero a real
  `.band-head`.

Enforced by `content/tests/test_band_grounds.py`, which reads the band sequence out
of every public page template and pins where each page's body sits.

**`--page` follows the cool ground.** `--page` draws the strip below the last band.
A page whose last band is lavender sets, in its own style block:

```css
:root {
  --page: var(--lavender);
}
```

or that strip snaps back to cream between the lavender it continues and the cream
footer. The dark theme keeps its own `--page` from the partial, so the override names
the light token only.

**Mint** marks an events *section* inside a page that is about several things — it
says "this part is events" only where the rest of the page is not. On a page that is
*itself* about an event, or about one kind of work among four, mint says nothing the
heading did not and breaks the content ground. `--mint` remains correct as a *panel*
(`.panel-mint`) and a *pill* (`.status-pill-mint`) on any ground.

**The homepage is the exception.** `templates/core/home.html` alternates cream,
lavender, mint and ink deliberately — it is a magazine cover, not a content page, and
the alternation is the drawing. `test_the_homepage_keeps_its_own_alternation` holds
the cream hero, the closing ink band and the fact that it uses more than two grounds.

**A page that implements a designer comp may close on the comp's own band.** The
family landing's mock closes on a full-bleed green band, and the comp palette is
available to such a closing through page-local tokens — but the band system has
no green ground, so the course family landing closes on the sanctioned mint
panel on the lavender ground instead: the action line at display size, the
strongest honest actions beside it, the page's last word before the shell takes
over. The catalogue draws the comp green on controls only. A comp band never
recolours the hero or the shared content ground, and a page with no comp behind
it does not get one. An *interior* beat of the same comp follows the same rule:
the family landing sets its mock's graduate-stories chapter on the comp's
full-bleed ink ground — the mock draws that chapter on ink — from the page-local
`--band-ink` tokens through the `.shell-breakout` mechanism, with the section's
own card tokens re-declared so no text pair sits on a colour that flips with the
theme.

**Outside the rule for now**: the course platform's task surfaces (homework,
submissions, statistics, the leaderboard family, enrolment, registration,
wrapped) and Studio. The dashboard no longer belongs on this list: it read as a
landing page at the full 76rem shell, so it now sits at the same narrow
`.content-shell` default as its sibling task surfaces instead of overriding it.

**Contrast when a band changes ground.** `--cream`, `--lavender` and `--mint` all
flip with the theme, so a band that reads in light must be checked in dark. Muted
text clears AA on every ground in both themes, but check any muted text you move onto
a new ground rather than assuming.

## Component inventory

Markup shapes below are the contract; the CSS lives in the partial. **Reach for this
inventory before writing CSS.** If a primitive is missing, add it to the partial and
to this document — do not fork it locally.

### Structure and heads

- **`.shell`** — the centred content column; direct child of every band.
- **`.landing-hero`** (on the header band) + `.landing-hero-inner`, `.landing-lede`,
  `.landing-hero-actions`, `.landing-hero-art` — the pitch hero of /newsletter,
  /about and /slack: copy beside an 18–20rem square drawing, the page h1 set
  balanced at `19ch`, the lede at the measure. The sibling of the index hero's
  `.hero-split`. Each page decides only what its drawing does on a phone.
- **`.page-chapter`** — a long page's chapters: `.page-chapter + .page-chapter` puts a
  `--seam` and the section space above every chapter after the first
  (/newsletter, /slack, /sponsors).
- **`.band-head`** — a band's heading block: a `div` holding `h2` plus an optional
  subline `p`, stacked. It never holds a link — a
  section's link is its `.band-more` (see **Section links**).
  `.band-head-secondary` adds `--space-section` above a second head inside one band;
  the head itself sits `--space-head` above its content.

  ```html
  <div class="band-head">
    <div>
      <h2 id="…">Heading</h2>
      <p>Subline.</p>
    </div>
  </div>
  ```

- **`.band-link`** — underlined indigo action link.
- **No eyebrows: never place a small label above a heading.** No kicker, section
  label, category word, count or context line (mono, uppercase, letter-spaced or
  not) sits above an `h1`, `h2` or `h3` — on a page head, a band head, a card or a
  list row, with no exceptions. A fact that matters (a count, a role, a cohort, a
  season/episode) goes in the lede or in the quiet `.mono-note` line under the
  title; a fact the breadcrumb or heading already carries is dropped. Still fine:
  a date rail beside a row, an event's date line, a breadcrumb trail, a step
  number, a label inside a spec row or table, and a stat label under its number.
- **`.breadcrumbs`** — the trail on every page below a hub, and its one way back to
  the list it came from. The blog article's trail is the reference every page
  matches: underlined `--muted` links at `0.78rem` that turn indigo on hover, one
  line of text that ends in an ellipsis rather than wrapping, and never a button. The `/` separator is CSS-drawn with empty alternative text
  (`content: "/" / ""`) so it is never announced. Links keep a `2rem` minimum
  target height. The trail starts on the left edge of the
  column the page's content sits in — on a two-column detail page (an event) that
  is the left edge of the main column it heads, not the shell's edge. Markup contract: a `nav`
  with an accessible name holding an `ol`, one `li` per level, every ancestor a link,
  and — where a page's own crumb is drawn at all — the current page on
  `li[aria-current="page"]` as plain text, never a link.

  Build the trail with the shared `{% breadcrumbs %}` tag rather than hand-writing
  list items; an empty level is skipped.

  Use it on every page below an index: articles ("Blog"), books ("Books"), wiki
  topics ("Wiki"), events ("Events"), podcast episodes ("Podcast / Season 25"),
  people ("People"), course and academy pages. No page draws an ad-hoc "← all …" link
  instead. **Index pages and the homepage do not carry one** —
  the masthead already marks them with `aria-current="page"`. A page offers one way
  back, not two: a page with a back-link does not also carry a trail, and a page
  whose parent index does not exist carries neither.

  The rule, everywhere:

  - **The full path, stopping at the parent.** A deeper page names every level
    from its hub down to its parent, and the `h1` directly below says the page's
    own name — a last crumb repeating the heading is the same words twice. A
    lesson reads "Courses / LLM Zoomcamp / 2026 / Module 2" over the lesson's
    `h1`; a cohort reads "Courses / AI Dev Tools Zoomcamp" over the cohort's;
    Studio enrollments read "Studio / Courses / ML Zoomcamp". The trail never
    ends with a dangling "/": the separator only follows a crumb with another
    after it.
  - **The JSON-LD keeps the page.** The published `BreadcrumbList` still ends
    with the page itself, because search engines read it as the path to that
    page. The visible trail and the JSON-LD differ by that last level by design;
    both come from the same `core.breadcrumbs.Trail`.
  - **Exception: a last crumb the `h1` does not say.** When the page's own
    crumb adds something the heading lacks — "Courses / AI Dev Tools Zoomcamp /
    Registration" over a heading that names the course, "Wiki / Graph" over a
    heading that says "Wiki" — the call asks for it with `current="…"` (or
    `show_current=True` on a `Trail`). Each such call is listed, with its
    reason, in `core/tests/test_breadcrumb_rule.py`.
  - **One placement.** The trail is the first row of the page header, on the left
    edge of the column the `h1` sits in, pulled `--space-3` into the band's top
    padding with `--space-eyebrow` down to the heading — the
    `.article-hero .breadcrumbs` rule. A page header restates those two values for
    its own hero class rather than inventing a third.
  - **No up-links beside it.** "← all …", "← Back to …" and "Back to …" links and
    buttons that only lead up the hierarchy are removed; the trail already holds
    that level. Not up-links, and kept: previous/next lesson or unit buttons
    (sequence navigation, including the first lesson's step back to its module
    overview), an in-page "Back to contents ↑" anchor, a form's Cancel, and a
    transactional page's way back to the form it came from.
  - **Studio** pages below the Studio home carry "Studio / …"; the Studio home
    does not.
  - **No trail on entrances.** Sign in, sign up, password reset, email
    confirmation, the registration and Slack-application status pages, and the
    live event Q&A screens are steps of a flow reached from a link or a
    message, not places under a hub, so they carry none.

  `core/tests/test_breadcrumb_rule.py` lists which templates must call the tag and
  which must not, fails on an ad-hoc up-link anywhere under `templates/`, and
  fails on any call that draws the page's own crumb without being a listed
  exception.

### Cards and chips

- **The card surface** (`--card`, `--border-soft`, `--radius-card`) is written once
  for `.card`, `.stat-tile`, `.event-item`, `.featured`, `.topic`,
  `.newsletter-card` and the analytics dialog; each keeps its own layout. A new
  soft surface joins that selector list instead of restating the three lines.
- **`.card`** — white slab, `--border-soft`, `--radius-card`, no shadow, column flex
  with `gap: var(--space-tight)` and `padding: var(--space-card)`. `margin-top: auto` on a child pins it to the card foot.
- **`.card-grid`** + **`.card-grid-2` / `.card-grid-3`** — the band's card columns:
  one column on a phone, two from the tablet tier (`36rem`; a lone odd card
  spans the last row), and `.card-grid-3` three from `62rem`. A grid of stage
  cards keeps three from `48rem` and lays the cards on their side below it.
- **`.interactive-card.interactive-lift`** — the whole-card link treatment. Hover and
  keyboard focus lift the surface 2px and reveal a fixed bottom-right `→` by opacity
  only. The arrow never travels or bounces; reduced-motion removes the lift while
  preserving the keyboard cue.
- **Stage card** (`.stage-card`, numbered `.step-number` badge) — one numbered stage on
  a plain `.card`: badge, illustration, heading, short description. It is a real shared
  include, `templates/core/_stage_card.html`, not just shared CSS — the homepage's
  "climb" section and a course family landing's "journey" section both render it, so
  the two cards cannot drift apart the way their hand-copied badge sizes once did.

  ```html
  {% include "core/_stage_card.html" with step_index=1 heading="…" description="…" illustration_template="core/_home_illustration.html" illustration_variant="stuck" %}
  ```

  `step_index` (1/2/3) picks the badge digit and its `.step-number-2` /
  `.step-number-3` fill. `illustration_template` is the artwork include rendered
  inside, with `illustration_variant` / `illustration_loading` passed through to it.
  Both the homepage and the course family landing draw the plain grid-flow card
  (illustration first, the badge grouped with the heading). The older `on_rail` shape
  (badge astride the corner, a dashed rail behind the row) is no longer used by any
  page.
- **Founder story** (`.founder-story`) — the member-story card carrying the
  community's own beginning: two labelled excerpts ("How it started", "Why it's free")
  that read in sequence rather than side by side, then the founder row. A real shared
  include, `templates/core/_founder_story.html`, so the About page (`/about`) and the
  homepage's About band cannot drift apart. Its companion,
  `templates/core/_community_stats.html`, draws the community's survey figures as
  `.stat-tiles`. Both hold no copy and no number of their own: they render one
  published editorial record (`content.tour_content`), and draw nothing without one.

  ```html
  {% include "core/_community_stats.html" with tour_content=tour_content tiles_variant="stat-tiles-row" only %}
  {% include "core/_founder_story.html" with tour_content=tour_content founder=founder only %}
  ```

  `tiles_variant` is optional: the About page passes `stat-tiles-row` (four figures in
  one row); the homepage leaves it out. `quote_only=True` draws the founder card with
  just the "why it's free" quote and the founder row, no mono labels: the homepage's
  About band tells "how it started" as plain prose in its story column and sets this
  card beside it as a pull-quote over the figures.
- **`.chip`** — round uppercase mini-pill. Variants: `.chip-plain`, `.chip-green`,
  `.chip-ink`. **`a.chip-link`** is a chip that opens a page (a wiki
  concept): indigo border and text, never underlined -- hover and keyboard
  focus answer with the stronger --indigo-soft tint instead.
- **`.avatar`** — round portrait disc, `2.6rem`, soft `--border-soft` ring (striped when empty).
- **`.person-chip`** — one credited person: a small portrait and their linked name.
  Every surface that names a person draws this.

  ```html
  {% include "public/_person_chip.html" with person=speaker|person_chip %}
  ```

  The chip is an **inline-flex atom**, so it wraps like a word. `.person-chips` is the
  wrapping row; `.person-chips-label` sets the optional "By" / "With".

  There is **one face size for the whole site** (`1.6rem`): a chip is a credit beside
  a title, not a portrait shot. The one exception is `.person-chip-lead` (`3rem`), for
  a block whose subject *is* that person.

  On the homepage every person is this chip with the same link behaviour: the podcast
  guest, the article author (`row_credit_roles` adds the role from their profile), the
  founder quote (its role line links the episode page, `chip_role_url`) and each member
  story (`story|story_chip`, the name linking the member's public post with
  `chip_external`). Inside a card or a quote's `.story-person` row the name is body ink,
  indigo and underlined on hover.

  On a card, pair `.person-chips` with `.card-credit` so the credit is the card's last
  line and pins to the floor of a fixed-height column.

  Three facts can each be missing and each degrades on its own: no portrait draws
  the person's initials in the same disc (`.person-chip-initials`, `aria-hidden`),
  and a portrait that fails to load is swapped for that disc by
  `core/media_fallback.js` (which also removes a card thumbnail that fails, so a
  card never shows a broken picture box); no profile keeps the name as a plain
  `span.person-chip-name`, not a link to nowhere; the portrait always carries `alt=""`
  because the name beside it is already the credit and a screen reader must not hear
  it twice. Give the picture its intrinsic square so the line cannot shift.

### Actions

- **`.cta` (canonical button rule)** — **all new and updated buttons must use the
  canonical button control**: either `{% button ... %}` (from `{% load design_system %}`)
  or `{% include "core/_button.html" with ... only %}`. Both render the exact same
  `templates/core/_button.html` markup (`.cta cta-<variant> interactive-lift`,
  `--radius-control`, no shadow, `min-height: 3.25rem`; the primary adds the
  `--border-strong` ink edge, the secondary the flat light-edge `--border-soft`).
  Four canonical
  variants are allowed: `primary` (green, white text), `secondary` (card surface,
  soft light edge, ink
  text), `subtle` (transparent) and `text` (unstyled running copy: an underlined
  "Skip", a card's "×" dismiss — renders `.cta-text`, never `.cta`, and never adds
  `interactive-lift` itself), plus optional `compact=True` (`.cta-compact`,
  row-sized: `min-height: 2.75rem`). `icon_template` names a template drawn inside
  the control before the label (the social providers' brand marks). Do **not** write raw `<a class="cta...">` or
  `<button class="cta...">` tags, bare `<button type="submit">` / `<input
  type="submit">` controls, inline button styles, rogue variants such as
  `.cta-ink` or `.btn-dark`, or non-interactive status/badge/pill/chip selectors
  with the primary fill (`background: var(--green)` with white text — the live status
  tone is the transparent `--green-text` outline instead) — `{% button %}` rejects
  non-canonical variants and classes at render time, and
  `scripts/ui_deslop_check.py --category buttons` flags raw/rogue
  button markup, submit controls that bypass the include, and
  `non-interactive-primary-fill` restores of the button fill on status labels.
  A CTA inside a Markdown body uses the `{.button}` marker (`{.button-primary}` for the primary
  variant); see `_docs/content-authoring.md`.
- **The pill** — one shape (`--border-strong`, `--radius-pill`, `min-height:
  2.75rem`, weight 700) written once for `.pill-button` (theme toggle, subscribe
  links; optional `.dot` swatch: `.dot-green`, `.dot-bubble`, `.dot-clay`,
  `.dot-gold`), `.signup-button` (the masthead's green sign-up pill),
  `.site-navigation-toggle` and the account menu's summary; each adds only its fill
  or size.
- **Closing stripes** — `.tour-cta` (ink) and `.academy-cta` (lavender) share one
  row shape; text on the ink band uses `--on-ink` / `--on-ink-muted`.
- **`.studio-corner-link`** — the operator's "Open in Studio" pill
  (`templates/core/_studio_corner_link.html`, styles in
  `_studio_corner_link_styles.html`, which `content_page.html` carries). A page fills
  `content_page.html`'s `{% block studio_corner %}` with the include, gated on its own
  operator check (`can_access_course_studio`), so a learner never receives it. From
  80rem it sits in the header band's top-right corner outside the content column;
  below that it takes a short right-aligned row above the breadcrumb. A public page
  never draws an operator link inside its hero or its action row.

#### Section links

A link that leads from a section to the rest of its kind — "see all events →", "all
episodes →", "read the blog →", "all course guides →", "open the guide →" — is the
section's **`.band-more`** line: a `p.band-more` holding one `.band-link`, placed
**under the section's content**, immediately after its last block, on the content's
**left edge**, with the shared spacing above it.

```html
<div class="card-grid card-grid-3">…</div>
<p class="band-more">
  <a class="band-link" href="…">see all events →</a>
</p>
```

It is never in the heading row (`.band-head`) and never right-aligned; pages do not
restyle `.band-more`. Enforced by `core/tests/test_design_section_links.py`.

### State and metadata

- **Status pills** — uppercase state markers, soft-rectangle (`--radius-sm`),
  deliberately distinct from the round `.chip`:

  ```html
  <span class="status-pill status-pill-live">active</span>
  ```

  | Variant | Surface | Use |
  | --- | --- | --- |
  | *(bare)* | cream, soft border | quiet facts: "enrolled · week 9 of 10" |
  | `status-pill-live` | transparent, `--green-text` edge and text | a running cohort, a live event, a passed project, the next deadline |
  | `status-pill-open` | `--lavender-deep`, ink text | registration open, next cohort dates |
  | `status-pill-wait` | `--sand`, olive text | waitlist, finished courses, past events |
  | `status-pill-mint` | `--mint`, `--green-ship` text | podcast kind, season/episode |

  **The words carry the state; colour is reinforcement only.** A status pill is
  information, never a call to action: no variant may reuse the primary button
  fill (`--green` with white text) or the strong button border —
  the live tone is an outline (`transparent` ground, `--green-text` edge and text,
  the `.chip-green` pattern). `scripts/ui_deslop_check.py --category buttons` flags
  any non-interactive status/badge/pill/chip selector that restores the primary fill
  (`non-interactive-primary-fill`).

The `mono-` class names below are historical: they name the metadata voice, not
a typeface, and all of them are set in `--font-sans`. They keep their names so
the hundred-odd templates that use them did not churn; do not read them as
licence to use a monospace face.

- **`.mono-label`** — clean sans-serif metadata label (`0.8125rem`, weight 700,
  natural case, normal letter-spacing; spec rows, table heads, stat labels; never
  above a heading — see **No eyebrows**); variants `.mono-label-green`,
  `.mono-label-indigo`.
- **`.mono-note`** — small muted note (date ranges, submission counts), tabular
  figures where the face has them.
- **`.mono-code`** — an inline literal inside running copy: a Slack channel, a
  commit, an id, a link to copy. Body face, weight 700, ink, at the surrounding
  size, no surface of its own. It overrides the monospace of the `code` element it
  sits on: a name is not code. Real code in a body stays monospace via `.prose code`.
  It is a typographic mark, not a state marker (`.status-pill`) and not a metadata
  line (`.mono-note`).
- **`.ship-line`** — italic bold `--green-ship`; sits directly under a course title
  everywhere a course is sold.
- **`.stat-tiles` / `.stat-tile`** — white tiles in the soft card frame (`--border-soft`, `--radius-card`, no shadow),
  in a 2×2 grid: a number as `strong`, a label as `span`. **`.stat-tiles-row`** is the
  one-row modifier for a strip of 2-4 live facts (the course family landing's outcome
  numbers, the courses index's own facts strip, the About page's survey figures):
  shorter tiles, and the tile count
  itself decides the column count — a lone odd tile spans the full row below 40rem,
  and a fourth tile opens a 4-column row at 40rem instead of wrapping onto its own
  row. These pages share this one component rather than each inventing a grid.
- **Progress bar** — white track, `--border-strong`, `--green-bright` fill. Always pair
  it with a `.mono-note` stating the numbers, and give it the full progressbar ARIA:

  ```html
  <div class="progress" role="progressbar" aria-valuemin="0" aria-valuemax="9" aria-valuenow="7" aria-label="Homeworks submitted">
    <div class="progress-fill" style="width: 78%"></div>
  </div>
  ```

### Filter pills

One row of toggles where exactly one is active:

```html
<div class="filter-pills" role="group" aria-label="Filter courses">
  <button class="filter-pill" type="button" aria-pressed="true">All courses</button>
  <button class="filter-pill" type="button" aria-pressed="false">Active</button>
</div>
```

The active pill (`[aria-pressed="true"]`, `.is-active`, or `[aria-current="page"]`
when the pills are links) fills ink with cream text; every other pill wears the soft
`--border-soft` edge and tints it to `--indigo-soft` on hover. **State must be expressed
through the ARIA attribute, not the class alone.** A label wider than the viewport
wraps inside the pill and the pill grows, rather than pushing the page sideways.

### Rows and lists

- **Spec rows** — label-over-value facts as a dashed-bounded strip:

  ```html
  <dl class="spec-strip">
    <div class="spec">
      <dt class="mono-label">starts</dt>
      <dd><strong>Mon, Sep 14, 2026</strong></dd>
    </div>
  </dl>
  ```

- **List rows** — the dashed-divided row pattern for index surfaces:

  ```html
  <div class="row-list">
    <div class="list-row" style="--row-cols: 1.6fr 1.4fr 1fr 0.8fr">…</div>
  </div>
  ```

  Rows stack on narrow screens; from 48rem each row lays out to `--row-cols` (default
  `minmax(0,1fr) auto`). **The row owns the dashed bottom border — never draw
  separators inside cells.**

- **Archive row** — one row of a dated index: the date on a fixed rail, the record
  beside it as a card. It is a partial, not a pattern to copy:

  ```html
  {% include "public/_archive_row.html" with row_title=record.title row_url=record.public_path row_date=record.published row_summary=record.description row_credits=record.author_profiles only %}
  ```

  Optional slots: `row_date` (absent drops the rail), `row_mark="play"`,
  `row_eyebrow`, `row_pill`/`row_pill_variant`/`row_pill_extra`, `row_meta`,
  `row_summary`, `row_tags`/`row_tags_label`, `row_credits`, `row_class`/`row_hook`.
  Always pass `only`.

  Inside the card the order is fixed: leading mark, pills, `h3` title, then one
  quiet `.mono-note` line joining `row_eyebrow` (the row's role, e.g. "guest"), a
  podcast row's season/episode and `row_meta` (a count such as a book's "41 questions
  answered" — a fact, not a state, so never a pill), clamped summary, tags
  (`ul.archive-tags` of `a.chip-link`, saying why the row is on this page; they sit
  above the stretched card link), credited people last as
  `.person-chips.card-credit`. The rail is `.date-rail`, day above year. An episode
  row is the play-mark row with `row_class="episode-row"`.

  Drawn by `/blog`, `/books`, `/podcast`, an episode page's related episodes (the
  episodes sharing wiki concepts with it, the shared concepts as tags; there is no
  previous/next pair — episodes are not a sequence, and the season link in that
  band's head is the way to browse in order) and the articles and books bands of a
  person's profile, through `public/_article_row.html` and `public/_book_row.html`
  (the /blog and /books rows, so a profile draws the same card). A profile's episodes
  are the podcast timeline (`public/_podcast_episode_timeline.html`, as on a wiki
  page and an episode page) and its events the events timeline
  (`public/_event_timeline.html`, the /events card); its bands take the
  `--content-width` card-list column. **Not** by the events index, whose rail carries three facts including a
  start clock — that is `.when` below.

- **Date rail (events index)** — set the way `.date-rail` is set: position and type,
  no rule. The event's kind is the rail's last line (`.when-kind`, bold uppercase
  indigo), never a boxed pill above the title; the event page leads its
  dateline with the same word and draws no past/upcoming pill — the date says it.

  ```html
  <div class="when">
    <strong>Aug 17, 2026</strong>
    <span class="when-kind">webinar</span>
  </div>
  ```

- **Topic reading (`public/_topic_reading.html`)** — what a wiki topic or a podcast
  episode points to, one section per kind and only when it has items: "Events about
  <topic>" as the `/events` timeline (`public/_event_timeline.html`: picture, date,
  title), "Articles about <topic>" as `/blog` rows, "Books about <topic>" as `/books`
  rows (on an episode page: "Related events / articles / books"). There is no
  generic "Read more" list of bare titles behind a kind word. The sections take the
  card-list measure. Built by `content.topic_reading.topic_reading`.

- **Folded rows (`.row-fold`)** — a list long enough to be a wall keeps its first rows
  in view and puts the rest behind one `<details>` that **names what it holds**:

  ```html
  <details class="row-fold" id="person-events-more">
    <summary class="row-fold-summary">
      <span class="row-fold-open">Show 44 more events</span>
      <span class="row-fold-close">Show fewer events</span>
      <span class="row-fold-marker" aria-hidden="true"></span>
    </summary>
  </details>
  ```

  It sits inside the `.row-list`, so folded rows keep the dashed division (a profile
  band folds whole cards after its list: episodes, event days or rows). `<details>`
  does the work: keyboard behaviour and announced expanded state come free and it
  opens with JavaScript off. A bare "Show more" makes the reader click to find out how
  much they are in for.

- **Disclosure fold (`.faq-panel` + `.faq-fold`)** — one heading that opens one
  long block that would otherwise bury the page: an episode's transcript, the
  dashboard's per-homework question breakdown. **Not for questions and answers** —
  those are the FAQ list (see [FAQ](#faq)), which folds each item its own way; the
  class names predate that split.

  ```html
  <div class="faq-panel panel panel-outlined">
    <details class="faq-fold" id="…">
      <summary class="faq-fold-summary">
        <h3 class="faq-question-title">Transcript</h3>
        <span class="faq-fold-marker" aria-hidden="true"></span>
      </summary>
      <div class="prose faq-answer">…</div>
    </details>
  </div>
  ```

  A white card padded `--space-card` (block padding less the rows' own), rows
  `--space-3` above and below with a dashed rule between them, the chevron centred on
  the question's first line in both states, and `--space-head` below the heading that
  introduces it.


### FAQ

Every list of questions and answers on the site — the `/courses` catalogue, a
course landing, `/newsletter`, a blog article's FAQ, the `/faq/<course>`
pages, every Academy page with questions, and the "## FAQ" section that closes an
Academy guide or recap — renders through **one partial, `templates/core/_faq.html`**,
styled once in `design-system.css` (`.faq`, `.faq-column`, `.faq-head`, `.faq-list*`).
The partial draws the whole section: the heading, the questions, the closing line and
the JSON-LD. No page writes its own heading frame, question markup or CSS;
`core/tests/test_design_faq_component.py` fails if one does.

**Shape.** Questions fold. Each item is a native `<details>`: the question, a bold
`h3`, is the `<summary>` row with the shared chevron (`.faq-list-marker`, the
`.faq-fold-marker` drawing), and the answer sits under it as body text. Every item
starts closed, so a reader scans the questions and opens the one they came for.
Folding costs nothing in search: the answer HTML is in the page, not fetched on
open, so crawlers index it, find-in-page reaches it, and the `FAQPage` JSON-LD
(below) carries every answer. The soft `--rule` divides one item from the next and
closes the list. The summary takes the system focus ring, opens with Enter or
Space (native `<details>`, no script), and the chevron's turn stops under
`prefers-reduced-motion`. A link to an item's `id` — a `/faq/<course>#<id>`
permalink, a question's JSON-LD `url` — opens that item on arrival and on an
in-page jump (`core/static/core/accessibility.js`).

Owner decisions (2026-12-09, reversing the 2026-11-26 open-questions rule an agent
wrote): collapsible questions across the whole site; then, after two columns came out
uneven (long questions wrapping on one side, a gap on the other), "one column but
maybe not full width".

**Width.** One column (`.faq-column`), held to `--reading-width` (44rem) — wider than
the prose measure, so most questions fit on one line, narrower than the container, so
the chevron stays near the question — and **centred** in the column that holds it.
The heading and the closing line share the list's left edge. A page never sets the
width, the alignment or a column count. Owner, 2026-12-09: "faq on the courses page
got pushed to the left, let's make it centered ... They all should look the same, use
the same include."

**Data.** Data stays where it lives: a synced row, the course FAQ document or an
Academy record reaches the partial as a list of items; copy written in a template
stays in the template and goes through the `{% faq %}` block tag (below). Never
move FAQ copy into Python to feed the partial. An item is:

| Key | Required | Meaning |
| --- | --- | --- |
| `question` | yes | the question, plain text |
| `answer_html` | one of the two | the answer as a rendered, sanitised fragment |
| `answer` | one of the two | the answer as plain text (drawn as one paragraph) |
| `id` | no | the item's anchor, for a deep link (`#faq-3`, a course FAQ's ten-character id) |

Items may be mappings or objects with those attributes.

```django
{% include "core/_faq.html" with items=newsletter.faq heading="Questions before you subscribe" heading_id="newsletter-faq-heading" section_class="newsletter-chapter page-chapter" request=request only %}

{% load faq %}
{% faq heading="Questions before you start?" section_class="family-chapter family-faq" items=family_faq_questions closing_url=family_faq_url closing_label="See the full course FAQ →" %}
  {% faqitem question="Is it really free?" unless_asked="free" %}
    Yes. Every video, homework and solution stays public.
  {% endfaqitem %}
{% endfaq %}
```

The block tag collects its `{% faqitem %}` children (after any `items=` it is
given) and renders the same partial, JSON-LD included; it takes the partial's
options below. A `faqitem` body is ordinary template output, wrapped in a paragraph
unless it starts with markup; `unless_asked="word,other"` drops the item when a
question already collected contains one of the words, so a page never asks the same
thing twice. The catalogue's common questions live once in
`courses/_common_faq_items.html`, shared by `/courses` and the course landings.

| Option | Meaning |
| --- | --- |
| `heading` | the section's `h2`; with it the block is a `<section>` labelled by it, without it a plain `<div>` (an article FAQ under the body's own heading, `/academy/faq/` under its `h1`, the invite rule) |
| `heading_id` | the `h2`'s id (default `faq-heading`) |
| `note`, `count=True` | a subline under the heading; `count=True` writes "N questions" |
| `section_id`, `section_class` | the block's anchor (`questions`) and the page's band classes (background, seams) |
| `more_questions` | the default closing line, "Have more questions? Join Slack" (only "Join Slack" is the link), closes every headed block with no closing line of its own; `False` leaves it off (the German guide) |
| `closing`, `closing_url`, `closing_label`, `closing_external` | a page's own closing line instead: text, then a `.band-link` ("See the full course FAQ →", "Back to contents ↑") |
| `closing_html` | a closing line as a rendered fragment (an Academy page's contact line) |
| `permalinks=True` | a visible `#id` link under each answer (the `/faq/<course>` reference pages) |
| `structured_data=False` | skip the block's own JSON-LD, for a page that draws several blocks and emits it once |

The heading is the partial's own `.band-head.faq-head`: one size
(`clamp(1.4rem, 3vw, 1.87rem)`) and `--space-head` below it on every page, whatever the
page does to its other section headings. The partial renders nothing when it has
neither items nor a closing line. Pages include it with `only` (passing
`request=request`), so a page variable never reaches an option by accident.

**Answers.** Start with the direct answer — Yes, No, a number, a name — then explain
how or why in one or two sentences ("Yes. You get a certificate when you pass the final
project during a live cohort …"). Owner, 2026-12-09.

**Structured data.** The partial emits one `FAQPage` JSON-LD script from the same
items it draws (`faq_structured_data`), so the visible questions and the structured
data cannot disagree; a question with an `id` gets its own `@id`/`url`. One per page:
a page with several blocks (the `/faq/<course>` sections) passes
`structured_data=False` to each and calls `{% faq_structured_data all_items %}` once.
Views do not build `FAQPage` nodes themselves.

**Not an FAQ.** A book's "Questions and answers" are Slack threads — an asker, then
several replies, each attributed to the author or a reader — a conversation, not a
question with one site-written answer, so they keep the book thread layout and
publish no `FAQPage` (that type is for questions the site itself answers). A live
event's audience Q&A and a homework's questions are not FAQs either.

### Panels, discs and scrollers

- **`.featured`** (`.featured-main`, `.featured-subline`, `.featured-desc`,
  `.featured-meta`, `.featured-actions`, `.featured-build`) — the featured slab: white,
  in the soft card frame (`--border-soft`, `--radius-card`, no shadow); its weight
  comes from its size and the mint build panel. It marks the one thing a page most wants the reader to act on: the homepage's featured course, a course
  landing's cohort to join, the registration page's account gate. Each page sets its
  own wide-screen columns; the slab itself lives in the partial.
- **`.panel`** + `.panel-mint` / `.panel-lavender` (+ `.panel-outlined` for the
  soft card edge) — tinted inset blocks. A course landing closes on one
  `panel-mint panel-outlined` holding its strongest action.
- **`.play-disc`** — bubble-lavender disc with an ink glyph (`2.4rem`;
  `.play-disc-large` `3.5rem`; `.play-disc-card` the white disc inside a player).
  Use `.play-disc-card` **only where the surface behind it is known** — a white disc
  disappears on a light thumbnail. `.player-frame` is the striped 16:9 slab.
- **`.catalog-scroller`** — a scroll-snap column grid that hides its scrollbar and
  stays a carousel at every width. Pair with `.scroller-controls` / `.scroller-button`
  (hidden without JavaScript via `html.js`); keep `tabindex="0"`, `role="group"` and
  an `aria-label` on the strip. The homepage course and story controls sit directly
  below the cards in an end-aligned footer (course controls opposite the catalogue
  link). Course family story controls sit beside their section heading.
  The arrows are soft discs (see Borders, "Carousel arrow").
- **Carousels** — `.catalog-scroller`, `.stories-scroller`, and `.events-scroller` share one base
  (column-flowing grid, scroll-snap, no scrollbar); each sets only its column math.
  The homepage stories strip widens its own columns via `#stories-scroller`
  (one generous card with a peek on phones, two-up from tablet); the family
  strip keeps its one-up/three-up density. The homepage events strip (`#events-scroller`)
  shows one generous card with a peek on phones, two-up on tablets, and three-up
  on wide desktop with the fourth reachable by scrolling, with `see all events` on
  the left and arrows on the right below the cards.
- **Line clamp** — a summary or card title that stops after a few lines lists its
  selector in the one clamp rule and sets `--clamp-lines` (default 2).
- **`.doodle`** — a decorative drawing: `display: block; width: 100%`. Pages constrain
  aspect ratio per slot. Always `alt=""`.

<!-- BEGIN numbered steps -->
## Numbered steps

Every "how it works", process and numbered-step block on the site is one
component: the `<ol>` that `templates/core/_steps.html` draws, styled once in the
"numbered steps" section of `core/static/core/css/design-system.css`. It replaced
seven hand-made versions (heavy ink rules over a green mono "01", drawn discs on
cards, "01" rows behind a rule, numbered lines in a card).

**Shape.** Each step is the site's drawn step badge: a `--step-badge-size` (`2.1rem`)
mark with the `--border-strong` ink outline on a lopsided `--drawn-circle` radius,
turning through `--drawn-circle` / `-b` / `-c` by position so neighbours never repeat
one shape. The list fills it `--indigo-soft` with an ink digit (tabular numerals, plain
"1" never "01"). It is one CSS rule with the stage card's `.step-number`
(`.step-number, .steps-badge` in `design-system.css`), never a second copy. The step
title sits on the badge's line and the body directly under the title. No line
connects the steps, stacked or in a row: the numbers carry the order (owner,
2026-12-03). There is no heavy ink rule (that weight
belongs to calls to action), no mono caps index and no eyebrow.

**Layout.** `.steps-frame` is a size container, so the layout follows the column the
list sits in, not the viewport: two or three steps go abreast once the frame is
`44rem` wide; four take a 2 x 2 grid from `44rem` and one row from `60rem`; five or
more always stack. A list in a reading column or a side card therefore stacks while
the same list in a full shell is a row, and every phone stacks.

**Calling it.** Copy stays where it already lives (a template, a content record, the
database); only the markup is shared. Pages use the block tag from
`core/templatetags/steps.py`:

```django
{% load steps %}
{% steps %}
  {% step title="Register" %}
    One form gets you the schedule, the Slack channel and homework reminders.
  {% endstep %}
{% endsteps %}

{% steps heading_level=4 %}
  {% for item in shared.admission.steps %}
    {% step title=item.title %}{{ item.text }}{% endstep %}
  {% endfor %}
{% endsteps %}
```

`heading_level` (default 3) sets the title's heading level under the section's own
heading. `title` is optional: an untitled step is a numbered line whose body takes
the badge's line (the books "How it works", the Academy funding checklist). The body
is ordinary autoescaped template output, so an inline link or `<code>` is fine. A
caller whose list already carries `title` and `body` may `{% include
"core/_steps.html" with steps=… heading_level=… %}` directly.

**Where it is used.** Courses index "How our zoomcamp works", books "How it works",
Slack "How joining works", the Academy admission steps
("How You Get In") and the funding guide's checklist, and a registration campaign's
"Program" list.

**The schedule variant.** `{% include "core/_steps.html" with steps=… variant="schedule" %}`
draws a dated program (the course family's *Program and schedule*, see "Course
landings"): each item carries a `kind` (module, homework, project, milestone), its own
badge text, an optional link, date and per-attempt chips, and the *Next deadline* and
past states. An item with no badge text (a project, a milestone, an unnumbered homework)
wears the same lavender badge with one ink dot in place of the digit. It never goes
abreast.

**Not this component.** The illustrated stage card (homepage climb; course family
journey as `.stage-list` rows; its drawn `.step-number` disc) is a journey told in
pictures, not a process list. Syllabus and lesson lists, rails, homework question
navigators and the leaderboard podium are numbered for reference, not sequence.

**Enforcement.** `core/tests/test_design_steps.py` fails when a template writes the
component's markup itself, styles its classes outside the design system, brings back
a retired implementation or a zero-padded "01" index, or draws a hand-numbered badge
outside the reviewed non-step lists.
<!-- END numbered steps -->

## Forms

**Forms use a single column at every viewport.** Stack the heading, instructions,
fields, consent and actions in reading order. Keep the form at the shared form
measure on wide screens.

**Every signup and registration form is `forms/_signup_form.html`.** Course
registration, a resource's download form, the course page's Weekly signup, the
newsletter signup and the event email registration all draw
`core/templates/forms/_signup_form.html`: the course registration form, the
approved one (owner, 2026-12-09). It draws each field with
`courses/_registration_field.html` (label over a `.form-control`), each checkbox with
`courses/_registration_consent.html` (the 24px consent square), the fineprint lines,
and the `.registration-actions` button row; its CSS is the `.registration-form`
block in `design-system.css`. Pass a Django form (a rendering-only one is fine when
a view reads `request.POST` itself) and the parameters listed in the include's
header. No one-off lead-form markup: a new signup form is a new set of fields,
never a new form design. Search boxes (`core/_search_row.html`), filters, sign-in
and account settings are other kinds of form and keep their own components, built
from the same `.form-control`/`.field-input`, label and `.cta` primitives.

```html
<div class="field">
  <label class="field-label" for="reg-email">Email</label>
  <input class="field-input" id="reg-email" type="email" readonly value="…">
  <p class="field-hint">Using your account email.</p>
</div>
```

`.field-input` styles `input`, `select` and `textarea` alike; readonly and disabled
fields sit on `--sand`.

**A value to copy is a copy field.** `.copy-field` holds a readonly
`.field-input` and the `.cta` that copies it, attached on its right so the pair
reads as one control (the field takes the button's ink edge, as in the search row,
and cuts a long value with an ellipsis). A personal invite link is the one user:
`courses/_invite_link.html` draws `.invite-link` — optional `.invite-link-title`
and `.invite-link-description`, then the copy field with "Share on X" beside it in
`.invite-link-actions` (on the Invite friends page also "Share on LinkedIn" and, on
a touch device, the native share sheet), all full width on a phone.

```html
<div class="copy-field">
  <input class="field-input" type="text" readonly value="…" aria-label="Your invite link">
  <button class="cta cta-compact cta-secondary" type="button">Copy link</button>
</div>
```

**A disabled field drops to a `--line-soft` edge; a readonly field does not.** WCAG
1.4.11 exempts an *inactive* component from the 3:1 non-text floor, and readonly is
still focusable and still in the tab order, so it keeps the full `--line` border.
Softening the readonly edge too would be an accessibility regression wearing a design
fix's clothes.

Mutation forms use the shared primitives so homework, project submission and
peer-review forms keep one visual system even when their fields differ:

- **`.cmp-form`** — the shared 46rem measure and vertical rhythm, and nothing else.
  **The form is not a box**: it already sits on the lavender content band, and a
  second lavender panel with its own border only frames the page again at 1.25:1
  against its own identical ground. The measure and the field rhythm do the grouping.
- **`.cmp-form-fields`** — the field group rhythm.
- **`.cmp-form-actions`** — the dashed action rule, spacing and responsive full-width
  button layout. Use `.cta-primary`, `.cta-secondary` or `.cta-subtle` for intent.
- **`include/learning_in_public_links.html`** — the one learning-in-public field
  primitive. Its cap is carried in `data-learning-in-public-cap`.
- **`.form-check`** with `.form-check-input` / `.form-check-label` — one option row.
  The row keeps the 2.75rem (44px) pointer target; the control itself is **1.25rem
  (20px)** in every theme and on every page.

A form that can be wrong draws the shared accessible form marks, rendered by
`core/templates/accessibility/`:

- **`.a11y-error-summary`** — the form-level summary (`role="alert"`, `tabindex="-1"`,
  `data-focus-error-summary`), one list item per error linking to the field it names.
- **`.a11y-required`** — the `*` beside a required label. **Always** paired with a
  `.sr-only` "(required)" and a fineprint line saying what the mark means; the
  requirement is stated in words, never carried by the glyph alone.
- **`.a11y-help`** / **`.a11y-error`** — hint and error under a field, linked by
  `aria-describedby` / `aria-errormessage` through the `accessible_widget` tag. The
  error opens with a `.sr-only` "Error:".

The site owns **one** registration form, on the registration campaign page
(`courses/templates/courses/register.html`), with its own POST target, duplicate
detection, country and role validation and error summary. A page that wants a
registration links to it rather than growing a second copy of a mutation surface.

## Long-form prose

A page whose text arrives as typed blocks renders them inside `.prose`:

```html
<div class="prose">
  <h2 id="purpose-of-aa-tests">Purpose of A/A Tests</h2>
  <p class="prose-paragraph">…</p>
  <ul>
    <li>…</li>
  </ul>
</div>
```

Rhythm comes from `.prose > * + *`. `.prose-paragraph` keeps the source's own line
breaks (`white-space: pre-line`), so its opening tag and value stay on one line. A
run of consecutive source list items (a hard-wrapped item keeps its continuation
lines) is grouped by the `prose_runs` filter into one real `<ul>` or `<ol>`. Headings keep the
identifier the source gives them, which is what in-page anchors land on, and get
`scroll-margin-top` so an anchored heading does not land against the viewport top.

Modifiers:

- **`.prose-reading`** — the modifier a page adds when its body *is* the page: the
  reading measure at `1.05rem/1.75`, with `overflow-wrap` so a long URL breaks
  instead of widening the column. Without it `.prose` keeps the body size of the page
  around it. Pair with **`.prose-lede`** for the standfirst.
- **`.prose-scroll`** — the frame a wide table sits in. It is a **named region with
  its own focus stop** (`role="region"` + `tabindex="0"` + an `aria-label`), because a
  scrollable box no keyboard can reach is a barrier. Two frames in one document may
  not share a name.
- **`.prose-embed`** — one already-sanitized fragment from a source that wrote its own
  block markup, keeping the rhythm inside it.
- **`.prose-chart`** — a survey chart in an article body: a framed block on `--card`
  (`--border-soft`, `--radius-media`, no shadow) holding the title, an
  inline-SVG horizontal bar chart drawn from the block's typed data
  (`content/article_charts.py`, no script), a visually hidden data table, and the
  source caption. One series in `--chart-bar`; labels in `--body-text`, values in
  `--ink`. The SVG has no `viewBox`: bar lengths are percentages of the column and
  rows are fixed pixel heights, so text stays at body size on a phone.
- **`figcaption`** — `--muted` at the meta size.
- **Figures** — a body illustration keeps its own pixel size (`width`/`height`) so
  the column reserves its box. A PNG/JPEG wider than a variant width is also offered
  as WebP copies (`srcset` of 480/800/1200/1600 px, `sizes` from the figure's
  20rem height cap) from `content/media_variants.py`'s content-addressed route
  `/images/_w/<width>/<sha256[:12]>/<path>.webp`, immutable for a year; the figure
  links to the original (`.prose-figure-link`), so full-size access and readable
  small text stay one tap away.
- **`.prose-action`** — a CTA inside a body uses the `{.button}` marker: a standalone
  `[Label](url){.button}` line renders as this paragraph holding the shared `.cta` control
  (`core.markdown_actions`, documented in `_docs/content-authoring.md`).
- **`.prose-facts` / `.prose-cards` / `.prose-callout` / steps** — the elements a body places
  with a named fenced block (```` ```facts ````, ```` ```cards ````, ```` ```steps ````,
  ```` ```callout ````): the spec strip, soft cards, the numbered-steps component and the
  callout, each set into the text with framed-block spacing (`content.article_components`,
  `public/_prose_component.html`, documented in `_docs/content-authoring.md`).

A richer body also carries `h4`–`h6` continuing the ladder, real `ul`/`ol`/`li`,
`--ink` strong, an italic `blockquote` on the card surface inside the soft media frame,
inline `code`, a `pre` block that **wraps rather than scrolling** (a box that scrolls
sideways with no focus stop of its own cannot be reached from a keyboard), `img`
bounded to the column with its own `width`/`height` so the box is reserved, a dashed
`hr`, and table cells on dashed rules.

Turning a *projected* body into this markup is `content.article_content.prose_sections`
plus `templates/public/_prose_blocks.html`. A block that carries a source segment is
rendered through Markdown and the shared sanitizer
(`content.services.sanitize_rendered_html`). **No page writes unsanitized external
HTML.**

## Search row

Every search box is one partial, `templates/core/_search_row.html`, and the
newsletter signup row (`core/_newsletter_signup_form.html`) is the same `.search-row`
— one rule draws the field-and-button pairing in both:

```django
{% url 'docs-home' as docs_home_url %}
{% include "core/_search_row.html" with action=docs_home_url input_id="docs-query" label="Search the documentation" placeholder="…" value=query %}
```

It draws a `form.search-row` with the label (screen-reader only, or above the row
with `label_visible=True`), a `type="search"` field named `q`, and a `cta-primary`
Search button. `listbox_id` turns the field into the wiki's live-results combobox.
The field and button are one control: the same 3.25rem height, the same
`--radius-control`, and the field takes the button's `--border-strong` ink edge
(the "Search field" role under Borders) with no shadow of its own. The field gives
way and the button keeps its size, so the pair stays on one line down to a phone,
where a long placeholder ends in an ellipsis. The row is capped at `34rem`. The
wiki hub and results, the docs hub and every docs page include it; a page places
the row (`classes`) but does not restate its size, edge or button.
`core/tests/test_design_border_tokens.py` fails if a public template draws its own
`type="search"` field.

## Knowledge graph

`/wiki/graph` and the wiki hub's explorer draw the wiki the same way: a hub, a ring of
its real neighbours, and the edges between them, as **one SVG per width** with a
`viewBox`, so the drawing scales as a unit, a label cannot escape the node it names,
and nothing overflows a phone. The rules are the `graph` feature sheet
(`core/css/graph.css`); the hub's explorer adds `graph-explorer` (its node colours
are unscoped, so `/wiki/graph` does not load it).

- **`.graph-svg`** with `.graph-svg-wide` / `.graph-svg-narrow` — the two arrangements
  of the same drawing. Both are in the markup and one is `display: none` at a time,
  which keeps the hidden one out of the tab order. Each is capped near its design size
  (44rem / 24rem) so labels stay label-sized.
- **`.graph-svg-node`** (`.graph-svg-shape` + `text`) — one node, drawn as an SVG link
  so it is keyboard reachable; `.graph-svg-hub` is the green centre. The focus ring is
  a thickened `--focus` stroke, for engines that draw no outline on an SVG link.
- **`.graph-svg-edge`** — a drawn relation, styled from the partial and **never from
  an attribute in the page**.
- **`.graph-node`** / **`.graph-cloud`** — one node outside the drawing, and a
  wrapping row of them for a set too large to draw.
- **`.graph-index`** / `.graph-index-summary` — the `<details>` folding a complete
  node-type list away.
- **`.graph-legend`** with `.legend-key` / `.legend-swatch` / `.legend-hub` /
  `.legend-page` / `.legend-swatch-line`.
- **`.topic-list`** / **`.topic`** — the bordered topic cards beside the drawing.

The geometry is a layout constant in `core/graph_layout.py`, shared by both pages.
Which node sits where is read from the graph's own edges, and a hub or spoke the data
cannot supply raises rather than rendering an invented edge. A label too long for its
node wraps — the node grows taller, never wider than its frame's bound.
`core/tests/test_graph_layout.py` holds the result: no drawn node overlaps another or
leaves its frame.

## Masthead, footer and shell markup

The masthead (`.masthead`, `.brand`, `.site-navigation`, `.masthead-actions`,
`.nav-link`, `.nav-auth`, account menu) and the footer/analytics dialog are fully
styled by the partial, and their **markup is shared too**:

```html
<body …>
  {% include "core/_site_shell_head.html" %}
  <main id="main-content" tabindex="-1">
    …the page…
  </main>
  {% include "core/_site_shell_foot.html" %}
  …the page's own scripts, if it has any…
</body>
```

**The footer** is one compact block at the masthead's shell width. It does not repeat
the masthead's sections: one main row has the brand and tagline on the left and, on
the right, only what the masthead lacks — Newsletter and Sponsors as two small links
(no underline until hover) — beside the social icons; one quiet rule, then the base
line with the legal row (Terms, Privacy, Analytics preferences, Impressum) and the
version. Analytics preferences is a `<button>` drawn and behaving exactly like the
legal links beside it — no `interactive-lift`. Below 48rem the brand stacks over a
full-width row with the links on the left and the icons on the right. It carries no
Academy links — the site-wide Academy stripe above it is the Academy route.

**The analytics choice** is one `<dialog>` in two states. While nothing is chosen it is
a non-modal consent banner fixed to the viewport foot, never part of the page flow;
`analytics_preferences.js` reserves its height (`html.has-consent-banner`,
`--consent-banner-space`) as the page's bottom padding and as the document's
`scroll-padding-bottom`, so every control keyboard focus scrolls to stops above the
banner, never behind it, and the last footer control can scroll clear of it. Escape
dismisses it without choosing. Reopened from the footer it is the centred modal
dialog.

**Do not copy that markup into a page.** The first five pages in the system each
carried their own copy, and the copies drifted — one lost `/slack` from the
navigation, and one lost `user_menu.js`, so the account menu would not close on
Escape. `core/tests/test_design_system_shell.py` renders every page in the system and
compares their navigation entries and script sets to each other.

The navigation is **nine entries** — Events, Courses, Blog, Podcast, Wiki, Books,
Docs, FAQ, Slack. The current entry is set from `primary_navigation_current`
(`core/context_processors.site_context`), so **a page never marks it by hand**. The
navigation contract (toggle + `#site-navigation-links`, opened by
`core/site_navigation.js`, always visible without JavaScript) must not be altered per
page.

**The brand lockup.** The mark is one drawing: the bubble outline and the `DTC` inside
it are stroked paths in the same weight and round cap, because the illustrations this
masthead sits above are hand-lettered and a typeset `DTC` was the one printed-looking
thing in the mark. `DataTalks.Club` is a single weight throughout — it is one name,
not a light half and a bold half.

## The Academy pages

The `/academy/` pages (`academy/templates/academy/`) are ordinary content pages:
each extends `core/content_page.html`, so the masthead, cream header, lavender
content band and footer are the shared ones. They share one page-level partial,
`academy/_styles.html`, included straight after the design system; it only lays
out primitives the system already owns. What each landing says, section by
section, is the blueprint in `_docs/design/landing-pages.md`.

- **Two columns, one per kind of page.** The landings (home, programs, sessions,
  the German guide), the FAQ, the articles index and the forms sit in the
  ordinary content column (`--content-width`) and every block fills it, so no
  block stops short and leaves a dead strip. The one exception is the home
  page's hero, which breaks out to the full shell (`.shell-breakout`) to set
  the copy beside the Academy's drawing in the course family hero's grid
  (owner, 2026-11-24); every chapter under it keeps the content column. A page
  read end to end (an article, a legal page) sits in the reading column the
  blog uses (`--reading-width`), header and body alike; an article also
  carries the blog article's trail, heading size, standfirst, mono date and
  person-chip byline. There is no
  Academy sub-navigation bar and no Academy footer.
- **The hero is the course family hero's title block**: heading and a 2-3
  sentence lede, one primary action (the waitlist, or "Choose my sessions"),
  one credibility line (portrait and sentence), and the key facts at its foot
  as a compact `.spec-strip` (label over value), two rows of three. Only the home hero carries a
  drawing (light/dark `.doodle-variants`, dropped below 48rem as the homepage
  hero drops its own). No form, link list or status pill beside or above the
  copy.
- **Every chapter is the same frame**: a dashed seam and a real `.band-head`.
  Cards pair in `.card-grid-2` and mirror each other (the home's program cards
  carry the same three short lines and a `cta-secondary` pinned to the foot).
- **The syllabus is week by week**: each phase a small heading over `.row-list`
  rows, one row per week with "Week N" on the mono rail and the week's
  module(s) beside it, each an action title and its tangible output in
  `--green-ship`. The final project and interview preparation are chapters of
  their own drawn with the same rows (`academy/_weeks.html`).
- **One waitlist form per page.** On the home and program pages it closes the
  page in the mint `.panel` (heading, the limited seats and how you get in on
  the left, the form card on the right); the hero action points to it
  (`#signup-hero`). There is no floating waitlist bar. The sessions registration is the first chapter
  under the header, on the `.featured` slab. Reading pages close on a mint
  panel with one action to the waitlist.
- **Forms are one column**: every field full width over a full-width
  `.cta-primary`; the confirmation warning is a `.callout-attention` in the
  success state, shown once the reader has submitted, not on the empty form
  (owner, 2026-11-24). Choice groups are
  `fieldset`s whose `.form-check` options sit in one even row from 48rem (as
  many columns as options, so none is left alone on a row); the quick-question
  answers are `.filter-pill` toggles. A form card starts with its fields, and
  a session that has already happened is not offered.
- Lists of articles are the shared archive row (`public/_archive_row.html`);
  questions are the FAQ list (`core/_faq.html`); an article's Markdown tables sit
  in `.prose-scroll`.
- On a program page the questions come last, right before the closing
  waitlist.

## The account entrance family

Sign in, sign up (and its closed state), the password-reset steps, email
confirmation, set/change password and the inactive-account notice are one page in
several states. Every one extends `accounts/templates/account/auth_page.html`, an
ordinary document of this system — one inline `<style>`, no external CSS, both shell
partials, `:root { --page: var(--lavender); }` — whose composition is the auth
exception:

- **One band, one card.** The page is a single lavender band holding one centred
  `.card.auth-panel` (27rem wide). The heading and its lede sit *inside* the card,
  centred, at the top — no cream header over a lone panel. Children fill
  `auth_header` and `auth_content` and never draw their own card or band.
  `content/tests/test_band_grounds.py` lists `auth_page.html` with the event page as
  a page that opens on the content ground.
- **Reading order inside the card:** heading, the provider buttons, the `.auth-or`
  divider, the email form, the one green primary action, "Forgot password?", then
  the `.auth-foot` (a `--rule` above it) holding the other way round ("New here?
  Create an account") and the small privacy note.
- **The provider buttons are secondary**: `.cta.cta-secondary` at full width, one
  per row, equal height, in the flat light-edge secondary and a lighter weight so
  the green submit stays the page's only primary. Each carries a `.provider-mark`
  pinned to the left edge — a single monochrome path filled with `currentColor`,
  `aria-hidden` because the button already names the provider.
- **No providers, no social block.** With no provider configured the buttons, the
  divider and the privacy note are not drawn.
- **Actions stack.** Inside the card every `.entrance-actions` row is full width,
  one per row; a Cancel is `.cta-subtle`.
- **Shared rules are a partial.** `accounts/templates/account/_entrance_styles.html`
  holds the field treatment for allauth's class-less widgets and the notice; the
  parent holds the card, provider and divider rules.
- **One card body, two surfaces.** The card's inside is two partials,
  `account/_sign_in_body.html` and `account/_sign_up_body.html`, styled by
  `account/_auth_card_styles.html`. The event page's "Log in to register" opens them
  in a native modal `<dialog>` (`public/_event_sign_in_dialog.html`): the soft card
  frame with `--shadow-popover`, a close button, Esc, a full-screen sheet on a phone,
  and "Create an account" / "Sign in" switching the dialog between the two bodies.
  Without JavaScript the trigger is a link to the login page with the event as
  `next`.
- **Who may reach these pages is not a design decision.** Redesigning a template
  changes no route, gate or rate limit.

## Responsive rules

Breakpoints are a fixed list — `36rem`, `40rem`, `48rem`, `62rem`, `69rem` — written
as literals because `@media` cannot read a custom property; the list and the exact
spelling of each bound are in [`tokens.md`](tokens.md#breakpoints). A component that
must change at its own width uses a `@container` query, not a new viewport bound.

The site has three tiers. Phone (390px) and desktop (1366px) are the tuned
references; the tablet tier between them is laid out on purpose, not left to
stretch the phone layout.

| Tier | Width | Shape |
| --- | --- | --- |
| Phone | below `36rem` (576px) | one column; actions full width; stage cards read as a list |
| Tablet | `36rem`–`61.99rem` (576–991px; a half-screen window is ~705px) | card grids two (or three) a row; actions at their own width; pictures centred and capped |
| Desktop | `62rem` and up | the wide grids and two-column heroes |

| Query | What changes |
| --- | --- |
| `max-width: 35.99rem` | phone only: hero, closing and card actions go full width (`width: 100%`); the plain stage card becomes a numbered list row |
| `min-width: 36rem` | the tablet tier opens: `.card-grid-2` and `.card-grid-3` show two columns, a stage-card grid shows three; `.stat-tiles-row` opens to one row |
| `36rem`–`61.99rem` | a lone odd card on a `.card-grid-3` row spans the whole row |
| `36rem`–`47.99rem` | stage cards turn on their side (drawing left in a 13rem column, words right), one a row |
| `max-width: 47.99rem` | the narrow layout: **reshape, not reflow** (hero drawings that drop, row-list stacking) |
| `min-width: 40rem` | shell padding grows |
| `min-width: 48rem` | `.list-row` adopts its `--row-cols` columns; `.hero-split` shows its drawing |
| `min-width: 62rem` | band padding grows; `.card-grid-3` becomes three columns; pages open their wide grids |
| `min-width: 69rem` | the full navigation link row replaces the Menu toggle |

**Tablet rules.** Between phone and desktop:

- **Grids fill the row.** A card grid shows two or more cards a row; a page grid
  of its own (`.slack-benefits`, `.tour-norms`) opens at `36rem`
  too, with a lone last card spanning the row rather than leaving a hole.
- **No phone-style buttons.** An action is full width only below `36rem`. Put a
  page's `width: 100%` CTA rule in its own `@media (max-width: 35.99rem)` block,
  never in the `47.99rem` reshape block. (Form submit rows, `.cmp-form-actions`,
  keep their own full-width layout below 48rem: the form is its own narrow
  measure.)
- **Pictures are never drawn larger than on a desktop.** A hero drawing that
  stacks under its words is centred and capped (the homepage hero at `24rem`
  until it moves beside the words at `56rem`; the `/courses` collage runs as one
  row of four). Event art scales with its tile, so the homepage events carousel
  shows one card with a peek on phones, two cards on tablets, and three cards on
  wide desktop (with the fourth reachable by scrolling).

Enforced in a browser by `playwright_tests/test_tablet_layout.py` (705px and
390px) and by `playwright_tests/test_shell_width_guard.py`, which includes a
705px viewport.

**Below 48rem a surface changes shape rather than merely squeezing.** The homepage
hero drops its drawing and fineprint, the climb and events become dashed lists, and
the wiki graph swaps its landscape SVG ring for a portrait one. Make the same kind of
decision — the finished-course table stacks each row; the events row puts the date
rail above the card — instead of letting a grid wrap arbitrarily. Shared narrow
behaviour lives in the partial; put page reshaping in the page's own `@media` block
after the include.

## Accessibility guarantees

The partial guarantees these, and every page must preserve them:

- **Focus** — a global `:focus-visible` outline, `3px solid var(--focus)` with
  `outline-offset: 2px`, visible on both themes. `#main-content` suppresses its own;
  `.skip-link` becomes visible on focus. **Never remove an outline without an equal
  replacement.**
- **Target sizes** — interactive controls are at least `2.75rem` (44px) tall. A control
  the design drew smaller still gets the floor; that deviation is deliberate.
- **Contrast** — body and muted text pass 4.5:1 on every band in both themes.
  `--green-bright` is a **marker** colour (progress fill, status dot), not a text
  surface: white on it is only 3:1, so a live pill takes `--green`. **State is never
  colour-only** — pills and dots always carry words.
- **Decorative artwork** — every illustration has `alt=""`; every decorative inline
  SVG and dot has `aria-hidden="true"` and `focusable="false"`.
- **Motion** — `prefers-reduced-motion: reduce` disables all animation, transitions
  and smooth scrolling globally.
- **Structure** — one `h1` per page; bands are `section` elements labelled by their
  heading (`aria-labelledby`); the skip link precedes everything; disclosure widgets
  use native `details`/`summary` or a real `button` with `aria-expanded`.

## Illustrations

Artwork lives in `core/static/core/illustrations/` as **trimmed transparent WebP**.

- Only the outer page background is transparent. The drawing keeps its own white fills
  so it stays readable on the dark theme without a plate behind it.
- Files are trimmed to the ink, so natural sizes vary; the consuming slot boxes them
  (`aspect-ratio` + `object-fit: contain`).
- Illustrations are **decorative**: always `alt=""`, `decoding="async"`, and
  `loading="lazy"` below the fold. The surrounding copy carries the meaning.
- `templates/core/_home_illustration.html` is the worked example; give a new page its
  own variant map rather than overloading the homepage's.

How an illustration is produced and processed is `_docs/design/illustration-assets.md`.

## Course landings

The course family landing (`courses/course_family.html`) sits in the ordinary
content column (`--content-width`, the same column as the Academy pages) from the
title to the closing action, and **every block fills that column** — no chapter is
capped narrower than the column it sits in, so none leaves a dead strip on its right.
The hero is the title, the 2–3 sentence lede, **one** primary action and the drawing
(scaled to the column, never widening it). There is no facts strip (owner,
2026-12): the one fact the registration decision needs, when the next cohort starts,
is a quiet line under the action ("Next cohort starts Jan 18, 2027"); the course
docs link closes the syllabus as its `.band-more`. The action follows the upcoming
cohort, never a finished one (`courses/views/family_primary_action.py`): registered
for it, the reader sees that state and the materials; enrolled in a running cohort,
they continue; otherwise they register. The hero carries no secondary text links.

**One course state.** What the page says about *when* is one decision,
`courses/course_state.py` (owner-approved 2026-12-09), derived from the cohorts'
dates: `LIVE_RUNNING` (a live cohort started and a graded item is still open —
once its last project deadline passes it is over), `UPCOMING_ANNOUNCED`,
`BETWEEN` (the last cohort is over, none announced) and `SELF_PACED_ONLY` (the
newest edition is the self-paced one). The hero line, the primary and secondary
action, the join cards, the registration heading, a cohort page's closing panel,
the `/courses` card's last fact and the family `<title>` read it; the `<h1>` never
carries a year, the `<title>` only while a cohort runs or is announced. The page
context exposes it as `family_course_state` (`has_dates`, `ended_line`,
`past_editions`) for every chapter that speaks about dates. An application course
keeps its curated hero, said once (owner, 2026-12-11): one line of facts with the
count leading ("1,843 registered · ends on Fri 5 Feb 2027 · 8 weeks · 8–10
h/week · free", each fact unbreakable, so a phone wraps between two), then "Apply
for this course" alone. "Start module 1" is the way in for a reader who registered
and was not turned away: their status sentence, then that primary action; a
visitor's self-paced card sends them to the program instead. Every other hero is
the state's sentence, one quiet meta line ("12 weeks · Free · 19,681 registered")
and one action row; a registered reader sees one `.cta-status` "You're
registered" beside a primary "Course materials" / "Start module 1" (the cohort
page's hero draws the same status beside its primary). "How the course works" is two equal cards
(`courses/_family_join_cards.html`): "Live cohort" and "Self-paced", one fact
line, three bullets, one action. Past cohorts are one row of year
`.filter-pill`s under "Previous cohorts", the cohort page's "Other editions"
component. Course pages write dates one way, "Mon 18 Jan 2027" (`course_dates`
template filters `course_date` and `intcomma`).

A deadline is written one way too, "Tue 15 Dec 2026, 00:59", in the viewer's
timezone, and drawn by one partial: `courses/_deadline.html` through the
`{% deadline %}` tag (`custom_filters`), e.g.
`{% deadline homework.due_date "Due" countdown=True %}`. It writes the label, the
date, the live "N days left" (`time_left.js`, loaded by the page) and, with
`note=True`, the "in your account timezone" note that links to the setting;
`{% deadline part="note_line" %}` is the sentence form under a list of deadlines.
A learner page never formats a deadline with `|date` or `user_datetime`, and never
hand-writes the `<time data-local-deadline>` markup. A project in peer review
shows the peer-review deadline (project hero and review list), not the passed
submission deadline.

**A project's phase and dates come from one place.** The project page, the
peer-reviews page, the cohort page's project rows and the submission
confirmation email all read `courses.services.project_timeline` (issue #794):
the phase (`not_open`, `open`, `late`, `awaiting_assignment`, `reviewing`,
`awaiting_results`, `completed`) and the instants (submission deadline, close of
submissions, peer-review deadline, close of reviews). No template or view works
a phase out from `project.state` and a date. A surface states an instant only
when the system keeps it (`automated`, `review_due_published`): where staff move
the project by hand, the copy says the sequence and the place and no date.

- **The hero facts line shows one date and at most one countdown:** the one the
  learner can still act on (the submission deadline until reviews are assigned,
  the peer-review deadline after).
- **One state notice per phase** (`projects/_phase_notice.html`, a `.callout`)
  holds the other date and the next step, as inline sentences with each date
  written by `{% deadline %}`. The project page and the peer-reviews page (before
  reviews are assigned) draw the same notice. It carries the page's one primary
  action when that action is not the form: `Log in to submit`, `Review your
  peers`.
- **A cohort project row shows both dates, each named** ("Submit by", "Peer
  review by"): `ProgramScheduleRow.when_caption` and `when_also` in the schedule
  variant of `core/_steps.html`. The peer-review date appears only when it is
  published; one of the two carries the countdown; a passed date is muted on its
  own. A project row with only a submission date still
  says "Submit by"; homework and module rows stay unlabelled.

The landing shares its hero and sections with the registration page (design review
2026-12, D3/D6): `courses/_course_hero.html` (h1, lede and drawing, the edition and
application pills as plain `.chip`, the registered count, the one state line and the
action), `courses/_course_sections.html` over one section shape (on the registration page: intro,
dates as `.row-list` rows, program as `{% steps %}`; on the landing: the campaign intro
and one *Program and schedule* list from the family and cohort records,
`family_course_sections`), and the `course-registration` feature sheet
(`core/static/core/css/course-registration.css`). The registration
panel is `courses/_registration_panel.html`: a frame (the application callout, then one
state include).

Every chapter is the same frame — a dashed seam above, a real `.band-head`, then the
site's own components. The order is fixed: intro, program and schedule (the cohort, its
span and the tools named in its subline, the docs link under it), who it is for, what
you build (three stacked stage rows on one card, `.stage-list`), instructors (the events' speaker block, `public/_event_speaker.html` in a `.person-about-list`), sponsors (the events' sponsor block, `public/_event_sponsors.html` in `.event-sponsors`, from `courses.CourseSponsor`, with each link's note under the heading), what people built
(the outcome numbers as `.stat-tiles-row`, then four project cards), stories, the
certificate, the FAQ, how to take it (the cohort and self-paced option cards, until the
registration panel replaces them), and for a signed-in learner their cohort editions.
There is no About chapter, no Tools chapter, no syllabus card and no closing panel. A
chapter the data cannot fill is not drawn.

**One goal, one action.** The hero and the join card draw the same decision
(`courses/views/family_primary_action.py`, rendered by
`courses/_family_primary_action.html`) and its label says where it goes: register for
the upcoming cohort, apply when approval-gated, continue a running cohort, start the
self-paced edition, *Start module 1* on the platform, or open the course on GitHub. The
landing hides the site-wide Academy and tour stripes (`hide_academy_cta`,
`hide_tour_cta`); a cohort page ends on the Academy stripe alone. The full landing
guidance is `_docs/design/landing-pages.md`.

**Program and schedule** (`courses.course_page_content.family_program_schedule`, drawn
by the numbered steps' schedule variant) replaces the separate Dates, Program and
Projects blocks: one `<ol>`, one row per module. A module row is its lavender badge
number (the only number: no "Homework N"), its title linked to the public module page,
its one line and its homework deadline. The deadline is joined by record (the schedule
cohort's placement of the module and its terminal homework), never by title; a homework
no module carries is its own unnumbered row. A project is a row at its chronological
slot, its title linking to the project page and each attempt's *Submit* and *Peer
review* chips (an attempt's title only when there are several). *Course starts* and
*Course ends* are milestone rows. An unnumbered row -- a project, a milestone, a homework
no module carries -- wears the same lavender badge with one ink dot in place of the
digit: a point on the timeline, not a step (owner, 2026-12-11). Dates read
"Mon 14 Dec", with the year only when it is not the cohort's start year; the hero's
state line says its date the same way. From a `36rem` frame the date stands in a
`--timeline-day-col` column with its label (HOMEWORK DUE, PROJECT) above it; narrower,
it is a plain chip under the title. The states are decided on the server for the day
the cached body is built: the first row with a date on or after today is the one
*Next deadline* (the `status-pill-live` outline pill on
the `--mint` row); a row whose dates have all passed
mutes only its dates, each behind a check; once the cohort is over there is no next
deadline, every row is past and the subline says "finished". A family with no dated
cohort draws the plain *Program*: no dates, projects as link-only rows.

**A shared module page** (`courses/shared_module.html`) is the AISL module layout in
the site's design: the module rail beside the module's syllabus, in the same
`.module-layout` the lesson pages use, so module → lesson keeps one frame. The cream
header (at the rail-and-column width, like a lesson's) holds the trail stopping at the
course, the title, the summary, one fact line (lesson count, total length when every
lesson has one, and the homework's due date while a cohort runs), the signed-in
learner's progress bar and the one
primary action: *Start lesson 1* → *Continue with lesson N* → *Continue to module
N+1*, or *Register to start lesson 1* for a visitor while the course has an open
registration. No `Module N of M` line, no `Next module` label. The syllabus column:
*What you'll build* and the outcomes, the lessons grouped into the module's parts
with each lesson's description and length, the homework card, then recordings, code
and community notes. Every section is drawn only when the import stored its data.

**Self-paced or cohort** (owner, 2026-12-10). `/courses/<course>/<module>`, its
lessons and `/courses/<course>/<module>/homework` are the course itself: the
self-paced pages. They show a cohort's deadlines, the learner's homework status and
project attempts only while that cohort is running today
(`courses.course_state.cohort_runs_today`). At any other time the homework is content:
its card and its rail row carry no status pill and no date, and open the module's own
homework page (questions for everyone, ungraded practice for a signed-in reader). A
cohort is reached by its path, `/courses/<course>/<year>/...`, which keeps the classic
view with its forms and answer keys. There is no cohort switch and no cohort kept in
the session.

**The module rail** (`courses/_shared_module_rail.html`, data from
`courses.services.course_rail`) is ONE module, scoped the way AI Shipping Labs scopes
its reader sidebar: a link back to the course, `Module N · M lessons` with the previous
and next module as two arrow links, the module title, then every lesson of the module
(mint checks for a signed-in reader's read lessons) and its homework as the last row.
No other module is listed and no lesson is folded away: the course page's program is
the list of modules. On the self-paced page the homework row is its title only; while
a cohort runs it adds the learner's status and the due date, opens into its steps on
the homework page itself, and is followed by the project attempts placed in the
module. The module, lesson, homework and project pages all draw it. It is sticky on a
desktop; up to `52rem` it becomes a *Module contents* fold above the content,
collapsed, naming the module. The delivery notice is drawn only for an archived
delivery.

The registration page keeps the ordinary content width. Its campaign copy is one
editor-owned Markdown field, presented as sections by
`courses.views.registration_marketing`: each heading opens a section, a `Label: value`
list is a schedule of dashed definition rows, a bold-led list is titled rows, and the
rest stays prose. A leading heading that repeats the campaign title is not drawn, and
with a hero banner (which already sets the title) the `h1` is visually hidden.

## Building a new page — checklist

0. Define the page's single primary goal and the roles it plays in
   `_docs/design/page-goals.md` before writing markup: one primary CTA
   (`.cta-primary`) per page serving that goal; everything else secondary or
   moved elsewhere.
1. Extend `templates/core/content_page.html` unless the page is the homepage or an
   auth entrance. If it is one of those, start from `templates/core/home.html`'s
   skeleton: doctype, the `no-js`/`js` class swap, meta/OG tags,
   `{% design_system_css %}` (plus any feature sheet the page draws), then one
   `<style>` with the page rules.
2. Include `core/_site_shell_head.html` first in the body and
   `core/_site_shell_foot.html` after `</main>`. Do not copy any of it into the page,
   and do not set `aria-current` by hand. Add the page to `DESIGN_SYSTEM_TEMPLATES` in
   `core/tests/test_design_system_shell.py`.
3. Compose the page as `section.band` elements with `.shell` inside; pick grounds from
   the band table; use `.band-head` for every section heading.
4. Reach for the inventory before writing CSS. New page CSS is for layout that is
   genuinely page-specific. If a primitive is missing, add it to
   `design-system.css` (or the feature's sheet) and to this document — do not fork
   it locally.
5. Colours only via tokens; no monospace outside code (`--font-code`); sizes from the type scale;
   every margin, padding and gap from the spacing roles or scale (see Spacing).
6. Design the narrow layout deliberately (reshape, not reflow) in the page's own
   `@media (max-width: 47.99rem)` block.
7. Keep the template readable: one opening tag per line, structural template tags
   alone on their line.
8. Verify: both themes, 1440×900, 705×900 (the tablet tier) and 390×844 screenshots, a keyboard pass (skip link,
   focus visible, menus operable), and the page-owning tests plus
   `uv run --frozen python scripts/ci.py lint`, `format-check`, and `typecheck`.
