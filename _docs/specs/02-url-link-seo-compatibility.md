# 02 - URL, link, and SEO compatibility

Status: draft

URL and link preservation is a release-blocking requirement, not a best-effort migration task.

## What this document is now

This is a specification of route behaviour this application owns, not a comparison against the
old site. The frozen crawl of the old site, the crawler and differ that produced it, and the
parity gate that compared this application against it were deleted: the old site is served from
S3, and `/faq/`, `/docs/`, and `/podwiki/` redirect to GitHub Pages, so this application does not
serve most of the paths that crawl pinned. Nothing mechanically checks this application against
that capture any more.

The rules below are ordinary product behaviour and are held by the tests that exercise the routes.

## Route scope

The routes this application owns and must keep exact:

- all main-site pages and collection details it serves;
- the canonical `/wiki` route family, including search/filter URLs and hash deep links;
- the adopted course-platform HTML and API paths;
- assets beneath `/images/` and `/assets/`;
- canonical, alternate, Open Graph, Twitter, structured-data, sitemap, robots, and edit-on-GitHub links;
- internal and external link destinations embedded in every rendered page.

`/docs/` and `/faq/` are editorial routes that redirect to GitHub Pages rather than routes this
application renders.

## Route rules that must remain exact

- Main hubs use the owner-approved clean paths `/blog`, `/podcast`, `/events`, and `/books`. The
  explicit historical hub aliases redirect permanently in one hop: `/articles.html` and `/blog/`
  to `/blog`; the `.html` and slash variants of Podcast, Events, and Books to their clean hub; and
  `/courses/` and `/wiki/` to `/courses` and `/wiki`. Queries are preserved.
- Main editorial details preserve the established canonical paths `/blog/<slug>.html`,
  `/books/<slug>.html`, and `/people/<slug>.html`. A book's public `<slug>` is its source slug
  without the leading `YYYYMMDD-` week date (`content.book_routes`); the stored identity keeps the
  dated slug, and every dated address (`/books/<YYYYMMDD-slug>.html`, bare, or with a trailing
  slash) redirects permanently in one hop to the dateless canonical, preserving the query. Clean and trailing-slash aliases for
  supported details redirect permanently in one hop to the recorded final while preserving the raw
  query.
- Podcast seasons and episodes (`content.podcast_routes`, owner decision 2026-11-26): a season is
  `/podcast/s18/` and an episode `/podcast/s18/e09-<slug>`, both numbers zero-padded to two digits.
  The season and episode numbers are the episode's identity and the slug is cosmetic: the short
  `/podcast/s18/e09` (or `/podcast/s18/e09/`), any other slug after `e09-`, a trailing slash, and an
  unpadded or over-padded number redirect permanently in one hop to the canonical, preserving the
  raw query. An episode's own `sNNeNN-` source-slug prefix is not repeated in the public tail. The
  address is derived from season, episode and slug wherever a record is read
  (`content.catalogue`), so the canonical, `og:url`, JSON-LD, breadcrumbs, sitemap, hub, season
  pills, related-episode, person, wiki-graph and home links follow it without a re-sync. The
  transcript download is `<episode canonical>/transcript.txt`. Generated episode pictures stay at
  `/podcast/<source slug>/picture|poster|social`: they are images keyed by the source slug, not
  pages. The retired flat and fused shapes the old static site served --
  `/podcast/<slug>.html`, bare `/podcast/<slug>`, `/podcast/sNNeNN-<slug>.html`,
  `/podcast/sNNeNN` and `/podcast/sNNeNN/<slug>` -- resolve through the episode
  catalogue and redirect permanently in one hop to the canonical, preserving the raw
  query: season/episode numbers first when the slug carries them, otherwise an exact
  source-slug hit, the import boundary's `.md`-stripped slug, or the canonical public
  tail (owner requirement 2026-12-05: every legacy address with a real equivalent redirects
  to it). A slug with no episode behind it is a real `404` without a redirect. An
  unknown season or episode returns `404`. The bounded public course catalog uses `/courses/<slug>`; established
  `/tools/<slug>.html` and `/conferences/<slug>.html` routes remain unchanged where they currently
  exist.
- There is no public People catalogue. `/people`, `/people/`, and `/people.html` return `404`
  without a redirect or canonical. Exact Person detail canonicals remain available for linked
  author, guest, and speaker names.
- Docs retain pretty trailing-slash paths under `/docs/`.
- FAQ retains `/faq/<course>.html#<question-id>` and the exact JSON field/path contracts at `/faq/json/`.
- The podcast Wiki uses `/wiki` for the hub and query search, `/wiki/<slug>` for editorial details,
  and reviewed extension-bearing graph/feed/data/asset endpoints. The editorial slug `search`
  remains available at `/wiki/search`.
- Course-platform compatibility routes remain available on `courses.datatalks.club` until every known browser, script, certificate tool, and email template has migrated.
- Path case, percent encoding, Unicode, query strings used by public behavior, and trailing-slash behavior are tested rather than normalized globally.
- Links carrying a CDN-added trailing slash exist in the wild, so the single-trailing-slash
  spelling of each of the following extensionless page families is an explicit, per-route
  compatibility alias: Event details (`/events/<id>/<slug>/` and `/events/<id>/`), podcast
  episodes (`/podcast/sNN/eNN-<slug>/` and `/podcast/sNN/eNN/`), Wiki pages, the Wiki graph
  and special-pages listings, the course-family page, the bare cohort and shared-module page
  (`/courses/<family>/<cohort-or-module>/`), the shared-lesson page
  (`/courses/<family>/<module>/<lesson>/`), `/courses/projects/`, and the `/slack/`, `/sponsors/`,
  and `/about/` pages. `GET`/`HEAD` redirects permanently in one hop to the canonical with the raw
  query preserved, only after the route has resolved the record its canonical serves. Families
  not listed here, including cohort subpages such as `/courses/<family>/<cohort>/leaderboard/`,
  have no slash alias. An unknown record, a doubled slash, or any other spelling stays a `404`
  without a redirect; unsafe methods get `405` and a credential-shaped query key is refused rather
  than copied into a `Location`. No canonical changes.
- The About page is `/about`. It was published as the tour, and both spellings of that
  retired address (`/tour` and `/tour/`) redirect permanently in one hop to `/about` with the
  raw query preserved, so a link in the wild, an email or a bookmark still reaches the page.

### Canonical public Event identity

The sole public Event detail canonical is
`/events/<positive-public-id>/<current-title-slug>`. `public-id` is one plain base-10 integer matching
`[1-9][0-9]*`; it has no sign, prefix, or leading zero. It is stable, immutable, unique, and never
reused or renumbered. The current title-derived slug is cosmetic, contains at most 64 characters,
and is shortened at a whole-word boundary when possible; it never selects the Event. Event UUID
remains the immutable internal identity and the only management-route lookup key.

An Event is addressed publicly only by its id: exact numeric-only and known numeric/stale-slug
`GET`/`HEAD` requests redirect permanently in one hop to the numeric/current-slug canonical with the
raw query preserved. There is no other public lookup path. The UUID/current-slug and UUID-only
public URLs that once served as compatibility aliases are retired, as is the pre-numeric checked
date/title path from before this canonical existed; none of them resolve or redirect any more, and
none of the retired alias kinds are recorded for a newly imported or created Event. The identity
manifest may still record other reviewed aliases (a previous title slug, or an explicitly reviewed
rename) for provenance; resolution never guesses a doubled-slash form, a nearby date/title, case,
a source/provider key, or a slug. The single-trailing-slash spelling of the numeric detail and
numeric-only routes is an approved alias: it resolves the public id and redirects permanently in
one hop to the numeric/current-slug canonical with the raw query preserved.

Canonical numeric `GET`/`HEAD` is terminal `200` and self-canonical. A query-bearing terminal detail
remains `200` with a query-free production canonical but is `no-store`; approved redirects retain
`public, max-age=300`. Zero, negative, signed, zero-padded, overlong/malformed, a UUID in any
spelling, a date/title path, a doubled trailing slash, and other non-exact forms are rendered `404`
without a redirect. A path that still matches the numeric-ID route shape gets the bounded event-route
`404` (`max-age=0` when query-free, otherwise `no-store`); every other unmatched spelling gets the
ordinary site `404`. Unsafe methods on a route that still exists return `405`, exact
`Allow: GET, HEAD`, and `no-store`. No public Event response falls back to a hub or homepage.

Canonical, Open Graph, JSON-LD Event and breadcrumb URLs, internal links, registration/calendar
builders, feeds, and sitemaps emit only the numeric/current-title-slug form; nothing else is ever a
redirect source. The identity manifest separately records UUID/source provenance and numeric
canonical; a missing, duplicate, ambiguous, or renumbered UUID/public-ID mapping fails closed before
activation. A deterministic replay preserves all reviewed assignments.

### Podcast catalogue season navigation

Each successful `/podcast` catalogue response contains exactly one complete actual season. Seasons
are ordered by numeric season descending, and episodes within the selected season are ordered by
numeric episode descending. Duplicate season/episode values use published date descending and then
slug ascending as deterministic tie-breakers; genuine gaps and duplicates are preserved. The clean
`/podcast` path is a moving latest-season representation selected from the maximum validated numeric
season, never a hard-coded season.

The season lives in the path: an existing older season is `/podcast/sNN`
(`content.podcast_routes.podcast_season_canonical_path`), and the query string selects nothing --
any query on `/podcast` serves the clean latest-season page. The paragraphs below that describe a
`?season=N` selector are historical (#196); the path replaced it. An older season page is an exact
self-canonical, the title
`DataTalks.Club Podcast — Season N — DataTalks.Club`, and sequence relations in descending catalogue
order: `prev` targets the adjacent newer actual season and `next` targets the adjacent older actual
season. Relations and navigation skip gaps in the actual inventory. A relation or control for the
latest season uses clean `/podcast`; all older controls use their `/podcast/sNN` path. The latest
season's own `/podcast/sNN` renders with the clean `/podcast` canonical. The trailing-slash form
redirects to the address without a slash. An unpadded or overpadded spelling such as
`/podcast/s018`, or an absent season, returns `404`.

An explicit query for the current latest season returns `200` but uses the clean canonical and
latest-season title, and no internal link emits that query. Season controls list every actual season
in numeric descending order, visibly name each `Season N`, mark the current control once with
`aria-current="page"`, and provide explicit adjacent labels such as
`Newer season — Season 13` and `Older season — Season 11`. A response never combines seasons or
invents a missing one.

Commit `643ea32` (2026-08-17, recorded in #196) split the raw query before the season grammar
reads it, which deliberately amends the earlier whole-query refusal: the `season` selector is kept
and handed to the grammar unchanged, and every other parameter — an unknown key, a campaign tag
such as `utm_source`, the former `page` parameter, an alternate-case spelling, or a mixed query —
is dropped, never reflected or forwarded, so a tagged URL such as `/podcast?page=2` serves the
byte-identical clean page declaring the clean canonical and never becomes an unbounded variant.
The grammar stays exactly as strict about what it does read: duplicate, empty, signed, zero,
leading-zero, encoded, non-ASCII, overlong, or otherwise non-exact `season` forms return bounded
non-reflective `400` responses with `no-store`. The whole raw string stays length-bounded, so an
enormous query is refused rather than parsed. An exact normalized positive season absent from the
actual inventory returns a bounded non-reflective `404` with `no-store`, without a latest/nearest
fallback. `GET` and `HEAD` have identical status and metadata behavior, with an empty HEAD body.
Anonymous `POST` is rejected before catalogue/query work with `405`, exact `Allow: GET, HEAD`, and
`no-store`.

The `.html` and slash hub aliases preserve the raw query byte-for-byte in their one-hop redirects.
Season-query hub URLs stay out of the sitemap, whose podcast portion remains exactly clean
`/podcast` plus all 205 canonical podcast detail URLs. The shared canonical validator's
only query exception is exact normalized `/podcast?season=N` syntax; the view emits such a canonical
only for an existing non-latest season. All other canonical-query rejection remains unchanged.

### Canonical Wiki route

The product owner selected `/wiki` as the sole podcast-Wiki route family on 2026-08-09. The
short-lived `/podwiki/` mount is not a content family, but every address it ever published that
still works must keep working (owner requirement 2026-12-05: all old working links resolve; the
404 rule is not an owner decision -- an earlier revision of this section wrongly recorded it as
one). Every path beneath `/podwiki/` resolves to the exact equivalent -- native or archived --
or is a real `404` because nothing ever answered there:

- canonical, alternate, navigation, content, forms, graph/search, sitemap, asset, and other
  generated internal URLs use the clean `/wiki` family directly;
- `/podwiki/` itself, `/podwiki/wiki/`, and the reviewed hub/asset/graph/search endpoints
  redirect permanently in one hop to their `/wiki` counterparts;
- a `/podwiki/podcasts/<slug>` with an episode behind it redirects to the episode's
  canonical; a `/podwiki/people/<slug>` or `/podwiki/books/<slug>` with a record behind
  it redirects to that record's canonical;
- a `/podwiki/special-pages/<category>` with a reviewed category redirects to the wiki
  special page;
- a `/podwiki/course-wiki/<slug>/` note, or the `/podwiki/skills/<name>/SKILL/` page, that
  the synced companion-archive inventory names -- the archive holds the exact article, and a
  wiki page or course landing page that merely shares the slug is a different document (the
  `wiki_course_archive` row the podwiki parser writes from `_course_wiki/` and `skills/`)
  redirects permanently in one hop, without its query, to the same path on the archive
  `https://datatalksclub.github.io/podwiki/`. The archive canonicalizes each such page to
  itself (podwiki repository `_layouts/default.html`), so the redirect is never circular, and
  the route only redirects to inventory-named addresses -- it never fetches one;
- a `/podwiki/course-wiki/<slug>` the archive never published falls back to the wiki page
  that owns the slug, or to the visible `/courses/<family>` that does;
- anything else beneath `/podwiki/` -- a retired episode, profile, book, wiki page, or any
  path the inventory does not name -- is a real `404` without a redirect.

Of the 702 paths in the old `https://datatalks.club/podwiki/sitemap.xml`, 284 are `/wiki`
hub or page paths that redirect natively, 407 are course-wiki notes and 1 is the skill page
(408 archive redirects), and the remaining 10 are the hub, six special-page, graph and search
paths (nine redirect natively) plus `/podwiki/404.html`, the static error page, which stays a
`404`.

This is a route migration, not a source-identity rename: the editorial repository and adapter may
continue to be called Podwiki where provenance requires it.

## Canonical course URLs

The canonical course structure is (amended 2026-09-15: the owner reversed the 2026-09-07
`cohorts/`-namespace decision back to the flat two-segment shape; `open-decisions.md` §5 records the
same decision):

| Canonical route | Meaning |
| --- | --- |
| `/courses/<family>` | course family landing page |
| `/courses/<family>/<module-slug>` | shared current module of the family's one current curriculum |
| `/courses/<family>/<module-slug>/<lesson-slug>` | shared current lesson |
| `/courses/<family>/<identifier>` | cohort landing page |
| `/courses/<family>/<identifier>/homework/<homework-slug>` | one cohort's assignment |
| `/courses/<family>/<identifier>/homework/<slug>/stats` | assignment statistics |
| `/courses/<family>/<identifier>/homework/<slug>/submissions` | assignment submissions |
| `/courses/<family>/<identifier>/leaderboard` | cohort leaderboard |
| `/courses/<family>/<identifier>/dashboard` | cohort dashboard |
| `/courses/<family>/<identifier>/enrollment` | cohort enrollment |
| `/courses/<family>/<identifier>/calendar.ics` | cohort calendar feed |

A shared module page and a cohort landing page both resolve at the same bare
`/courses/<family>/<segment>` shape; the route tries a cohort match first and falls back to a shared
module match (`courses.views.shared_course.dispatch_two_segment_path`). The two identifier spaces
can never actually collide: a `SharedModule` can't be created with a slug that matches an existing
`Cohort.identifier` in the same family, and a `Cohort` can't be created with an identifier that
matches an existing `SharedModule.slug` (model-level guards on both, enforced on every creation
path, not just forms). `year` is schedule/display metadata and is never a route identity (no route
converter treats the identifier as numeric-only). A small set of literal words that already sit at
this same route position via the legacy edition-slug shim (`projects`, `leaderboard`, `enrollment`,
`dashboard`) are reserved and rejected as cohort identifiers for the same reason.

The old `/courses/<family>/cohorts/<identifier>/...` namespace (canonical from 2026-09-07 to
2026-09-15) is retired: one generic redirect (`courses.views.route_redirects
.cohorts_prefix_redirect`) 301s any `.../cohorts/<suffix>` request to the flat shape above,
preserving the rest of the path and the query string, rather than a manifest of per-route aliases.

The learner-project gallery is one page, `/courses/projects` (owner decision 2026-09-17, restated
2026-12-09: no separate per-course or per-cohort project links or views). A course, cohort or
project is a query filter on it: `?course=<family>&cohort=<identifier>&project=<project slug>`,
plus `sort=` and a positive `page=`; database primary keys never appear in generated gallery URLs.
The filters apply on change (a `<noscript>` button submits the same form without JavaScript). An
unknown or hidden course is a `404`; an unknown cohort of a known course is dropped silently --
never a `404` or a form error (owner, 2026-12-11). The trail is "Courses / Projects"; the canonical
link and the courses sitemap entry are the bare `/courses/projects`, which is indexable; any
filtered, sorted or paginated state and a project's own submission list stay `noindex`. Internal
links (course pages, cohort pages, dashboards, project pages) emit the query URL through
`gallery_path()`.

Older spellings are GET/HEAD-only one-hop permanent redirects to that page, keeping the filters,
`sort` and a positive `page` and dropping unknown query keys: `/courses/<family>/projects`,
`/courses/<family>/projects/all`, a cohort's edition slug `/courses/<family>-<year>/projects`,
and the old filter keys `year=` (now `cohort=`) and `assignment=` (now `project=`). The cohort
path `/courses/<family>/<identifier>/projects` stays a `404`.

Each row shows the submission's final project score (`ProjectSubmission.project_score`, the
value pass/fail compares with the cohort's `project_passing_score`) as "score / rubric max" once
the project's results are final; an unscored row shows none. `sort=score` orders by it
("Highest score"). Submissions with an empty repository link are not listed or counted.

Other explicit redirect-only aliases (each recorded in
`_docs/compatibility/course-route-contracts.json` with owner, reason, and status; one hop, raw query
preserved, GET/HEAD only — mutation routes keep direct compatibility adapters instead of redirects):

- legacy edition slugs (`/courses/llm-zoomcamp-2026/...`) and recorded root aliases from the
  reviewed family mapping;
- known `courses.datatalks.club` HTML compatibility paths under the existing host/API migration
  contract.

Unknown or malformed cohort identifiers are real `404`s; no alias target is ever inferred by year
stripping. Canonical, Open Graph, breadcrumb, internal, and sitemap URLs never emit a
cohort-specific lesson path: shared lessons are canonical at the cohort-free path, and
`?cohort=<identifier>` context is a private response variant, never a canonical or sitemap
location.

Existing SEO-bearing static course articles remain at their established `/blog/<slug>.html`
canonical and link to the new course/cohort application. Clean and slash aliases redirect directly
to the `.html` final.

This includes content pages such as
`/blog/guide-to-free-online-courses-at-datatalks-club.html`: the path, meaningful page content,
canonical, metadata, links, and sitemap behavior remain the accepted compatibility contract. A lack
of observed indexing is not permission to rewrite or retire an editorial page.

Existing `courses.datatalks.club` routes initially reach copied compatibility views in the unified Django app. After all links and clients are migrated, that hostname moves to a small Terraform-managed redirect Lambda. HTML paths receive explicit one-hop redirects only after their destination is verified. Existing API routes remain functioning compatibility endpoints until each consumer is updated because API clients may not safely preserve authorization across a cross-host redirect.

The redirect Lambda uses a generated explicit path map, preserves query strings, emits `301` for GET/HEAD HTML, and uses `308` for non-GET only after client tests prove method/body/auth behavior. Unknown paths are logged without PII and return a real `404`, not a homepage redirect.

## Route cache and canonical contract

One versioned code-owned registry classifies every Django route. It generates or is consumed by
Django cache-header tests, Terraform policy assertions, and deployed smoke expectations; CI fails
for an unclassified route or adapter disagreement. Unlisted routes are private/disabled, not
implicitly public.

| Route class | Initial examples | Edge TTL and stale policy | Browser policy | Shared-cache key |
| --- | --- | --- | --- | --- |
| Fingerprinted static | Versioned `/static/` filenames | 365 days; no stale error object | `public, max-age=31536000, immutable` | Normalized path plus CloudFront-normalized gzip/Brotli only |
| Stable release asset | Code-owned active-release assets without a fingerprint | 24 hours; invalidate on activation | `public, max-age=3600` | Path plus normalized encoding |
| Editorial detail | Approved article, podcast, Person, book, docs, FAQ, and wiki details | 600 seconds; stale-if-error at most 24 hours | `max-age=0, must-revalidate`; ETag/Last-Modified | Canonical path plus normalized encoding; no query |
| Public hub/feed/sitemap | Approved hubs, feeds, sitemap, and explicit public JSON feeds | 300 seconds; stale-if-error at most 1 hour | `max-age=0, must-revalidate` | Canonical path; exact normalized positive selector only where registered (`season` for Podcast) |
| Public course/event catalog or detail | Anonymous-stable catalog/detail pages only | 60 seconds; stale-if-error at most 5 minutes | `max-age=0, must-revalidate` | Canonical path; exact allowlisted pagination only |
| Code-owned permanent redirect | Explicit public alias/redirect manifest only | 24 hours | `public, max-age=300` | Normalized source path; query follows the redirect contract |
| Public 404 | Clean credential-free, query-free unknown `GET`/`HEAD` | 30 seconds; no stale-if-error | `max-age=0` | Normalized path |
| Search or arbitrary query | Search and unlisted filters | Disabled | `private, no-store` | None |
| Private/dynamic | Accounts, Studio, admin/cadmin, learner, onboarding/Slack, registration/management, preview, export, and authenticated/private APIs | Disabled, including error caching | `private, no-store` | None |
| Operational | Health/readiness/metrics, webhooks/callbacks, jobs/providers | Disabled | `private, no-store` or an explicit operational equivalent | None |
| Unsafe/error | Unsafe methods; 400/401/403/405/409/429/5xx; or responses containing `Set-Cookie`, `private`, `no-store`, `Vary: *`, CSRF, identity, PII, or capability state | Disabled | `no-store` | None |

The initial production rollout opts in successful query-free HTTPS apex HTML
and stable public images for 60 seconds at the edge. The route class still
comes from the registry and the edge may deploy a narrower path allowlist.
Credential-bearing requests bypass lookup. An explicit private, no-store,
or no-cache response, a response cookie, or an unsupported Vary field
prevents opt-in. The class-specific TTLs above describe the broader policy.

Only `GET` and `HEAD` are eligible in public classes. All policies retain `min_ttl = 0`, so an
origin/edge no-store decision wins. CloudFront does not cache a new origin error merely because a
successful object exists. Stale-if-error serves only a previously cached anonymous public
representation within the class bound, never registration or other time-sensitive/private state.

Positive caching does not normalize or redesign public URLs. The cached representation carries the
same production canonical, robots directives, structured data, headings, content, links, and assets
as a miss. `robots.txt` and sitemap remain explicit versioned public outputs: production exposes the
accepted crawl/sitemap contracts, while development disallows crawling and exposes no production
sitemap. Neither robots nor cache status is an authorization control.

## Query and poisoning rules

- Static, detail, feed, and sitemap cache keys contain no query parameter. A named hub may allow
  one exact registered positive-integer selector; Podcast allows only normalized `season`. Since
  `643ea32` (#196), a raw query is split before any grammar reads it: the parameters a hub actually
  selects on are kept — a duplicate, empty, overlong, out-of-range, or malformed selector still
  becomes no-store or a safe 400 — and every other parameter, including former `page` and unknown
  or tracking keys, is dropped, never reflected or forwarded, so a tagged URL collapses onto the
  clean canonical, never an unbounded variant. The whole raw string stays length-bounded.
- Known tracking keys may be removed by one safe canonical `GET`/`HEAD` redirect. They are not
  reflected or forwarded while absent from the key. `643ea32` (#196) records why no allowlist of
  tracking parameters exists: every tool invents its own, so a list of the ones we happen to know
  would just move the breakage to the next vendor. Dropping every non-selector parameter is the
  allowlist-free form of the same not-reflected, never-a-variant intent. Search text and arbitrary
  filters are not cached in the MVP.
- Host, User-Agent, Referer, Accept-Language, CloudFront country, `X-Forwarded-*`, viewer-supplied
  internal headers, and arbitrary cookies are not public cache-key inputs. Accept-Encoding uses
  CloudFront's gzip/Brotli normalization rather than raw viewer values.
- Cacheable origin requests receive only the per-class allowlist. Duplicate headers/query keys,
  alternate Host, encoded separators, path normalization, omitted-but-forwarded values, conflicting
  cache directives, and compression variants have poisoning tests and fail safely.
- A permanent redirect is cacheable only from the explicit manifest and still obeys its approved
  query preservation/removal rule. Preview/management tokens and private query variants are never
  redirected through or stored in a public object.

## Link preservation

Rendered pages must keep their references resolvable: relative links against the current page,
root-relative links against `datatalks.club`, heading fragments against the IDs the page emits,
wiki chips and citations against wiki, podcast, book, and person targets, people references by
stable `short` identifier, and assets against their stable public path. External destinations are
never rewritten, including their query parameters.

The dedicated cross-site link checker was part of the deleted compatibility machinery. Link
behaviour is now held by the tests of the pages that render the links.

## Development and preview behavior

Every response from `web.dtcdev.click`, content previews, and unpublished course/cohort pages must:

- include `X-Robots-Tag: noindex, nofollow`;
- allow crawlers to read the development response and see its `noindex` header;
- expose the production-origin root and section sitemap structure for parity inspection without
  submitting it to crawlers;
- use the corresponding `https://datatalks.club/...` canonical for a production-equivalent public page;
- require authentication for private previews and never expose preview tokens to analytics or logs.

## Cutover monitoring

There is no compatibility monitoring middleware; the request-level canonical/contract event
emitter was deleted with the rest of that machinery. Cutover monitoring is operational, from
access logs and Search Console:

- `404`, `410`, `5xx`, and redirect volume;
- crawler traffic and sitemap fetches;
- top landing-page response time;
- Search Console coverage, crawl, indexing, and structured-data changes;
- changes in organic entrances and ranking pages, interpreted separately from seasonal traffic.

## Acceptance criteria

- Every route rule above is exercised by a test that requests the route.
- Every intentional change to a route has an owner, a reason, and a test.
- Development and previews are demonstrably non-indexable.
- The generated route registry agrees across Django, Terraform assertions, and smoke tests; an
  anonymous public miss/hit preserves the same canonical/robots/sitemap contract.
- Query, header, cookie, encoding, redirect, 404, unsafe-method, and origin-error tests prove that
  only the exact public classes above create bounded cache objects.

## Historical registration-total representation

The checked canonical event detail `/events/<positive-public-id>/<current-title-slug>` may show one exact, unrounded, non-negative
integer as `N registered` when the events query reports complete accepted coverage. The event hub,
sitemaps, structured data, search, caches, and every other public surface omit the total. They also
omit provider splits, source/mapping state, external event identifiers, and all attendee identity.
Review-required, source-missing, quarantined, or incomplete evidence is omission, never an inferred
zero. `registered` is not attendance evidence.

Activating, replacing, rolling back, or invalidating a contribution increments the event's public
total revision and commits one durable invalidation intent for the exact canonical detail path,
coalesced by canonical event plus revision. Until #109 proves anonymous cache isolation and the
invalidation provider, any event detail carrying a total is `no-store` with zero browser/shared
TTL. The detail remains canonical, indexable in production, and contains no total in JSON-LD.
