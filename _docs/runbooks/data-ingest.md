# Data ingest, by source

Every place data enters this repository, what brings it in, and what happens to it
next. Written to be run from at 2am without asking anyone a question.

Issue #310 (*Consolidate every data ingest into one clear set of prod scripts*) is
the work this describes. `scripts/prod/` and the explicit runners
`scripts/content.py` and `scripts/production_data.py` own the operational entry points;
the root Makefile contains only local development lifecycle commands.

Counts were measured on `main` on 2026-09-03 and re-checked on 2026-09-05. The
2026-09-05 pass re-measured the CMP export, the `aisl` export, event identity,
content and new-event discovery, and the provider registration exports; a figure it did
not re-measure says so where it appears rather than implying a fresh count.
Where a number is asserted by code, the assertion is cited so you can re-check it.

---

## 1. How to read this

### The three places data can be

Every question in this document is really "which of these three is it in?", so
they are named once here and used with these meanings throughout.

| Term | What it is |
| --- | --- |
| **Source** | Where the data actually lives and is authored, upstream of us: a Luma export, the CMP production export, `DataTalksClub/content`, a course repository, the retired legacy site. We do not serve it and mostly cannot write to it. |
| **Staging** | `~/prod/dtc-data/content-staging/` (outside this repository; it lived at `temporary/content/` inside it until 2026-09-11). Source data after review and processing, already in the shape the production database wants. Nothing serves it, nobody authors in it, and it is deleted once production is ingested. Its only purpose is to be pumped into prod. |
| **Production database** | The target. Every public page reads it and nothing else. |

Work moves in one direction: **source → staging → production database.** A thing
that reads staging on a public request is a bug, and a thing that reaches past
staging into a source at request time is a worse one.

> **A naming leftover.** `~/prod/dtc-data/content-staging/public_projection/` is staging. It is
> called a *projection* because it once was one: the site read those JSON files
> on every request, and "projection" named a read model served directly. Nothing
> has served them since the database cutover. Read "projection" as "staging"
> wherever it appears as a *noun for the files*. The scripts that built it
> (`scripts/projection_build/`, `scripts/build_public_projection.py`) are deleted;
> the files under `public_projection/` are frozen and nothing rebuilds them.
> Events no longer go through one: `import_events.py --source` reads the legacy
> `_data/events.yaml` directly (§8, §14.7).

### Three things that decide how a source behaves

Three things decide how a source behaves, and they are independent of each other.
Confusing them is the main way this goes wrong.

**Sync model** — how the data gets here.

| Model | Meaning |
| --- | --- |
| **Continuous** | Upstream keeps changing; a push or a scheduled pull re-ingests it. Re-running is the normal case. |
| **Pinned build** | Upstream is read by an offline build script at a *pinned revision*. The output is committed. Re-running requires the pinned checkout. |
| **One-time** | Frozen history, read once at migration. Re-running is safe but nothing upstream moves. |

**Serving path** — how a visitor's page is produced.

| Path | Meaning |
| --- | --- |
| **Database** | A view queries Django models. Every public content page is this. |
| **Object store** | A database row names the bytes; the bytes come from the public media store. |
| **Unused** | Ingested into the database, but no view resolves anything through it. |

A fourth value, **JSON projection** — a view reading a checked-in JSON file with
no database involved — was removed from this table. No source has been served
that way since the database cutover, so a row in §2 never carries it.

**Fate** — where the owner has ruled it should end up.

| Fate | Meaning |
| --- | --- |
| **Push-synced** | Moves to `DataTalksClub/content`; a push there syncs it into our database. |
| **One-off export** | Extracted once, frozen into our database, never re-synced. |
| **Already fine** | Correct as it stands. |
| **Undecided** | No ruling yet. Listed so it cannot be missed. |

> **The single most important fact in this document.** Every public content page is
> served today from the **database**. The `content/` app's pipeline —
> `ContentSource`, `ContentRelease`, `ContentDocument`, `ContentRelation`,
> `ContentAsset` — is live at both ends: the `scripts/prod/` importers write it and
> a public request reads it. `content/public_data.py`, the module that used to
> reassemble those rows into the old projection dictionary, is deleted;
> `content/catalogue.py`, `content/docs_reader.py`, `content/wiki_reader.py`,
> `content/faq_data.py`, `content/article_faq.py` and `events/queries.py` are the
> readers now. §9 lists
> every surface.
>
> **So an importer is the right tool for every source below**, and the missing piece
> is never the *read* side. Where a source is still a gap, the gap is either a
> *reproducer* — something that rebuilds its staging file from upstream — or
> continuous re-ingest. It is never a page that cannot read a database row.
>
> *(Until the database cutover this paragraph said the exact opposite, and was
> right. If you are holding a quotation of it, this is the correction.)*

---

### Running anything against production

Production imports, syncs and backfills run in their **own container** through
`deploy/oneoff.sh`, never with `docker exec` in the production web container. A
process exec'd into web shares its 1 GiB memory limit with Gunicorn (it starves the
site under load) and is SIGKILLed with exit 137 when the next rolling deploy stops
that container; both happened on 2026-12-05
(`_docs/runbooks/zero-downtime-deploys.md`). The runner starts a labelled container
from the serving image and runtime environment, with its own memory limit and no
proxy route, so a deploy leaves it running:

```bash
deploy/oneoff.sh run --name luma-registrants \
    --input ~/prod/dtc-data/registrants/luma.csv \
    -- python scripts/prod/import_event_registrants.py \
       --deployment-target website-production --allow-production-write website-production \
       --luma-source /oneoff/input/luma.csv
deploy/oneoff.sh status                 # running / exit code per job
deploy/oneoff.sh logs <job>             # follow output.log
```

Each `--input` (file or directory from `~/prod`) is copied to the host and mounted
read-only at `/oneoff/input/<basename>`; nothing is staged in the repository. A
command that reads stdin is given its file as an `--input` instead. Short read-only
checks may still use `docker exec`; anything that writes or runs for more than a
minute uses the runner.

## 2. Source index

| # | Source | Sync model | Serving path | Fate |
| --- | --- | --- | --- | --- |
| 1 | Course repositories (3) | **Continuous** | Database | Already fine |
| 2 | `DataTalksClub/content` | Pinned build | Database | **Push-synced** |
| 3 | `DataTalksClub/podwiki` | Pinned build | Database | Stays at podwiki |
| 4 | `DataTalksClub/faq` | Pinned build (no builder) | Database | Stays at faq |
| 5 | `DataTalksClub/docs` | Pinned build (no builder) | Database | Undecided |
| 6 | `DataTalksClub/course-management-platform` (specs) | Pinned build | Unused | Undecided |
| 7 | Legacy site — people | Pinned build | Database | **Push-synced** |
| 8 | Legacy site — events | Pinned build | Database | **One-off export** (done) |
| 9 | Legacy site — author images | Pinned build | Object store | **One-off export** → CDN |
| 10 | Legacy site — article FAQ | Pinned build | Database | **One-off export** (done) |
| 11 | CMP export — course content | One-time | Database | One-off export |
| 12 | CMP export — learner data | One-time | Database | One-off export |
| 13 | `zoomcamp-scoring` (pre-2024) | One-time | Database | One-off export |
| 14 | Event identity manifest | One-time | Database | One-off export |
| 15 | Event description bridge | One-time | Database | One-off export |
| 16 | Luma event registrants | Refreshable export | Database | Explicit protected import |
| 17 | Eventbrite event registrants | One-time | Database | Explicit protected import |
| 18 | Public media objects | Hydrate/publish | Object store | Already fine → CDN |
| 19 | Sponsors | **No source** | Database | Undecided |
| 20 | Testimonials | Migration seed only | Database | Undecided |
| 21 | `rds-aisl_prod` — second production database | **Not addressed** | — | **Undecided** |
| 22 | Project gallery repository enrichment | One-time | Database | One-off export |
| 24 | Academy session signups (Hireable With AI) | One-time | Database | Explicit protected import |
| 28 | Event → course cohort mapping, external Q&A link cleanup | One-time | Database | Explicit protected import |

Sources 3–6 are separate upstream repositories that the owner's original list
folded into "`DataTalksClub/content`". They are not in that repository and never
were. Sources 19–21 have no ingest at all.

---

## 3. Continuous: course repositories

**What it is.** The curriculum — courses, cohorts, modules, units, homework,
questions — authored in the course repositories themselves.

| | |
| --- | --- |
| **Upstream** | `DataTalksClub/ai-dev-tools-zoomcamp`, `llm-zoomcamp`, `machine-learning-zoomcamp`, each with a `course.yaml` at its root |
| **Repository list** | Registered `ContentSource` rows. `content_sync/course_repository_sources.json` is only how a fresh database gets its first rows |
| **Ingest** | `content_sync/course_repository_ingest.py` — one implementation, two transports |
| **Transport A** | Signed GitHub push webhook → `api/views/course_repository_webhooks.py` → durable job `content_sync.course_repository_sync.import_commit` |
| **Transport B** | `scripts/prod/sync_course_repositories.py` (`--from-disk` for offline) |
| **Writes** | `courses` app: `Course`, `Cohort`, `Module`, `Unit`, `Homework`, `Question`, plus `CourseCurriculumImportRun` bookkeeping, via `courses/services/curriculum_import.py` |
| **Volume** | 20 modules / 181 units across the three repositories |
| **Idempotency** | Safe. Transactional projection keyed on `source_content_id`; an import run is recorded |
| **Bootstrap** | Needs `migrate` and registered `ContentSource` rows first; then yes |
| **Serving** | **Database.** `/courses` and the lesson/unit pages query `courses` models |

`mlops-zoomcamp` and `stock-markets-analytics-zoomcamp` are deliberately absent —
they have no `course.yaml`, so neither transport can ingest them.

**This is the only genuinely continuous content ingest in the codebase, and it is
the model every other source should be measured against.** Both transports
converge on one function, the repository list is data rather than a hardcoded
list, and the ingest is transactional. See §10.

Ordering: `migrate` → `uv run --frozen python scripts/content.py sources` →
`uv run --frozen python scripts/content.py checkouts` (the only networked step) →
`uv run --frozen python scripts/content.py pull`.

### 3.1 Projects and review criteria sets from `cohort.yaml`

A schema-2 `cohort.yaml` may declare `review_criteria:` (paths to criteria-set YAML
files inside the cohort directory, community-base `parse_criteria_set` format, slug
namespaced per course because `ReviewCriteriaSet.slug` is global) and `projects:`
(`slug`, `title`, optional `module` placement and `description` Markdown path,
`submission_due`, `review_due`, `peers`, `criteria_set`). The same ingest upserts
`ReviewCriteriaSet` rows and `courses.Project` rows keyed by (cohort, slug): a re-import
refreshes title, description, deadlines, peers, criteria set and module placement, and
never deletes a project or touches its state, submissions or reviews. Parser:
`content_sync/course_repository_v2.py`; import: `_import_cohort_projects` in
`courses/services/curriculum_import.py`.

A `homework:` entry with only `module` (no `source`) places the module in the cohort
with no homework. LLM Zoomcamp 2026 uses it for modules 6 and 7, which ran without
homework; their drafts sit in the repository's `future-homework/` directory. A
repository homework the cohort stops binding is deleted on the next pull, unless
learners submitted it (`protected_homework_removal`).

A choice question (`multiple_choice`, `checkboxes`) may declare `answer_type: any`
and no `answer`: an ungraded survey choice, as CMP ran MediaGen Homework 1's
"Which GPU did you run on?".

A question may declare `lesson: <lesson-slug>`: the slug of a lesson in the module
the homework closes. On a course with `Course.embedded_homework` on, the question then
also renders on that lesson page (the text stays on the one `Question` row); every
question renders on the cohort-free `/courses/<course>/<module>/homework` page. An
anchor naming no lesson of that module rejects the pull (`question_lesson_unknown`);
archive and legacy-modules homework import anchors as unset.

A `projects:` entry with only `slug` and `module` is a *placement*: the attempt was
created by the CMP content import, which keeps owning its title, deadlines, peers and
criteria, and the repository only places it in a shared module (`Project.shared_module`).
A placement for an attempt the database does not have yet is counted as
`project_placements_pending` and skipped, so order the CMP import first on a fresh
database and re-pull the repository afterwards.

### 3.1a Course-page fields

The same ingest fills the course and module page fields the repository owns:

- `course.yaml` `instructors` (name, optional url) and `weekly_commitment` go to
  `Course.instructors` and `Course.weekly_commitment`; an absent key keeps the stored
  value.
- Lesson frontmatter `video_duration_seconds` goes to `SharedLesson.video_duration_seconds`.
  It is written by zoomcamp-ops `scripts/lesson-metadata/fill_video_durations.py`.
- Each root module `README.md` is parsed at import (`content_sync/module_overview.py`)
  into `SharedModule.overview_intro_markdown`, `overview_parts` (lesson groups with each
  lesson's description), `overview_sections`, `workshop_recordings`, `community_notes`
  and `code_url` (the README `Code:` link, else the module's `code/` directory, as a
  GitHub URL on the synced branch). A lesson's README description is its
  `SharedLesson.summary`. Relative links other than lesson links are stored as absolute
  GitHub URLs; lesson links stay `NN-slug.md` for the renderer to map to routes.

### 3.2 Converting a running legacy cohort: MediaGen 2026 production cutover

`production-ai-agents-generative-media-2026` (legacy until 2026-11-25) moves to the
schema-2 format: the repository `DataTalksClub/production-ai-agents-for-media-generation`
now carries `course.yaml`, module manifests, `cohorts/2026/cohort.yaml` (homework 1–3,
the `mediagen-capstone` criteria set, project attempts 1 and 2) and per-module
`homework.yaml`. Rehearsed locally on a copy of the prep dataset; production is not
done yet. Run in this order against production only when the owner schedules it:

1. Deploy the site at or after the commit that adds `courses.0040_project_shared_module`
   and run `migrate`.
2. Register the repository as a content source (stable id
   `production-ai-agents-generative-media`, owner `DataTalksClub`, repository
   `production-ai-agents-for-media-generation`, branch `main`) with
   `manage.py register_course_repository ... --enabled`, then pull it once
   (`scripts/prod/sync_course_repositories.py --stable-id production-ai-agents-generative-media`)
   or let the push webhook do it. Expected counts: 1 cohort, 4 shared modules,
   19 lessons, 3 homework, 27 questions, 1 criteria set, 2 projects. The cohort becomes
   `curriculum_format=shared`; `visible` and `requires_registration_approval` are kept.
   A cohort with no `description` yet gets the derived schema-2 text
   ("<course title> 2026 cohort."), as every schema-2 cohort does; a stored
   description — the curated CMP one included — is left as it is. The cohort
   page skips that derived text (`is_derived_cohort_description`) when it
   resolves its lede, and falls back to the family outcome.
3. Take a fresh CMP export that includes the cohort's Homework 1 — see "Taking a
   fresh export" under §12 (the RDS SnapshotExport stopped on 2026-10-22; the
   Contabo backup conversion is the current path).
4. On a copy of production first: `scripts/prod/import_cmp_content.py` for the export.
   The CMP homework slugs (`module1`..) match the repository slugs, so the CMP rows pair
   with the repository rows by slug. Check the summary for the cohort: no new questions
   on `module1` (questions reconcile by text and order). The repository's Homework 1
   now asks questions 3-5 with CMP's exact wording and options (multiple choice,
   `answer_type: any`, commit `00e18f8` in the course repository), so all seven pair.
   If new questions appear anyway, align the repository prompts with CMP's text and
   re-pull: the pull gives a CMP-created question learners answered the repository's
   identity when its text, type, options and points match exactly, instead of creating
   a duplicate beside it.
5. `scripts/prod/import_cmp_learners.py`, then `scripts/prod/import_cmp_learner_history.py`
   against the same database. Compare the Homework 1 submission count with CMP's and
   open the homework as an affected learner (impersonation in Studio, not their
   password): the stepper's Review & submit step shows the accepted CMP answers.
6. Only then point learners at the site for Homework 2 (closed until the owner opens
   it) and the capstone (attempt 1 due 2027-01-15, review by 2027-01-22; attempt 2 due
   2027-01-29, review by 2027-02-05).

---

## 4. The projection: sources 2–10

Nine sources feed one build script and one set of committed JSON files. They are
described together because they share a failure mode: **the build is a single
offline script that requires five pinned checkouts simultaneously, and nothing
runs it automatically.**

### The builder (deleted)

> **Removed.** `scripts/build_public_projection.py` no longer exists (its parsing
> helpers moved into `content/`; the editorial collections sync straight into the
> database, §4 item 5). What follows describes how the frozen files under
> `~/prod/dtc-data/content-staging/public_projection/` were built; line references
> are to the deleted script. New and changed events come from `import_events.py
> --source` (§14.7), not from a rebuilt `events.json`.

`scripts/build_public_projection.py` (~3,200 lines). Required three roots:

```
uv run --frozen python scripts/build_public_projection.py \
    --content-root     <DataTalksClub/content     @ 1375c506…> \
    --legacy-main-root <datatalksclub.github.io   @ ee43d3fa…> \
    --wiki-root        <DataTalksClub/podwiki     @ 988b79d0…> \
    --output ~/prod/dtc-data/content-staging/public_projection
```

Each root is verified at `scripts/build_public_projection.py:187-196` (`_verify_checkout`):
`.git` present, HEAD exactly the pinned revision, matching `origin`, clean tree.
A missing or moved checkout is a hard failure, not a warning.

`--mode preferred` (the default and the accepted mode) takes articles, podcasts and
books from `--content-root`. `--mode fallback` takes them from the legacy repo
instead; it is **not accepted** (`manifest.json` → `selection_rule.fallback_promoted: false`).

**No general runner invokes this script.** It is referenced from
`.github/workflows/content-update.yml` and the runbooks only. A full rebuild is
currently **not reproducible** — see issue #253 and §11.

### What it writes

`~/prod/dtc-data/content-staging/public_projection/` (outside this repository since 2026-09-11,
formerly `temporary/content/public_projection/` and committed), ~37 MB excluding media:

| Artifact | Records | Source |
| --- | ---: | --- |
| `articles.json` | 55 | `content` repo `articles/*.md` |
| `podcasts.json` | 203 (201 transcripts) | `content` repo `podcasts/*.yaml` |
| `books.json` | 98 | `content` repo `books/*.yaml` |
| `people.json` | 438 | **legacy** `_people/*.md` |
| `events.json` | 421 | **legacy** `_data/events.yaml` |
| `media.json` | 1,253 | `content` repo images + **legacy** `images/authors/` |
| `wiki.json` | 282 | `podwiki` `_wiki/*.md` |
| `wiki_graph.json` | nodes/links | `podwiki` `graph/graph.json` |
| `wiki_search.json` | corpus | `podwiki` `search/search-corpus.json` |
| `courses.json` | 12 | CMP `scripts/production_like_course_specs.json` |
| `editorial_route_migration.json` | 7 keys | derived — legacy URL → canonical redirects |
| `podcast_platforms.json` | 4 | `scripts/podcast_platforms.json` (in-repo) |
| `manifest.json` | — | counts + per-artifact SHA-256 + `tree_sha256` |

`courses.json` is imported into `ContentDocument` with the rest of the catalogue
but **no view reads it** — `/courses` is database-served. It is ballast (§12 item
13).

### Integrity at runtime

**The startup digest check is gone, and nothing replaced it.** `content.E002` no
longer exists: the catalogue is database rows, so there is no file for a system
check to digest. `content/public_data.py` itself is deleted; `content/catalogue.py`
reads the active editorial release and caches each kind on the release id
(`_records`, `lru_cache(maxsize=64)`), so the cached answer follows an import. A
database with no active release returns an empty collection rather than refusing
to boot, because an absent catalogue is a normal state. `content/apps.py`'s remaining checks
(`content.E003`–`E005`, `content.W001`) cover only the media store.

The consequence for an operator: a hand-edit under `~/prod/dtc-data/content-staging/` is not
caught at boot. It is caught by `uv run --frozen python scripts/ci.py content-update-check`, and by the importers
themselves — each refuses a reviewed file whose declared counts, digests or pinned
revision do not match. Somebody has to run them.

### Per-source detail

**2 — `DataTalksClub/content`** @ `1375c506…`, tree `1537664d…`, CI run pinned.
Supplies articles (55), podcasts (203) and their transcripts (201), books (98), and
post/podcast/book images. Path allowlist and accepted counts are declared in
`content_sync/dtc_content/contract.py`. Fate: **push-synced** — this is the
repository everything editorial is moving to. §10 says how.

**3 — `DataTalksClub/podwiki`** @ `988b79d0…`. Supplies `wiki.json` (282),
`wiki_graph.json`, `wiki_search.json`, and 14 wiki assets. Read at
`scripts/build_public_projection.py:2154, 2163, 2164` and `_write_wiki_assets` (2725).

Note the direction, which is easy to get backwards: **the legacy `/podwiki/` mount
redirects away (native `/wiki` pages, or the GitHub Pages archive for the 407 course-wiki
notes and the skill page that were never imported -- the `wiki_course_archive` row the
podwiki sync writes from `_course_wiki/` and `skills/`; see spec 02), but `/wiki` is served
by this application** from that projection — `content/public_urls.py:213-228` routes the
hub, detail, search corpus, graph, special pages, feed, sitemap, robots and assets.
Owner ruling: **the wiki source stays in podwiki.** The serving stays ours.

**4 — `DataTalksClub/faq`** @ `b87a7cd8…`. `scripts/prod/import_faq.py`, which used to
import a reviewed `faq_projection.json` snapshot into `ContentDocument`, is gone:
`content/faq_data.py` reads `content.models.SyncedDocument` rows now, written by the
live `community_base.content_sync` engine's `dtc-faq` parser (`manage.py sync_content`
against a real checkout, or its webhook) — 6 courses, 70 sections, 1,401 questions, 99
assets, same as before. Served at `/faq/` by `content/review_views.py` via
`content/faq_data.py`, from the database. Owner ruling: **FAQ stays where it is.**

**5 — `DataTalksClub/docs`** @ `3f23e006…`. `scripts/prod/import_docs.py`, which used
to import a reviewed `docs_projection.json` snapshot into `ContentDocument` and
`ContentAsset`, is gone: `content/docs_projection.py` reads
`content.models.SyncedDocument` rows now, written by the live
`community_base.content_sync` engine's `dtc-docs` parser — 106 pages, 39 images, same
as before. Served at `/docs/` by `content/review_views.py`, from the database.

**Symlinks in an editorial checkout (issue #462).** `manage.py sync_content` fails closed on
symlinks, in both the `--from-disk` checkout and the GitHub tarball path, with one
exemption: a symlink inside a top-level dot-directory (the first path segment starts with
`.`, as in the `.claude/skills -> ../.agents/skills` link that `DataTalksClub/faq` and
`DataTalksClub/docs` track) is agent tooling no parser reads, so it is skipped, never
followed, and left out of the manifest and `max_files`. The sync still finishes `success`
and records each skipped path in `SyncLog.warnings` as `Ignored symlink outside content:
<path>` (at most 20, then a count). Any other symlink — a content file such as
`faq/x.md -> …`, an `images/` link, a top-level link, or one in a nested dot-directory like
`faq/.hidden/` — still fails the sync with `Symlink is not allowed: <path>`; that is a
content-repository defect to fix upstream, not something to work around here. The rule
ships in `community-base` v0.5.29 (`content_sync/README.md`).

**6 — `DataTalksClub/course-management-platform`** @ `98a23528…`. Two unrelated uses:
`scripts/production_like_course_specs.json` is pinned from it and produces
`courses.json` (unused, above) and seeds the local catalogue; and
`scripts/sync_course_platform.py` syncs *application code* from it against the
768-row ledger `_docs/adoption/course-platform/copied-files.tsv`. The code sync is
not data ingest and is out of scope here.

**7 — legacy `_people`** → `people.json` (438). Read **unconditionally in both
modes** at `scripts/build_public_projection.py:1721`. This is the largest remaining
editorial dependency on the legacy repository. Fate: **push-synced** — `_people`
moves to `DataTalksClub/content`. It has not moved yet.

A profile whose text this site must own, because the same `_people` file also builds the old
live site, has an override in `content/sync_parsers/people_overrides/<slug>.md`. The people
parser replaces that profile's summary and body with it and records its page title
(`seo_title`), then writes the result to the database like any other profile. Today only
`alexeygrigorev` has one. A `dtc-main-site` sync picks it up because the stored checksum
covers the legacy file and the override together.

**8 — legacy `_data/events.yaml`** → read directly by
`scripts/prod/import_events.py --source <datatalksclub.github.io checkout>` (§14.7):
new entries become events, an entry moved to another day reschedules its event, and
a recording the file adds is appended to the event's materials. No intermediate file.
The first 421 entries were exported once into `events.json` (frozen, with the
description-bridge descriptions the file itself never had); `import_content()` still
replays that file as the empty-database bootstrap (§14.2). The builder that wrote it,
`scripts/build_public_projection.py`, is deleted.

**9 — legacy `images/authors/`** → 438 of the 1,253 `media.json` records, copied by
`_copy_people_media()` (`scripts/build_public_projection.py:2837-2846`). Fate:
**one-off export to the CDN**; see §7.

**10 — legacy `_data/faqs/*.yml`** → the article catalogue in `ContentDocument`,
read by `content/article_faq.py`. 10 blog articles ended with an FAQ accordion
whose pairs lived in the legacy site's data files, not in the article Markdown;
159 Q/A pairs. The former `content/article_faq.json` capture and its builder
`scripts/build_article_faq.py` are both deleted.
Fate: **one-off export, and it is already done** — the capture is committed and the
pages render from it.

> This article FAQ is **not** the same thing as source 4. Source 4 is the course
> FAQ at `/faq/` from `DataTalksClub/faq`. Source 10 is ten accordions at the
> bottom of ten blog posts. They share a word and nothing else.

---

## 5. The `datatalksclub.github.io` dependency, exhaustively

The owner's position, in their words: *"for now it's okay to take some content from
there. but some is one-off export and some (articles etc) goes to the content
repository and synchronized from there on push."* Taking content from the legacy
repo in the interim is acceptable. **A source with no declared fate is not.**

### 5.1 The headline

**The legacy repository is never read at Django request time.** Every page is
served from the database. There is exactly **one** non-offline read path, and it
is a script an operator runs, not a view.

**If `datatalksclub.github.io` disappeared right now, no visitor would see any
change.** What breaks is *rebuilding*, and one specific operational task.

### 5.2 Every read, classified

Reads that **take content** (fate required):

| # | Location | Reads | Supplies | If the repo vanishes today |
| --- | --- | --- | --- | --- |
| a1 | `scripts/build_public_projection.py:1721` | `_people/*.md` | `people.json` (438) | Pages fine (committed). **Rebuild fails** at `:2941` |
| a2 | `scripts/prod/import_events.py` `--source` (§14.7) | `_data/events.yaml` from a local checkout | new events, moved dates, recordings; the 421 frozen `events.json` records stay the bootstrap | Pages fine. New entries stop arriving |
| a3 | `scripts/build_public_projection.py:2846` | `images/authors/*` | 438 `media.json` records | Pages fine *if already hydrated*. See a5 |
| a4 | *(retired)* | `_data/faqs/*.yml` | the article FAQ, 10 articles / 159 pairs | Nothing. `scripts/build_article_faq.py` and the `article_faq.json` capture are both deleted; the pairs live in the article catalogue and are read from the database |
| a5 | `content/media_tooling.py` `_read_from_github` | `raw.githubusercontent.com/.../images/authors/*` over HTTPS | 438 author images | **Only under an explicit `--source github`**, which then breaks. See below |
| a6 | `build_public_projection.py:1385, 1541, 1556, 1641, 3078` | `_posts`, `_podcast`, `_books`, `images/**` | articles, podcasts, books, media — **`--mode fallback` only** | Nothing. Fallback is not accepted |

**a5 is the only read that still wants the legacy repository at run time**, and
`.local-media/public/` is gitignored (`.gitignore`, `git ls-files`
returns 0 files). 438 of the 997 media records carry
`"repository": "DataTalksClub/datatalksclub.github.io"` in their provenance.

`sync_public_media_hydrate.py` no longer defaults to `--source github`: the flag is
required, and with no source the command refuses (exit `2`) and names what each source
needs instead of downloading 997 objects, 438 of them from the legacy repository. So:

- Production with `PUBLIC_MEDIA_STORE_BACKEND=s3` — **unaffected**, images come from the bucket.
- CI with `PUBLIC_MEDIA_STORE_BACKEND=memory` — **unaffected**.
- A fresh developer clone, or a re-hydration of the S3 bucket, must name its source:
  `--source checkout` against local clones (`content/media_tooling.py` parses
  `--checkout DataTalksClub/datatalksclub.github.io=/path`), or `--source store` from
  an already-hydrated peer or the bucket. `--source github` still exists and still
  reaches the legacy repository; it is the only network route to those 438 objects
  while the bucket is not yet the origin of record.

Closing this the rest of the way means the CDN bucket becomes the origin of record —
§7 — after which `--source github` has no remaining purpose.

Reads that are **provenance assertions only** — they compare strings inside reviewed
JSON and never touch the repository or the network. They still *pin* us to the legacy
repo's name, so rebuilding any of these records from a different upstream requires
editing these constants first. They are build- and import-time checks now, not the
boot-time refusal this table used to describe:

| # | Location | Asserts |
| --- | --- | --- |
| a7 | *(retired)* | the startup claim check ran as `content.E002`, which no longer exists — see **Integrity at runtime** above. The provenance still travels on each record; nothing verifies it at boot |
| a8 | `content/article_faq.py` | the article FAQ is built from published documents now; what survives is the legacy Slack-URL rewrite (`_LEGACY_SLACK`, `:45`) |
| a9 | `scripts/projection_build/event_description_bridge.py` | `LEGACY_REPOSITORY`, `LEGACY_REVISION`, `LEGACY_SOURCE_PATH = "_data/events.yaml"`, source checksum. A build-time pin now, not a runtime one |
| a10 | `scripts/projection_build/event_speaker_bio_normalization.py` | `people_repository` in the committed normalization plan, which also pins the event count at exactly 421 (§12 item 8) |
| a11 | `~/prod/dtc-data/content-staging/event_identity_manifest.json` | the legacy repo as per-event provenance. Read by `scripts/prod/import_events.py`; **no migration reads it any more** |
| a12 | `content_sync/dtc_content/adapter.py:151, 879, 1203-1205`; `contract.py:13` | the `migration.yaml` **inside a `DataTalksClub/content` checkout** — not a legacy read |

Dead data, no code path:

| # | Location | Note |
| --- | --- | --- |
| a13 | `content/review_projection.json` (6 hits) | `edit_url`s pointing at `.../edit/main/_posts/...`. Loaded at startup, but **no template renders `edit_url`** — dead links in data, not on a page |

Already deleted on this branch — **verify they stay gone**: `scripts/build_pinned_legacy_sources.py`
(cloned the legacy repo into `.tmp/`), `compatibility/source_config.py`
(`PINNED_LEGACY_SOURCES`), `scripts/build_legacy_manifest.py`,
`scripts/validate_github_editorial_source_projection_inventory.py`,
`_docs/compatibility/legacy-manifest.jsonl`. Nothing live imports them. Stale on-disk
residue that is not tracked: `scripts/__pycache__/build_pinned_legacy_sources.cpython-313.pyc`,
`.tmp/legacy-compatibility-sources/`, `.tmp/legacy-main-pinned/`.

### 5.3 Redirects — not ingestion, not violations

These send a visitor to the legacy site for pages we deliberately do not host. The
owner asked for them. **Do not confuse them with the reads above.**

| Path | Status | Configured in |
| --- | --- | --- |
| `/mediakit/`, `/mediakit` | **301** | This repo — `website/urls.py:16, 46-56`. Tested by `core/tests/test_mediakit.py` |
| `/docs/`, `/faq/`, `/podwiki/` | **302** | **Not in this repo.** A CloudFront viewer-request function in `DataTalksClub/aws-infra` (`modules/django-website/edge.tf`), referenced from `deploy/development_seo_policy.py:19-32` |

There are zero `.tf` files and zero CloudFront function sources in this worktree.
The redirect behaviour is documented in
`_docs/runbooks/production-hosting-and-dns-migration.md:451-455, 798-848` — 636 URLs,
21.7% of the contract, now 302.

> **Live contradiction, flagged for decision.** Django *also* serves `/docs/` and
> `/faq/` itself (`website/urls.py:62-84`) out of the database, filled by the live
> `community_base.content_sync` engine's `dtc-docs` and `dtc-faq` parsers — sourced from
> `DataTalksClub/docs` and
> `DataTalksClub/faq`, **not** from the legacy repo. In production the CloudFront
> 302 fires first, so those Django routes are shadowed. Both facts are true and
> they point in opposite directions: either the routes are dead weight and
> should go, or the redirects should. Nobody should discover this mid-migration.
> `/podwiki` was a deliberate 404 (`conftest.py:82`) before the exact-equivalent redirects
> landed; see spec 02 "Canonical Wiki route" for the current rule.

---

## 6. Folder mapping: legacy repo → destination

Measured against `/home/alexey/git/datatalksclub.github.io`. **Two columns, and the
difference between them is the whole story**: `HEAD` is what you see if you `ls` the
checkout today; `@pin` is what the build actually reads, at
`LEGACY_MAIN_REVISION = ee43d3fa…` (`scripts/build_public_projection.py:76`),
hard-verified at `:2941`.

| Folder | HEAD | @pin | Holds | Feeds | Fate | Destination |
| --- | ---: | ---: | --- | --- | --- | --- |
| `_posts` | 55 | 55 | Article Markdown | `articles.json` (55) — **fallback only** | Push-synced | **Already in `content`** as `articles/*.md` |
| `_podcast` | 209 | 206 | Episode Markdown | `podcasts.json` (203) — **fallback only** | Push-synced | **Already in `content`** |
| `_books` | 100 | 99 | Book Markdown | `books.json` (98) — **fallback only** | Push-synced | **Already in `content`** as `books/*.yaml` |
| `_people` | 443 | **439** | Author/speaker profiles | `people.json` (438) — **read in BOTH modes** | **Push-synced** | **No destination. This is the work.** |
| `_data/events.yaml` | 429 rows | **421 rows** | Events + descriptions | `events.json` (421) — **ingest input** | **One-off export — done** | Database |
| `_data/faqs/` | 10 | 10 | Blog article FAQ pairs | `article_faq.json` | One-off export — **done** | Already captured |
| `_data/sponsors.yaml` | 1 | 1 | Sponsor list | **Nothing reads it** | Undecided — §12.7 | — |
| `_data/*` (rest) | 3 | 3 | `header`, `navigation`, `events_extra` | Nothing | Stays behind | — |
| `_conferences` | 2 | 2 | Nested multi-track agendas | **Nothing** — see below | **Undecided** | — |
| `_tools` | 2 | 2 | Open-source spotlight cards | Nothing | Stays behind | — |
| `images/` | 1,281 | 1,281 | Article/podcast/book/author media | `media.json` | **One-off export → CDN** | `dtc-website-media` (§7) |
| `assets/` | 4 | 4 | `accordion.js`, `styles.css`, `syntax.css`, `theme.js` | Nothing — pure Jekyll theme | Stays behind | — |
| `_docx` | 1 | 1 | **Only `.gitkeep`** — the folder is empty | Nothing | Drop it | — |
| `_includes` / `_layouts` / `_site` | 22 / 6 / 2,318 | — | Jekyll machinery and build output | Nothing | Stays behind | — |
| `articles.md`, `books.md`, `courses.md`, `events.md`, `people.md`, `podcast.md`, `index.md`, `slack.md`, `support.md`, `tools.md` | 10 | — | Jekyll index pages | Nothing | Stays behind | — |

`articles/`, `podcasts/`, `books/` and `images/` **already exist** in
`DataTalksClub/content` and are declared in its ingest contract
(`content_sync/dtc_content/contract.py`). **Do not re-copy them.**

**The folders with no destination anywhere are `_people`, `_data`, `_conferences`
and `_tools`.** `_people` and `_data/events.yaml` are the live ones — they are the
only reason the build still needs a legacy checkout at all.

**`_conferences` reaches no page.** Nothing constructs a `_conferences` path;
`legacy_main_root` is joined only with `_people` (`:1721`) and `_data/events.yaml`
(`:1799`). The manifest rule `conference_links_outside_slice: "omitted"` means
something narrower than it sounds: at `:1841-1849`, when an event row carries a
`link`/`youtube`/`anchor` starting with `/conferences/`, **the link is dropped** and
the event survives without it. The count is asserted at `:1891`
(`conference_links_omitted != 6`). So **6 event rows point at conference pages that
do not exist on our site**, and the two conference programme documents — nested
multi-track agendas with talks, speakers and abstracts, much richer than an
`events.yaml` row — have no destination. This needs a decision.

### 6.1 Count deltas — there is not a single silent drop

Every apparent shortfall is one of exactly three things. **None of them is a bug.**

| Pair | HEAD | @pin | Post-pin drift | `_template.md` | Editorial removal | Result |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `_posts` → articles | 55 | 55 | 0 | 0 | 0 | **55** |
| `_people` → people | 443 | 439 | −4 | −1 | 0 | **438** |
| `_books` → books | 100 | 99 | −1 | −1 | 0 | **98** |
| `_podcast` → podcasts | 209 | 206 | −3 | −1 | **−2** | **203** |
| podwiki `_wiki` → wiki | 283 | 282 | −1 | 0 | 0 | **282** |
| `events.yaml` → events | 429 | 421 | −8 | — | — | **421** |

**1. Pin drift (the largest cause).** The pinned revisions are behind their upstream
`HEAD`s by 4 people, 3 podcast episodes, 1 book, 8 event rows and 1 wiki page. Every
one is an **addition after the pin; there are zero deletions**. This is the pin doing
its job — `_verify_checkout` (`:2941-2942`) refuses to build against anything else.
It also means **the site is missing ~17 records that exist upstream today**, which is
the strongest practical argument for push-sync.

**2. `_template.md` scaffolds — deliberate.** Five across four collections. For
`_people` the filter is explicit and doubly enforced:

- `scripts/build_public_projection.py:1722-1725` — inventory assertion: raises
  `"people: public/private source inventory mismatch"` unless there are exactly 439
  `*.md` files **and** the only underscore-prefixed one is `_template.md`.
- `scripts/build_public_projection.py:1739-1740` — the exclusion itself:
  `if path.name.startswith("_"): continue`.

There is exactly **one** underscore-prefixed file, `_people/_template.md`, and it is a
Liquid scaffold (`short: {{id}}`, `picture: "images/authors/{{id}}.jpg"`) — not a
draft, not an example, a template. For `_books` and `_podcast` the exclusion happened
at *migration* time, declared in `content/migration/migration.yaml`
(`rules.templates: "legacy _template.md files excluded"`), not in the builder.

`_people` carries a second, stricter filter worth knowing: a **field allowlist**
(`bio_short, github, layout, linkedin, picture, short, title, twitter, web`) that
hard-fails on anything outside it (`:1726-1745`), plus `short == filename stem`
(`:1746-1748`) and a `picture` path pattern (`:1749-1756`). **A `_people` file with a
new front-matter field will fail the build.** Whoever moves this folder to
`DataTalksClub/content` must carry that allowlist across or the constraint is lost.

**3. Two podcast episodes removed — deliberate, under a signed manifest.**
`content/migration/podcast-removals.yaml` (`kind: podcast_guest_removal`,
`created: 2026-09-01`) records `205/203 → 203/201`, naming `_podcast/_s12e08.md` and
`_podcast/_theme-park-crowd-modeling-to-tesla-full-stack-data-engineering.md`. Both
were **already underscore-prefixed in legacy at the pin**, and the theme-park file has
no YAML front matter at all — neither was a live episode on the Jekyll site either.
They were deleted from the content repo by commit `1375c50`, which *is*
`PREFERRED_CONTENT_REVISION`. Enforced by absence in the source repo, not by a
builder filter; the builder would fail loudly at `:2470` if they reappeared.

**No `published`, `draft`, `hidden` or `status` key exists anywhere in `_posts`,
`_podcast`, `_books` or `_people`.** There is no draft mechanism to misread.

#### The contract is one migration-generation stale

`content_sync/dtc_content/contract.py` `ACCEPTED_COUNTS` says `podcasts: 205,
podcast_transcripts: 203`. `manifest.json` says `podcasts: 203, transcripts: 201`.
**Both are correct about different commits:** `ACCEPTED_CONTENT_COMMIT = e29f56ce…`
is pre-removal; `PREFERRED_CONTENT_REVISION = 1375c506…` is the commit that performed
the removals.

A second staleness in the same dataclass, and this one will bite an ingest:
`path_allowlist` declares `podcasts/*.yaml` and `podcasts/transcripts/*.yaml` (flat),
but at `1375c506…` the layout is **season-hierarchical** — `podcasts/s12/e08.yaml`,
`podcasts/s21/e01-transcript.yaml`, 24 season directories. The builder already handles
both shapes (`rglob` in preferred mode, flat `glob` in fallback — `:1440-1448`,
`:1369-1373`, `:1622-1626`); **the ingest contract's allowlist does not.** Any
push-sync built against that allowlist today would match nothing. See §12.

### 6.2 The podwiki overlap — no dual ownership

`/home/alexey/git/podwiki` also carries `_people` (441), `_books` (99) and
`_podcast_summaries` (207), which looks alarmingly like a second copy of the same
records. **It is not, and nothing needs to be reconciled.**

There are exactly four `wiki_root` joins in the builder:

- `:2154` `(wiki_root / "_wiki").glob("*.md")`
- `:2163` `wiki_root / "graph" / "graph.json"`
- `:2164` `wiki_root / "search" / "search-corpus.json"`
- `:2731` `_write_wiki_assets`, over `WIKI_PUBLIC_ASSETS = ("assets/og-default.png",)` (`:143`) — one file

**podwiki's `_people`, `_books`, `_podcast_summaries`, `_data`, `docs` and
`_extensions` are never opened.** No code constructs those paths. They are inputs to
podwiki's own Jekyll build.

The `podcast_paths`, `book_paths` and `people_paths` arguments passed into `_wiki()`
at `:3019` are **`dict[str, str]` of slug → public_path built from records we already
produced** (`:2947`, `:3011-3018`), not directory reads — the type signature at
`:2148-2150` settles it. They are used only for cross-link resolution
(`:2074-2083`), URL canonicalisation (`:2126-2134`), rejecting a search document with
an unknown `episode_slug` (`:2241`, `:2253`), and asserting the graph references
exactly 203 podcasts / 98 books / 438 people (`:2270-2293`).

**Conclusion: after the migration, `DataTalksClub/content` owns articles, podcasts,
books and people; `DataTalksClub/podwiki` owns the wiki, its graph and its search
corpus. Neither claims the other's records. podwiki's own copies stay podwiki's
business and we keep ignoring them.** No action, but the graph assertions at
`:2270-2293` mean **a change to our people/book/podcast counts requires a matching
podwiki graph rebuild**, or the projection build fails. That coupling is real and easy
to trip over.

---

## 7. Media

Settled by the owner: **images go to the CDN**, not into the content repository.

The mechanism already exists and is landed — issue #301,
`_docs/runbooks/public-media-objects.md`. `.local-media/public/` (the local hydration
root) is gitignored; Django resolves `/images/<path>` against the synced media rows
(`content.catalogue.media()` — `SyncedDocument(content_kind="media")` of `dtc-content`
and `dtc-main-site`, written by `manage.py sync_content`) and reads the object through a
pluggable store selected by `PUBLIC_MEDIA_STORE_BACKEND`:

| Backend | Use |
| --- | --- |
| `local` | Default. On-disk tree. What a developer or tester uses |
| `memory` | Deterministic offline fixture derived from the synced media records. CI. Refuses to activate under production settings |
| `s3` | Published objects from the bucket, via the ambient credential chain. No static key in the repo |

Commands: `scripts/prod/sync_public_media_hydrate.py` (materialise),
`sync_public_media_publish.py` (upload), `sync_public_media_verify.py` (check the store
against the synced media records, both directions). All three act on exactly the
records the `/images/` route serves — `content/media_store.py` `media_records()` is
`content.catalogue.media()`, with no file fallback — and take the shared target
selection: `--database .tmp/<file>.sqlite3` (a path outside `.tmp/` is refused) or
`--deployment-target website-production --allow-production-write website-production`.
A database with no synced media rows is refused with exit 2 and
`{"error": "no_synced_media_records"}`, never reported as a clean run (issue #463).

Bucket: `dtc-website-media`, 1,253 objects, ~154 MB, named in
`main/website-static/terraform.tfvars.example` in `aws-infra`. Object keys are
path-mirrored `<PUBLIC_MEDIA_S3_PREFIX>/<record_key>`, derived from the **matched
record only**, never from the request path.

**The content migration does not duplicate this work — it inherits it.** Media never
enters `DataTalksClub/content`; the 1,253 objects are already modelled as records
with per-record `provenance.checksum`.

**The reference-rewriting problem, stated plainly.** If an article moves to the
content repository while its images live in the CDN, something must rewrite the
image references. Today that something is `_article_blocks(body, media_root=...)`
(`scripts/build_public_projection.py:1409`) and `_copy_media()` (`:2743`), inside the
projection builder — it rewrites references *at build time* and records provenance
per asset. **There is no equivalent on the database ingest path.** Whatever replaces
the builder has to do this job too, and it is the least obvious part of the work.

### The rewriting surface, measured

~1,201 distinct local media paths across four flat subtrees, and it is unusually
clean:

| Collection | Distinct media paths referenced | Subtree | Ratio |
| --- | ---: | --- | --- |
| `_posts` (55) | 362 | `images/posts/` | ~6.6 per article |
| `_podcast` (206) | 205 | `images/podcast/` | 1:1 |
| `_books` (99) | 196 | `images/books/` | ~2 per book (`cover` + `preview`) |
| `_people` (439) | 438 | `images/authors/` | exactly 1 per profile |

How the 1,253 `media.json` records are composed: **815** from the content repo
(`images/{posts,podcast,books}`, `_copy_media` `:2743-2834`) **+ 438** author images
from the legacy repo (`_copy_people_media` `:2837-2884`, gated by
`EXPECTED_PEOPLE_MEDIA_COUNT = 438` at `:2882`).

The content repo already holds every legacy image for posts/podcast/books —
`legacy-only == 0` for all three — plus **8 extra** restored by
`repairs/2026-08-09-missing-media.yaml`. That is exactly
`EXPECTED_PREFERRED_CONTENT_MEDIA_COUNT = 815` against
`EXPECTED_FALLBACK_CONTENT_MEDIA_COUNT = 807` (`:118-119`).

Things that will surprise you:

- **`images/{partners,landing,other,courses}` (31 files) are not in the projection at
  all.** `_copy_media` hard-fails on anything outside `images/{posts,podcast,books}/`
  (`:2775-2778`). They are Jekyll site chrome.
- **52 carried-but-unreferenced files** (45 under `images/posts/`, 7 under
  `images/podcast/`) are shipped without being named in any front matter or body —
  probably referenced from event descriptions, possibly orphaned.
- **2 of the 440 legacy author images are unused** (440 present, 438 consumed).
- `_copy_media` **content-sniffs every file** — JPEG SOI/EOI, PNG and GIF magic, and
  an SVG sanitizer rejecting `<script>`, `<style>`, event handlers and remote
  `href`/`src`/`url()` (`:2780-2800`). **Any CDN move must preserve byte identity**;
  every object is verified against `provenance.checksum`.

---

## 8. One-time imports into the database

> **Historical enrollment imports send no mail (#460).** Creating an
> `Enrollment` row has no side effect: there is no `post_save` receiver. The
> `enrollment-confirmation` mail is sent only by
> `courses.services.enrollment` for a live learner action (the enrollment
> form, a homework or project submission, the project pages). So §12, §13 and
> §18 create no `EmailDelivery` row and no `cb_mail.deliver` job, with no flag
> to remember. Guarded by
> `courses/tests/test_package_mail_flows.py::EnrollmentConfirmationMailTest.test_creating_an_enrollment_row_sends_no_mail`,
> `scripts/tests/test_import_legacy_zoomcamp.py::LegacyZoomcampImportTests.test_historical_enrollments_send_no_confirmation_mail`
> and
> `courses/tests/test_mailchimp_course_tag_import.py::MailchimpCourseTagImportTests.test_imported_enrollments_send_no_confirmation_mail`.
> A new importer must create enrollments with the plain ORM and never call
> `enroll_learner`.

### 11 — CMP export, course content

| | |
| --- | --- |
| **Upstream** | A CMP production SQLite export, e.g. `/data/tmp/rds-export/cmp/rds-prod-20260905-182754.db` (235–250 MB). The exports are filed per product now: `cmp/` is ours, `aisl/` is not (§12 item 9) |
| **Script** | `scripts/prod/import_cmp_content.py` → `courses/services/cmp_content_import.py` |
| **Reads** | `courses_course`, `courses_homework`, `courses_question`, `courses_project`, `courses_reviewcriteria`, `courses_registrationcampaign` — enforced by `_assert_content_only()` at `cmp_content_import.py:312-340` |
| **Refuses to read** | `courses_enrollment`, `courses_submission`, `courses_answer`, `courses_projectsubmission`, `courses_peerreview`, `courses_criteriaresponse`, `courses_courseregistration` |
| **Writes** | ~991 rows: cohort content and registration campaign definitions |
| **Idempotency** | Safe, including after learner history exists. Questions reconcile by text/source order and criteria by description, preserving learner foreign keys; referenced stale definitions are retained and aggregate-counted. Prints a JSON summary |
| **Bootstrap** | **Yes.** `BOOTSTRAPS_EMPTY_DATABASE = True` — it mints its own cohort and family from the reviewed catalogue, so no placeholder seeder is needed. It still *reconciles* against whatever the repository pull wrote, which is why it runs last in `COURSE_CATALOGUE_ORDER` (§11) |

```
uv run --frozen python scripts/prod/import_cmp_content.py \
    --database .tmp/production-prep-current.sqlite3 \
    --source /data/tmp/rds-export/cmp/rds-prod-20260905-182754.db
```

**Timezone-less timestamps are UTC.** CMP runs Django with `TIME_ZONE = "UTC"` and
`USE_TZ = True` (`course-management-platform/course_management/settings.py`), and its
SQLite backend stores every aware datetime as a naive UTC string —
`courses_course.starts_at` reads `2026-01-12 00:00:00`. The importer interprets every such value as UTC
at the boundary (`cmp_content_import._datetime`, used for the explicit `starts_at` leg by
`_import_explicit_start`) before the shared, offset-only launch-timing seam sees it, so a
naive start no longer escapes as an uncaught `LaunchError`. A start the launch rules
reject (after the deadline or the cohort end) is the bounded refusal
`source-<kind>-start-invalid`. A **date-only** value (`2026-01-12`, no time of day)
names no instant and is refused as `source-<kind>-start-date-only` rather than read as
midnight UTC — the provenance the import records says date-only values are not
inferred. Guarded by
`courses/tests/test_cmp_content_import.py::CmpNaiveStartTests`.

> **The export is not frozen.** `/data/tmp/rds-export/` receives a **new dump
> every day**. Treating this as "one-time" is a *decision about cutover*, not a
> property of the source: CMP is still live and still being written to. Pick the
> export deliberately and record which one you used.

### 12 — CMP export, learner data — **two importers: accounts, then history**

The other 31 tables in the same export. Measured on
`/data/tmp/rds-export/cmp/rds-prod-20260905-182754.db` (2026-09-05): 38 tables,
**673,449 rows total**. The eleven learner-bearing ones hold **513,625** rows:

| Table | Rows | Imported by |
| --- | ---: | --- |
| `courses_answer` | 218,577 | `import_cmp_learner_history.py` |
| `courses_criteriaresponse` | 107,691 | `import_cmp_learner_history.py` |
| `courses_projectevaluationscore` | 38,026 | `import_cmp_learner_history.py` |
| `courses_submission` | 36,617 | `import_cmp_learner_history.py` |
| `courses_courseregistration` | 28,831 | `import_cmp_learner_history.py` |
| `courses_enrollment` | 21,409 | `import_cmp_learner_history.py` |
| `accounts_customuser` | 20,469 | `import_cmp_learners.py` |
| `account_emailaddress` | 20,466 | `import_cmp_learners.py` |
| `courses_peerreview` | 13,041 | `import_cmp_learner_history.py` |
| `courses_projectsubmission` | 4,279 | `import_cmp_learner_history.py` |
| `courses_userwrappedstatistics` | 4,219 | `import_cmp_learner_history.py` |

`socialaccount_socialaccount` (21,761 on the 2026-09-02 export) is in the same file and
is on the **never import** list — see `production-data-migration.md` step 4 for the fate
of all 38 tables.

**`scripts/prod/import_cmp_learners.py` imports the two account tables and nothing
else.** It is resumable, tracks progress per table in `CmpLearnerImportProgress`, and
creates no account with a usable password, staff or superuser rights, or a
`SocialAccount` row. Its own docstring says enrollments, submissions, answers, reviews
and course registrations "belong to a separate importer that reconciles against the
cohorts and homework `import_cmp_content` writes".

Its command summary is aggregate-only: reconciliation collisions and cross-source
matches are counts, never lists of source account ids. The in-process result retains
the ids for reviewed repair code, while `--status` is the explicit operator-only path
for progress watermarks.

**That separate importer is `scripts/prod/import_cmp_learner_history.py`**
(`BOOTSTRAPS_EMPTY_DATABASE = False`, `:61`) over
`courses/services/cmp_learner_history_import.py`, whose `TABLE_ORDER` (`:171-181`) is
the dependency order of the remaining nine tables: course registrations, enrollments,
submissions, answers, project submissions, peer reviews, criteria responses, project
evaluation scores and per-user Wrapped statistics. It **reconciles and never invents** —
cohorts, homework, questions, projects and criteria come from `import_cmp_content`,
accounts from `import_cmp_learners`, and a row whose parent is missing is counted under
a named bucket and skipped rather than given a placeholder parent. It is resumable,
tracks progress per table in `CmpHistoryImportProgress`, and reports counts and bounded
codes only, never payload or source-row ids. `scripts/load_rds_export.py`, the broad loader that used to
look like the candidate, is deleted — `scripts/tests/test_retired_broad_loader.py`
asserts its absence. `review_import/` imports a *sanitized* subset for local review and
deliberately leaves the learner tables empty.

So the run order is `import_cmp_content`, then `import_cmp_learners`, then
`import_cmp_learner_history` — the third reads the account claims the second wrote
into the target database (`accounts.CmpLearnerClaim`), so point it at the same
database. It still
carries PII, so it stays under `production-data-migration.md` step 4's transforms and
never-import list; that document's §8.3 step 4 records the verified end-to-end run
(20,469 accounts and 414,768 history rows, replay a no-op, SIGKILL-and-resume
identical).

#### Taking a fresh export

CMP's live database is on Contabo now. The RDS SnapshotExport cron for `cmp` was
disabled on 2026-10-22 (its last real file is `rds-prod-20261021-182234.db`), and the
0-byte `/data/tmp/rds-export/cmp/*.db` dated 2026-11-17 is a failed run, not an export.
Coolify writes a nightly `pg_dump -Fc` of CMP to
`contabo-b:/var/backups/coolify-postgres/cmp-pg-shared-<stamp>.dump.gz`.
`~/rds-export/contabo_dump_to_sqlite.py` copies that backup file and converts it to
the SQLite artifact the importers read; it never connects to a live database:

```
cd ~/rds-export && uv run --frozen contabo_dump_to_sqlite.py \
    --remote 'contabo-b:/var/backups/coolify-postgres/cmp-pg-shared-<stamp>.dump.gz' \
    --schema prod --out-dir /data/tmp/rds-export/cmp
```

Name the dump file exactly. The README's `cmp-pg-shared-*` glob may be what left the
literal `*.db` behind. The 2026-11-26 backup became `rds-prod-20261126-153117.db`:
666 MB, 53 tables, 27,191 accounts, 29,446 enrollments, 41,541 submissions, 249,017
answers, 4,966 project submissions, 15,240 peer reviews.

#### Full run order (local rehearsal, then production)

All five steps read the same export file. The history importer binds itself to that
file's SHA-256, so a later run against a different export is refused.

0. Pull every registered course repository first
   (`scripts/prod/sync_course_repositories.py`, §3), so the CMP import finds the
   repository rows to pair with. On a database that already holds learner history,
   check each pull succeeded: a `protected_homework_change` or
   `protected_question_change` refusal means the repository and the stored homework
   disagree on something learners already answered (slug, deadline, form fields,
   question definition). Fix the repository side to match CMP, never the other way.
1. `scripts/prod/import_cmp_content.py --database <db> --source <export>` writes
   immediately; it has no dry-run flag, so rehearse it on a copy. A replay is a
   no-op. Read `unpaired_repository_homework`, `unpaired_repository_projects` and
   `repository_questions_kept` in its summary. On a modules or shared cohort,
   repository-authored homework, projects and questions CMP lacks are kept and
   counted there, never deleted.

   **Repository slugs win.** On a modules or shared cohort a homework the repository
   owns keeps the slug its `homework.yaml` declares (LLM Zoomcamp 2026:
   `homework-01`..`05`, which CMP ran as `hw1`..`hw5`); CMP's title, description,
   deadline, form fields and state are copied onto it. The encrypted answers are
   bound to the repository slug, and the repository pull refuses a slug change once
   learners have submitted. Each pairing is stored as a `CmpHistoryClaim` under
   `cmp_content:courses_homework`, and step 4 resolves CMP submissions through it.
   `HOMEWORK_SLUG_OVERRIDES` in `scripts/prod/import_cmp_content.py` is the reviewed
   `{repository_slug: cmp_slug}` list for pairings the titles alone would miss, and it
   renames back a repository row an earlier import gave CMP's slug. The local prep
   dataset needed that on 2026-11-26 (LLM `hw1`..`hw5` back to `homework-01`..`05`);
   production never ran the old rule.

   Projects pair the same way, but only through the reviewed
   `PROJECT_SLUG_OVERRIDES` (MediaGen: `project-attempt-1`/`-2` are CMP's
   `capstone`/`capstone2`). The repository keeps its slug and the definition its
   `cohort.yaml` authors (title, description, deadlines, peers); CMP contributes the
   rest. A CMP-slugged duplicate is deleted when nobody submitted to it, and the
   pairing is stored under `cmp_content:courses_project` for step 4.
2. `scripts/prod/import_cmp_learners.py --database <db> --source <export> --dry-run`,
   then the same without `--dry-run`. Accounts, email addresses and `LearnerProfile`
   rows. About 2.5 minutes locally.
3. `scripts/prod/import_cmp_learner_profiles.py --database <db> --source <export>`
   (dry run), then with `--apply`. Fills the learner profiles' blank work fields and
   `profile_confirmed_at` from CMP registrations; also the backfill for accounts step 2
   imported before those fields existed (see below). Seconds.
4. `scripts/prod/import_cmp_learner_history.py ... --dry-run`, then without it. About
   2.5 minutes locally, resumable.
5. `scripts/prod/import_cmp_registration_referrals.py --database <db> --source <export>`
   (dry run), then with `--apply`. Links registrations to the registration that
   referred them on CMP (see below). Seconds. Run after step 4.
6. `scripts/prod/import_cmp_enrollment_certificates.py` is only for re-reconciling
   certificate URLs on one cohort that was imported earlier. A fresh run gets its
   certificates in step 4 through `Enrollment.certificate_url`.
7. Pull the course repositories once more. The repository's prompts, slugs and form
   fields must already agree with what step 1 wrote, so each pull either replays or
   succeeds; a protected-change refusal here is the same disagreement as in step 0.

Course repository changes this order depends on (2026-11-26): `llm-zoomcamp` binds
modules 6 and 7 with no homework in `cohorts/2026/cohort.yaml` (CMP's 2026 run had
none, so they showed as open homework on a finished cohort);
`production-ai-agents-for-media-generation` asks Homework 1 questions 3-5 with CMP's
wording. Both need the site at or after the commit that accepts module-only homework
bindings and `answer_type: any` on choice questions; an older site rejects the pull.

For production, swap `--database <db>` for `--deployment-target website-production
--allow-production-write website-production` on the same commands (the `<target>`
substitution in `production-data-migration.md`). Take a backup first, and run it only
when the owner schedules it. The export file has to be readable from wherever the
command runs.

Measured on the local prep dataset on 2026-11-26 with the export above: 27,191
accounts (906 matched existing accounts), 27,191 learner profiles, and 548,423 history
rows created. 8,123 rows were left unresolved, every one under a named bucket. 177
enrollments, 227 submissions and 70 project submissions (with their answers, reviews,
responses and scores) belong to the owner-deferred cohorts `ai-bootcamp-2025`,
`ai-buildcamp-2`, `ai-buildcamp-3`, `ai-hero-2025` and `ai-hero-2026`. Two
registrations belong to a test campaign. The 4,219 per-user Wrapped rows hang off
CMP's own published `WrappedStatistics` 2025 row (calculated 2025-12-17), which the
history importer now carries across verbatim, closed (`is_final`) with sharing off,
before it imports the per-user rows. It is **not** recomputed: the native calculator
counts different activity (2026-12-05 rehearsal: 4,580 participants and 105,872 hours
against CMP's published 4,219 and 1,619,768), and the learners' pages and share links
were built from the published figures. A year the database already holds is left
untouched. A replay created nothing new. CMP's `Enrollment.bonus_points` (referral
points, 67 enrollments) has no column here, but CMP already counts it in
`total_score`, and the import copies `total_score` and `position_on_leaderboard` as
CMP has them.

**Learner-profile details: `scripts/prod/import_cmp_learner_profiles.py`** (over
`accounts/services/cmp_learner_profile_import.py`), run after `import_cmp_learners`.
`import_cmp_learners` copied the CMP user's own profile columns once, but CMP keeps the
work data per registration (`courses_courseregistration.company_name`, the role and name
last typed, LinkedIn/GitHub, `years_experience` where the export has it), and CMP has no
profile timestamp. This reconciler fills each claimed learner's **blank**
`LearnerProfile` fields from the CMP user row and the learner's latest CMP registration,
and carries that registration's `updated_at` over as `profile_confirmed_at` (on CMP a
registration prefilled from the profile and wrote back to it). The 180-day
"still up to date?" review (`LEARNER_PROFILE_CONFIRMATION_MAX_AGE_DAYS`) then treats a
recent CMP registrant as current. A learner with no CMP registration keeps
`profile_confirmed_at` empty and sees the review on their first registration.

| | |
| --- | --- |
| **Matching** | `CmpLearnerClaim` (CMP user id to site user id) only, never by name or email. Unclaimed CMP users and registrations without a user are counted and skipped |
| **Writes** | Blank fields only. A profile confirmed on the site after the CMP evidence is left untouched |
| **Idempotency** | Safe. Dry-run by default; `--apply` writes; a second `--apply` updates nothing |
| **Output** | Counts only (JSON), never a payload or an id |

```
uv run --frozen python scripts/prod/import_cmp_learner_profiles.py \
    --database .tmp/local.sqlite3 \
    --source ~/prod/dtc-data/rds-export/cmp/rds-prod-20260910-182337.db          # dry run
uv run --frozen python scripts/prod/import_cmp_learner_profiles.py ... --apply   # write
```

Measured 2026-11-26 on the local prep dataset (27,191 CMP accounts already imported)
against `/data/tmp/rds-export/cmp/rds-prod-20261126-153117.db` (43,609 registrations,
38,970 of them with no CMP user id, which are skipped): 3,700 profiles updated
(company 1,866, years of experience 1,179, LinkedIn 644, role 638, country 637, GitHub
531, region 476, name 365) and 3,700 `profile_confirmed_at` set; replay updated 0.
Afterwards 3,398 profiles were complete, 3,372 of them confirmed within 180 days, so
those members register without meeting a profile step at all.

**Registration referrals: `scripts/prod/import_cmp_registration_referrals.py`** (over
`courses/services/cmp_registration_referral_import.py`), run after
`import_cmp_learner_history`. CMP stores who brought a registration in
`courses_courseregistration.referred_by_id`: a GenMedia invite link points at the
inviter's registration on the same campaign, a cross-sell suggestion at the source
registration on another campaign. The history import copies registrations without that
self-reference, so this reconciler sets `CourseRegistration.referred_by`. It feeds the
personal invite links every course now has (`courses/services/invite_links.py`) and the
Studio "Invites" table.

| | |
| --- | --- |
| **Matching** | Both ends by campaign slug + normalized email (the registration's unique pair). CMP row ids never cross over. A pair the site lacks is counted and skipped |
| **Writes** | `referred_by` only, blank fields only; `updated_at` is left as CMP had it |
| **Idempotency** | Safe. Dry-run by default; `--apply` writes; a second `--apply` updates nothing |
| **Output** | Counts only (JSON), never an email or an id |

```
uv run --frozen python scripts/prod/import_cmp_registration_referrals.py \
    --database .tmp/local.sqlite3 \
    --source /data/tmp/rds-export/cmp/rds-prod-20261126-153117.db                     # dry run
uv run --frozen python scripts/prod/import_cmp_registration_referrals.py ... --apply   # write
```

Measured 2026-12-06 on a copy of the local prep dataset against
`rds-prod-20261126-153117.db`: 1,575 CMP referrals, 43 of them GenMedia invites and
1,532 cross-sell; all 1,575 resolved and were set; the replay set 0.

### 13 — `zoomcamp-scoring`, pre-2024 history

| | |
| --- | --- |
| **Upstream** | `DataTalksClub/zoomcamp-scoring`, a **separate repository**, cloned locally. Never vendored |
| **Script** | `scripts/prod/import_legacy_zoomcamp.py` + `scripts/prod/legacy_zoomcamp/` |
| **Command** | `uv run --frozen python scripts/prod/import_legacy_zoomcamp.py --database … --source-repo ~/git/zoomcamp-scoring` |
| **Writes** | Cohorts, homeworks, projects, submissions, enrollments, certificates |
| **Idempotency** | Safe. Every write keyed on a natural key; a replay reports the same counts and creates no duplicate |
| **Bootstrap** | **Yes**, and it is the only source for the pre-2024 editions. `Cohort.save()` resolves the course family from the slug, so no catalogue need exist. Ten other modules bootstrap too (§11) |

The owner's list said "pre-2023"; the code says **pre-2024** — the CMP carries data
from 2024 onward (`scripts/prod/import_legacy_zoomcamp.py:9-13`).

Identity handling, which matters: every learner's real email is recovered from the
weekly raw exports and graduate lists and used to *pick the account*, so a historical
cohort attaches to the account a returning learner already has. Every **displayed**
identity — leaderboard name, certificate name — is a freshly generated placeholder
from the platform's own anonymous-name generator. See `legacy_zoomcamp/identity.py`
and `email_recovery.py`. Only the graded `processed/` exports are read for scores.

```
git clone https://github.com/DataTalksClub/zoomcamp-scoring ~/git/zoomcamp-scoring
uv run --frozen python scripts/prod/import_legacy_zoomcamp.py \
    --database .tmp/local.sqlite3 --source-repo ~/git/zoomcamp-scoring --list
```

`--list` reports the discovered editions and writes nothing. Use it first.

A learner's project link comes from the raw project submission export ("Your
solution", keyed by `sha1(email)`), with the peer-review assignment as a fallback
(`legacy_zoomcamp/project_urls.py`). A learner with neither gets an empty link
("repository not recorded"); a DataTalksClub-owned repository is never written.
Until 2026-12-06 the importer wrote the private `DataTalksClub/zoomcamp-scoring` as a
placeholder for 237 unmatched learners, and gave ML Zoomcamp 2021 capstone rows
third-project URLs (`capstone-peer-reviews.csv` is a copy of the third project's
assignment). `scripts/prod/import_legacy_project_url_repair.py` repairs an existing
database from the same checkout. It is a dry run unless `--apply` is passed, and it
writes only publicly reachable repositories:

```
deploy/oneoff.sh run --name legacy-project-url-repair --input <pruned zoomcamp-scoring copy> \
    -- python scripts/prod/import_legacy_project_url_repair.py \
       --deployment-target website-production --allow-production-write website-production \
       --source-repo /oneoff/input/zoomcamp-scoring [--apply]
```

Until 2026-12-09 the importer also wrote "Imported from the archived
DataTalksClub/zoomcamp-scoring history. …" as every historical cohort, homework and
project description, so it became the homework page lede and meta description. It now
writes plain descriptions (cohort: "<course> <year> cohort.", homework: "<cohort>
homework: <title>.", project: empty). `scripts/prod/import_legacy_note_repair.py`
rewrites the rows that still carry the note to those values and leaves any other text
alone. It needs no source checkout; dry run unless `--apply`:

```
deploy/oneoff.sh run --name legacy-note-repair \
    -- python scripts/prod/import_legacy_note_repair.py \
       --deployment-target website-production --allow-production-write website-production [--apply]
```

### 14 — Event identity manifest

`~/prod/dtc-data/content-staging/event_identity_manifest.json` — schema version 4, **421 events**
(no alias mechanism is retained). Imported by `scripts/prod/import_events.py`'s `import_identities()`
(dry-run by default when called with `apply=False`; atomic), which reads that path
as `IDENTITY_MANIFEST_PATH`. **No migration seeds it any more** — the ones that used
to are gone, and `migrate` publishes nothing. `test_support/reference_data.py` loads
the same file into every test database, and the event content beside it.

The former `manage.py import_event_identities` command (and its
`import_event_identity_manifest` alias) are retired: they wrapped the exact
same `scripts.prod.identity_manifest.import_identity_manifest` call `import_events.py` already
made, so once `scripts/prepare_local_data.py` was repointed at that function
directly, nothing called the command anymore.

This assigns the stable public event IDs. **Everything about events depends on it** —
run it before any event registration import.

### 14.2 — Event content

`~/prod/dtc-data/content-staging/public_projection/events.json` — 421 records, 159 of them
carrying a description. Imported by `scripts/prod/import_events.py`'s
`import_content()`, which runs immediately after `import_identities()` in the
same `run()`, into `EventContent` with its `EventSpeaker` and `EventLink` rows.
The public event pages read those rows through `events/queries.py`; nothing on a
request path opens the file.

That file is a **staging layer**, not a projection anybody serves. It was built
offline from the legacy `_data/events.yaml` (§8) and then reviewed and
rewritten: the event description bridge (§15) matched 159 events to their Luma
descriptions, removed the "about the speaker" biography and the platform
boilerplate from each one, and bound every surviving link to a reviewed
destination. Rebuilding it needs a Luma exporter checkout an authorized operator
holds locally, so the reviewed form exists nowhere else — which is why it is
checked in and why it is the source.

`events/content_import.py` validates the whole candidate before writing a row
and resolves each record against the identity by its exact legacy tuple, title
and slug, refusing everything on any mismatch. It **reconciles only**: a record
naming an identity the database does not hold is a refusal, never a new event.
Run §14 first — this writes nothing without it. A description arriving without
the bridge's provenance behind it is also refused.

Replaying is safe. Speakers and links are an ordered set the record owns
outright, so a re-run replaces them wholesale; an unchanged record is reported
under `unchanged` and writes nothing.

### 14.3 — New-event identity discovery

Until this leg existed, the manifest above (§14) was the **only** way an `Event` row
could exist. `events.models.create_event_identity()` — the atomic, allocator-safe
function that actually inserts one — had zero callers outside tests. A genuinely new
event named in a fresh Luma export (one the manifest has never described, because it
postdates the export the manifest was built from) had no path into the database at all.

**The mechanism**: `scripts/prod/import_events.py`'s
`discover_new_luma_event_identities()` (orchestration) calls
`scripts.prod.registration_sources.luma_events.discover_luma_events()` (the read) and
`scripts.prod.registrant_import.create_provider_event_identity()` (the write, itself a thin wrapper
around `create_event_identity()`; it does not reimplement allocation or path
construction). Run it two ways:

```
uv run --frozen python scripts/prod/import_events.py \
    --database .tmp/local.sqlite3 \
    --luma-source /path/to/a/fresh/luma-export \
    --discover-new-events-only
```

`--discover-new-events-only` imports the identity manifest, discovers new Luma
identities and imports their staged content without importing registrants. A full
`run()` also performs discovery once after the identity and content imports and reports
it under `new_event_identities`, a distinct top-level key that is deliberately never
merged into `identities` (the reviewed manifest replay). Attendee rows are handled
separately by `scripts/prod/import_event_registrants.py`.

**What counts as "new," and the duplicate bug that taught us the rule.** The first
version of this leg asked only whether *we* had already minted an identity for the
provider's own event id, guarded by a check for an existing registration aggregate
revision. On a database built in production order that guard is always empty when
discovery runs — identities import first, aggregates stage last — so every export event
the reviewed manifest already described under its legacy `_data/events.yaml` source key
got a **second** `Event`, with its own public id and a provisioned Q&A session. Measured
against the pinned 166-event export: **164 identities created, 144 of them duplicates.**

An export event now matches an event we already have when **exactly one** existing event
shares its calendar date and, case/whitespace-normalized, its exact title — the same
rule `events.services.resolve_unmatched_aggregates` already applies to the same problem,
exact on both axes, so a merely similar title or a neighbouring date is not a match at
all (`scripts.prod.registrant_import.ExistingEventIndex`). Several events sharing both is reported
under `ambiguous_total` and guessed at by nobody, because folding two real events into
one is worse than a duplicate. Anything matching nothing is genuinely new and still gets
an identity. Nothing is *attached* by title or date: a recognised event keeps its own
source key and gains no alias, no provider id and no registration count — discovery
simply declines to create.

**No event exists without a type and a speaker.** `events.identity.create_event_identity`
is the only creation path and refuses either missing. A Luma export names neither,
so discovery creates an event only when `_data/events.yaml` describes it (same Luma
link, or same Berlin date and title) with a type and speakers. `--discover-new-events-only`
therefore takes `--event-metadata-yaml` too (read only for type and speakers; it
creates no event of its own and writes no materials); anything undescribed is reported under
`pending_events` and created by a later run once the file names its type and
speakers. The identity manifest likewise creates each event with the type and
speakers of its reviewed content record. A full `run()` refuses to finish while any
published event lacks either, which is how rows written before the rule surface.

**Reconciling a database that ran the unguarded version.** Guarding discovery stops new
duplicates and does nothing about rows already written, so
`--report-duplicate-identities` names each one — its public id and canonical path, the
event it duplicates, and the rows a delete would take with it — and changes nothing.
`--remove-duplicate-identities` removes only a duplicate that is provably inert: no
alias, no registration, no aggregate revision, and either no Q&A session or the
untouched draft one `create_event_identity` provisions. A duplicate carrying real
dependent data is reported and kept. There is no force flag, because merging one is a
decision this script may not guess at.

**Merging a duplicate that carries data** is a separate, reviewed step:
`scripts/prod/import_event_duplicate_merges.py`. A person names every pair as
`--pair KEEP_ID:DUPLICATE_ID` (event row ids, not public ids); nothing is detected. It is
a dry run by default and prints both records side by side — title, start, description
presence, hosts, registration and Q&A counts — plus exactly what would move. `--apply`
merges each pair in its own transaction through `events.merge`: registrations move to the
kept event (a registrant already on it is not doubled; a kept event already holding rows
from the same provider is refused, because a later `--refresh` replaces a provider's rows
on an event wholesale), missing hosts are appended, an *empty* Q&A session is deleted (a
non-empty one refuses the pair), and any relation the service does not know refuses the
pair. The duplicate's public id, UUID, calendar UID and source tuple are kept in
`content.EventMergedIdentity`: the retired detail URLs (`/events/<retired id>/<slug>`,
`/events/<retired id>`, and their trailing-slash spellings) answer with a one-hop `301` to
the kept event's canonical path; `GET /events/<retired id>/<slug>/register` answers `302`
to it, matching the live register route. The retired public id is never reassigned, and discovery and the registrant
importer resolve the retired Luma event id to the kept event (content writers do not), so a
later export neither recreates the duplicate nor strands its registrations. One
`core.AuditEvent` (`events.duplicate_merged`) is written per merged pair; replaying a pair
reports `already_merged`. An error raised mid-run stops the run and prints
`merge_run_aborted` with the failing pair and `completed_pairs`, the pairs already committed
before it (each pair commits on its own; the failing one rolled back). Pairs whose starts differ by more than `--max-days-apart`
(default 1) need `--allow-date-mismatch`. The kept event's start time is never changed
unless `--start-from-duplicate` is given.

The 4.5–5 hour start difference in the Luma/events.yaml pairs is not an import error.
Luma's `event_start_at` is a real UTC instant (Luma's own `timezone` agrees with it), while
393 of the 440 legacy `_data/events.yaml` entries carry a placeholder `17:00` Berlin time,
because the legacy site rendered only the date. Where the two disagree, Luma's time is the
scheduled slot (commonly 12:30 Berlin for podcasts).

**Report shape**, per provider: `candidate_total` (events read from the export),
`existing_event_total` (recognised as an event we already hold), `already_tracked_total`
(we minted this one on an earlier run), `ambiguous_total`, `undated_total`,
`no_metadata_total` (a Luma event with zero registrations has no CSV row to read a title
from at all — reported separately, not silently dropped and not treated as an error),
`created_total` and `created_events`. Each created entry carries `title`, `start_at`,
`eligible_count`, `public_id`, `canonical_path` and a `reason` string, so a human
reading the run log sees *why* each row exists without re-deriving it.

**Measured 2026-09-05** against the pinned export
(`.local/migration-data/events/luma-aggregate-v1.backup-20260902`, 166 events) into a
scratch SQLite database built by `manage.py migrate`, with only the reviewed manifest
imported: **166 candidates → 144 recognised as events already held, 20 created, 2 with
no metadata, 0 ambiguous, 0 undated.** A second run against the same database creates
nothing (`already_tracked_total: 20`). Against the drifted 174-event directory the same
run reads 174 candidates and creates 27 — see §12.1, was item 10, for why that
directory did not validate in a full run.

**Three of the twenty are worth a human's eye, and the report says so.** A created event
that shares its exact normalized title with an existing event on a *different* date is
flagged under `existing_event_dates_with_this_title` — it does not change the decision,
because a different date is a different event until a person says otherwise, but a
recurring series or a rescheduled event looks exactly like this. On the pinned export
the three are "Open-Source LLM Zoomcamp 2025 Pre-Course Live Q&A" (7 days apart), "From
RAG to AI Agents: Function Calling and Tool Use" (5 days) and "RAG and Agents
Evaluation: Measuring Retrieval and LLM Answers" (3 days).

**The mapping-review posture, stated explicitly.** Creating an identity and activating a
registration count are independent gates, deliberately. Minting an identity is safe,
reviewable plumbing — title and a canonical `/events/<public_id>/<slug>` path, nothing a
visitor's registration count depends on — so it is fine to automate. This leg never
creates or touches a registration mapping and never activates a count; that stays
exactly as gated as it is (§12 item 2).

### 14.4 — Staged content for discovered events

§14.3 gives a genuinely new event an identity: a title and a canonical path. §14.2
cannot then give it a page, because the 421-record corpus it imports is frozen and
its descriptions come through the bridge (§15), which matches on the legacy
`_data/events.yaml` tuple a discovered event does not have. Without this stage such
an event reaches the database with a URL that renders no schedule and no
description. This is that stage.

**Two files, and which of them a person owns.**

| | What it is | Who writes it |
| --- | --- | --- |
| `_docs/migration-data/local-event-type-input.json` | The reviewed `type` per description file — `webinar`, `workshop`, `podcast` or `conference` — with a `reason` | **A person.** Ships empty. |
| `~/prod/dtc-data/content-staging/luma_event_descriptions.json` | The built staging artifact: finished descriptions with their schedule and provenance | `scripts/build_luma_event_descriptions.py --write` |

**Build.** `scripts/build_luma_event_descriptions.py` reads a description export root
holding `descriptions/*.md` beside `_json/*.json`, one pair per event, named alike.
Reporting is the default; it writes nothing without `--write`.

```
uv run --frozen python scripts/build_luma_event_descriptions.py \
    --database .tmp/local.sqlite3 \
    --source-root .local/migration-data/events/luma
```

Per pair it resolves the event by the **provider's own event id**, read from the
checkpoint, against the source identity §14.3 minted the row under. Not by slug: 128
of the 166 export slugs match more than one `Event` row in a database that has both
the manifest and the discovered identities, so a slug lookup silently picks one of
them. An export whose event has no identity yet is reported under `no_identity_yet`
and skipped — run §14.3 first.

`starts_at` comes from that same checkpoint's `event.start_at`, which is genuinely
there. `ends_at` deliberately does not: Luma derives `end_at` from a nominal
`duration_interval`, so importing it would publish a guessed duration as a stated
end, which `events.models.EventContent` says never to do. `type` comes only from the
reviewed input file above — nothing anywhere in a Luma export says whether an event
is a webinar or a workshop, and nothing here infers it from a title. An export the
reviewed file does not name is reported under `no_reviewed_type`, run after run,
until somebody decides.

The description itself is rendered through the bridge's own Markdown and link
policies and then put through the same `normalize_description_html` that removed the
"about the speaker" block and the platform footer from the 421.

The checkpoint carries the registration list beside the event fields. The three
fields are read through the bridge's span reader, which decodes only the spans it is
given, so the `guests` array is never parsed. No attendee value reaches the artifact,
the report or the database.

**The link gate stays human.** A destination with no reviewed decision stops that
event, and the builder reports it **by URL** under `needs_link_review`. Approving one
is an edit to `scripts/projection_build/event_description_link_policy.py` by a
person: host approval alone is deliberately not enough, and nothing here infers or
auto-approves. Measured against the real export on 2026-09-05: **4 events, 6 distinct
destinations** — `http://bol.com`, `https://Fly.io`, two GitHub URLs and one YouTube
URL on already-approved hosts that are not in `REVIEWED_RENDERED_LINKS`, and
`https://pythoninvest.com/` (the reviewed literal is the no-slash spelling).

The build is deterministic: the same export, identities and reviewed input produce a
byte-identical artifact.

**Import.** `scripts/prod/import_events.py`'s `import_new_content()` runs straight
after `discover_new_luma_event_identities()` in the same `run()`, and again under
`--discover-new-events-only`, into `EventContent` with its `EventSpeaker` and
`EventLink` rows. It is reported under its own top-level `new_event_content` key,
never merged into `event_content`: the two artifacts have different provenance and
merging their counts would hide which one moved.

`events/content_import.py`'s `import_new_event_content()` is the same shape as
`import_event_content()` beside it. It validates the whole candidate — envelope,
declared counts and content digest recomputed, then every record — before writing a
row. It reconciles against the identity's **own source triple** rather than the
legacy tuple, which is what keeps it off the 421: their triples name the legacy
repository and can never equal a provider one. A record naming an identity the
database does not hold is a refusal, never a new event. A description arriving
without the review that decided its type is refused too.

**A missing artifact is a normal state**, reported as `{"present": false}`. It exists
only while there is content waiting to land.

Replaying is safe. Speakers and links are an ordered set the record owns outright, so
a re-run replaces them wholesale; an unchanged record reports `unchanged` and writes
nothing.

**Measured end to end on 2026-09-05**, against a scratch SQLite database built from
`manage.py migrate` plus a full `import_events.py` run: 166 description pairs read,
**164 resolved** to an identity by exact provider event id (the other 2 are the
zero-registration events §14.3 could not name, so they have no identity to resolve
to), **4 stopped for link review**, and the rest waiting on a type. With a scratch
type file covering the 160 that pass both gates, the builder prepared 160 records —
154 speaker bios removed, 134 platform-boilerplate blocks removed, 154 internal links
rewritten — and the import created 160 `EventContent` rows. A second run of both
reported `replayed: true`, `created: 0`, `unchanged: 160`. With the checked-in
reviewed file, which is empty, the same run prepares **0**: nobody has decided a type
yet, and that is the honest state.

### 14.5 — Retired: the `_data/events.yaml` import leg

Removed 2026-11-25. Events are registered **only on this site** (its own
registration form); there is no Luma. The `--events-yaml`, `--events-yaml-enrich-only`
and `--events-yaml-revision` mode of `scripts/prod/import_events.py` (#505) created and
enriched events from the legacy file and turned an entry's Luma `link` into a
"Register on Luma" material; it is gone. The file is still read, by discovery only, for
the type and speakers of a discovered Luma event (§14.3, `--event-metadata-yaml`). Since 2026-12-03 it is read again as an event source through
`--source` (§14.7), which writes no registration link.

No import writes a third-party registration link as a material: the reviewed content
import (§14.2) drops every Luma (`luma.com`, `lu.ma`) and Eventbrite (`eventbrite.<tld>`)
link from a record's links. A material already on a row is removed by re-sending the
event's other materials: `dtc events update <id> --materials '<JSON array>'`
(`dtc events get <id>` shows them).

### 14.6 — Reviewed event backfill and duplicate merges (2026-11-25 catch-up)

Production runs on its own database (it is not rebuilt), so event work done in the
local dataset reaches it only through two reviewed, dry-run-first operator commands
whose inputs are staged under `~/prod/dtc-data/` (outside this repository) and keyed
to **production** identities (content UUIDs, guarded row ids):

| | |
| --- | --- |
| **Merges** | `scripts/prod/import_event_duplicate_merges.py --pairs-file ~/prod/dtc-data/event-merges-2026-11-25.json` — the nine Luma-discovered duplicates (rows 422–438) folded into their reviewed twins. Each row id is checked against the pair's content UUID before anything is merged; a replay reports `already_merged` |
| **Backfill** | `scripts/prod/import_event_backfill.py --manifest ~/prod/dtc-data/event-backfill-2026-11-25/manifest.json` — per event, one transaction: the picture (`upload_event_banner`, skipped when the stored bytes have the manifest's SHA-256), then the fields that differ (`update_event`, audited): descriptions, speakers, type, dates, recording URL, event sponsors; and, on every event, materials minus Luma / Eventbrite / `/academy/sessions/` links (`events.content_import.is_retired_registration_url`) |
| **Staging** | `event-backfill-2026-11-25/` holds `manifest.json`, `pictures/<content-uuid>.png`, the one-off `build_manifest.py` that derived them from the local dataset and the production export, and a README |
| **Idempotency** | Safe. Equal pictures and fields are left alone; a second `--apply` reports every event unchanged (rehearsed 2026-11-25 on a migrated copy of the pre-edit local dataset: 446 pictures, 243 material clean-ups, 55 descriptions, then 0 on replay) |
| **Refusals** | Reported per event under `failed` with the event's `completeness_gaps`; the run continues. With the PostgreSQL completeness triggers enabled (`event_registrants` 0007) an event that would still lack a type, speaker or description cannot take its picture — on the 2026-11-25 production export that is 6 events with no description in any source (owner request `~/prod/dtc-data/requests/events-missing-descriptions-2026-11-25.md`) plus 5 more without a type and speaker; the manifest's second pass (`add_gap_fills.py`) filled 36 descriptions from real sources and added draft 470's picture |

Run the merges before the backfill (the backfill names the kept events), after the
release that carries `event_registrants` 0004–0008 is live:

```bash
uv run --frozen python scripts/prod/import_event_duplicate_merges.py <target> \
    --pairs-file ~/prod/dtc-data/event-merges-2026-11-25.json            # dry run
uv run --frozen python scripts/prod/import_event_duplicate_merges.py <target> \
    --pairs-file ~/prod/dtc-data/event-merges-2026-11-25.json --apply
uv run --frozen python scripts/prod/import_event_backfill.py <target> \
    --manifest ~/prod/dtc-data/event-backfill-2026-11-25/manifest.json \
    --output .tmp/event-backfill-dry.json                                # dry run
uv run --frozen python scripts/prod/import_event_backfill.py <target> \
    --manifest ~/prod/dtc-data/event-backfill-2026-11-25/manifest.json --apply \
    --output .tmp/event-backfill-apply.json
```

`<target>` is `--deployment-target website-production --allow-production-write
website-production` with the five names exported (`production-data-migration.md`).
The full 2026-11-25 catch-up order — release, merges, backfill, Academy sessions,
registrants, podcast pictures, content syncs — is in §11, step 7.

### 14.7 — The legacy `_data/events.yaml`, read directly

`scripts/prod/import_events.py --source <checkout>` reads
`<checkout>/_data/events.yaml` from a local `DataTalksClub/datatalksclub.github.io`
checkout (`git pull` it first; the importer only reads it and records its `HEAD` as
the source revision) and brings the database up to it. There is no intermediate
file. Each entry is matched against the events the database holds, in this order:
its own source key (the entry's `slug`, else `<Berlin date>-<title slug>`, the rule
the reviewed manifest used), the same start and normalized title, the same Berlin day
and title, then the same title on another day when that title names exactly one event
and one entry (the file moved it). Two candidates on one tier are reported under
`ambiguous_events` and left alone.

| | What happens |
| --- | --- |
| **Matched** | Never rewritten from the file. Rescheduled when the file puts it on another day (matched by source key or moved title; a same-day match never lets the file's 17:00 placeholder override a scheduled time; the end moves with the start). Fill-only otherwise: an empty description, a missing type, no speakers, a missing picture, and any material the file names that the event lacks (the YouTube recording as "Watch on YouTube", the Anchor episode) |
| **New** | Created through `events.identity.create_event_identity` with the entry's type and speakers, a description and a picture, under the source tuple (`DataTalksClub/datatalksclub.github.io`, checkout `HEAD`, source key, `_data/events.yaml`). The file rarely has a `description`, so `--event-descriptions DIR` supplies `<source key>.md`; `--event-pictures DIR` supplies `<source key>.png` (render it with the event-banner flow, `event-cli.md` §3). Anything missing is reported under `pending_events` with `missing` and nothing is created |
| **Never written** | The entry's `link`: Luma, Eventbrite and the retired Academy sessions page are registration pages elsewhere, and people register only on this site (`events.content_import.is_retired_registration_url`) |

Each event is one transaction; a write the completeness rules refuse is reported under
`failed` and the run continues. `--dry-run` rolls every write back and reports the
same decisions. A second run reports every entry matched and nothing changed. Inputs
are staged outside the repository, one dated directory per pull
(`~/prod/dtc-data/events-yaml-<date>/{descriptions,pictures}/`).

```bash
uv run --frozen python scripts/prod/import_events.py --database <db> \
    --source ~/git/datatalksclub.github.io \
    --event-pictures ~/prod/dtc-data/events-yaml-<date>/pictures \
    --event-descriptions ~/prod/dtc-data/events-yaml-<date>/descriptions --dry-run
```

On production replace `--database <db>` with `--deployment-target website-production
--allow-production-write website-production`.

Measured 2026-12-03 against the local prep dataset and the checkout at `e62aa4e`: 448
entries, 447 matched (394 by source key, 42 by start and title, 11 by day and title),
1 created ("Production AI Agents for Generative Media: Live Q&A with Mikhail Rozhkov",
24 Nov 2026), 6 events gained their YouTube recording, 1 refused ("Test, Containerize,
and Deploy an AI-Assisted App" has no description anywhere yet).

### 15 — Event description bridge

`~/prod/dtc-data/content-staging/event_description_bridge.json`, built by
`scripts/build_event_description_bridge.py`. 159 described events matched, 262
undescribed, 9 gaps, from 168 source pairs.

Its inputs are `--exporter-root` (a Luma exporter checkout) and
`~/prod/dtc-data/content-staging/public_projection/events.json` — **it does not read the legacy repository**,
despite naming it in `LEGACY_REPOSITORY`. That constant is provenance stamping only
(§5.2 a9).

The bridge is applied into the event records at projection-build time, and those
records are what §14.2 imports. No runtime code reads the bridge.

### 16 / 17 — Luma and Eventbrite registrants

`_docs/migration-data/event-registration-sources.json` records the reviewed historical
capture. The current importer does not validate a live export against that old snapshot;
operators select an explicit source and use the pull procedure below when it changes.

| | Luma | Eventbrite |
| --- | --- | --- |
| **Events** | 166 | 209 |
| **Rows** | 51,924 (51,873 approved + 51 declined) | 24,001 (all `attending`) |
| **Schema** | `luma_v1` | three legacy CSV schema versions, fingerprint-checked, plus the current attendee report (2026-11-25 pull) |
| **Reader** | `scripts/prod/registration_sources/luma_registrants.py` | `scripts/prod/registration_sources/eventbrite_registrants.py` |
| **Entry point** | `scripts/prod/import_event_registrants.py` | same |
| **Historical capture** | `_docs/migration-data/event-registration-sources.json` | same |

The readers load only the provider event and registrant identifiers, normalized email,
status and registration timestamp needed for consolidation. `registrant_import.py`
resolves those rows into `event_registrants.EventRegistrantIdentity` and
`EventRegistration`; unresolved events are reported and skipped, never guessed. The
durable protected exports live outside the repository, and attendee values must not be
logged or copied into a worktree.

**Title-and-start fallback.** A Luma event discovery *recognised* as one the reviewed
manifest already describes gets no provider identity (§14.3), so its own identity never
resolves. `registrant_import.resolve_pending_events()` then tries the event's own title
and start — read by `luma_registrants.read_luma_event_metadata` from the two
event-level columns of the first CSV row; no attendee value is used or reported — against
`EventOccurrenceIndex`: the same start instant and normalized title, else the same
Europe/Berlin date and normalized title. This is the rule production's adapter
(`~/prod/events/registrations-2026-11-15-v2/production-run/import-adapter.py`) applied
by hand, now in the reviewed importer. It is accepted only when unambiguous, and refused
— the event stays under `awaiting_identity_events` — when the deciding tier has several
candidates, or when the matched event is held by another provider event: resolved to it
directly in this run, proposed by a second fallback in this run, recorded as its target
by an earlier run (`EventRegistrantImportProgress.event`, kept even while that provider
event is skipped as completed), or carrying provider rows not attributed to this
provider event. When an earlier run's holder and a newcomer both propose the same
event, the holder keeps it.

**Refresh replaces one provider event's rows, not the Event's.** Every imported
`EventRegistration` records the provider event it came from
(`source_event_identifier`, migration
`event_registrants/0003_registration_source_attribution`), and `--refresh` deletes only
that provider event's rows plus unattributed rows written before attribution existed.
So two provider events mapped to one `Event` — by the identities file or by a
fallback — never erase each other. Guarded by
`scripts/tests/test_registrant_import.py::FallbackAcrossRunsTests`, which keeps the
tester's cross-run probe (fallback, then a later direct mapping, then refresh).

**The refresh removal guard.** A refresh deletes what it does not re-read, so
`import_registrants` plans every `--refresh` first (the same readers and gates, no
writes) and refuses before touching a row when the new export would lose more than
**5 people or 10%** of any one provider event, or more than **2%** of everyone the
refreshed events hold — an empty or partial export, or the wrong directory. The refusal
(`refresh_removal_exceeds_threshold`) prints the plan with `refresh_removal_guard` and
its `large_removal_events` (provider event id, people held, people lost), and nothing
is written. `--allow-large-removal` lets a reviewed large refresh through. The dry run
reports `registrations_replaced` (gross: every held row is deleted and rewritten,
unchanged people included) separately from `registrations_removed` (net: people held
whom the new export no longer carries); before this split the dry run printed the
gross figure as "removed". Measured 2026-11-17 against a scratch copy of the
2026-11-16 rebuild with the v2 export and `luma-event-identities.json`: 195 events,
193 planned, **55,882 replaced, 0 removed**, 55,882 unchanged, 6 fallback matches,
guard not tripped. Guarded by
`scripts/tests/test_registrant_import.py::RefreshRemovalGuardTests`. Every accepted match is reported under
`fallback_matched_events` (provider id, title, start, `matched_by`, matched public id)
and every refusal under `fallback_refused_events`; the dry run reports the same.
Measured 2026-11-17 against a scratch copy of the 2026-11-16 rebuild with the v2 export
and `luma-event-identities.json`: of its 8 Luma "awaiting identity" events, **6 resolve**
(2 by exact start, 4 by Berlin date), 0 refused; the other 2 have no registrant row at
all, so there is neither a title to read nor a row to attach.

**Eventbrite has no fallback to give.** Its registrant CSVs carry no event title or
start, and the 6 ids `eventbrite-event-identities.json` leaves unresolved are exactly
the ones with no single title/date anywhere: 3 are `ambiguous` (the listing was reused,
two real events per id) and 3 have no `events.xlsx` row at all. They stay reported under
`awaiting_identity_events` until a person resolves them in that file.

**Luma is not frozen history, and this table is a snapshot rather than a fact.**
New events keep appearing and people keep registering for events we already have:
between the two prepared exports on this machine, 8 events are new and **99 of the
166 they share have different registrant rows — 5 grew, 13 shrank**. A provider export
is therefore not append-only. A normal resumed run skips completed events; use the
registrant importer's explicit `--refresh` mode to replace each event's stored facts
from a newer export. The recurring procedure, last-synchronised record, and what is
lost when Luma access expires are in
[`event-registration-pull.md`](event-registration-pull.md).

### 18 — Mailchimp export, course-cohort registration backfill

| | |
| --- | --- |
| **Upstream** | The same Mailchimp subscribed-audience export `import_mailchimp_event_tags.py`/`import_mailchimp_subscriptions.py` read, e.g. `~/prod/dtc-data/mailchimp-export/` |
| **Script** | `scripts/prod/import_mailchimp_course_tags.py` → `courses/services/mailchimp_course_tag_import.py` |
| **Writes** | `courses.models.Enrollment` rows only — never `CourseRegistration`, never `CourseInterest` (that concept is gated by issue #286, a different thing: these tags name cohorts that already happened, not pre-cohort interest) |
| **Reads** | Only rows carrying a reviewed course-cohort tag (`TAG_COHORT_MAP` in the service module) — the settled owner-approved edition→(family, year) table from issue #15, e.g. `de-zoomcamp-1`/`de-zoomcamp` → 2022, `ml-zoomcamp-2` → 2022; see that module's docstring for the full table |
| **Idempotency** | Safe. `Enrollment`'s `(student, course)` unique constraint backs a `get_or_create` write; a second run changes nothing |
| **Bootstrap** | **No.** Every tag names a cohort that must already exist (from `import_legacy_zoomcamp` and `import_cmp_content`, run first). A missing cohort is skipped and reported (`tags_missing_cohort`), never guessed at or created |

```
uv run --frozen python scripts/prod/import_mailchimp_course_tags.py \
    --database .tmp/local.sqlite3 \
    --export-dir ~/prod/dtc-data/mailchimp-export
```

`--dry-run` computes cohort-match, account-match and enrollment counts through
read-only queries only. A row whose email matches no existing account is skipped and
counted; this importer never creates a `CustomUser`.

### 22 — Project gallery repository enrichment

| | |
| --- | --- |
| **Upstream** | The learner-project gallery's submitted GitHub repositories themselves: README snapshots and live availability probes, analysed offline (issue #416). Not a moving upstream — the reviewed exports are frozen at analysis time |
| **Staging** | `~/prod/dtc-data/content-staging/project_gallery_repo_enrichment.jsonl` (one row per distinct submitted repository) and `project_gallery_structured.jsonl` (the `course-structured-v1` records extracted from the same README snapshots). Measured 2026-09-20: 5,224 enrichment rows, 1,202 of them carrying a structured record |
| **Script** | `scripts/prod/import_project_repo_enrichment.py` |
| **Writes** | `courses.models.ProjectRepoEnrichment` rows: what the repository does, why it is worth reading, observed gaps, topics, availability, coursework-vs-capstone, and the structured record stored whole as JSON on the row |
| **Does not read or write** | Nothing learner-identifying. Score, cohort, course and author facts stay on the submissions; the gallery falls back to plain rendering where a submission's repository has no enrichment row |
| **Idempotency** | Safe. Rows are keyed on the lowercased `owner/name` slug; a replay reports `unchanged` and writes nothing. The two files are cross-checked before any write — a structured record whose repository has no enrichment row refuses with `structured_without_enrichment_row` — and the writes run in one transaction |
| **Bootstrap** | **Yes.** It populates its own table on an empty database and depends on no other source |

```
uv run --frozen python scripts/prod/import_project_repo_enrichment.py \
    --database .tmp/local.sqlite3
```

`--dry-run` validates both files against the target database and reports the
would-be counts without writing. The pair is one reviewed release: re-extracting
a cohort means replacing both staged files together and re-running.

**After each scored project round** the missing repositories are enriched by
`scripts/build_project_repo_enrichment.py` (a hand-started staging builder:
GitHub probe, anonymous README fetch, Z.ai GLM Flash, schema and privacy
validation), which writes a dated pair
(`project_gallery_repo_enrichment-<date>.jsonl` + an empty
`project_gallery_structured-<date>.jsonl`) and a manifest next to the first
release; the same importer then takes them with `--enrichment-source` /
`--structured-source`. Internal (`DataTalksClub`) and private repositories are
never enriched or imported. The procedure, cost and production command are in
`_docs/runbooks/project-enrichment.md` §0. First dated pair: 2026-12-06,
683 rows for the 2026 cohorts.

---

### 23 — Tour page editorial copy

| | |
| --- | --- |
| **Upstream** | The community's own public sources for the About page (`/about`, published as the tour): the 2025 community survey article, the founder's anniversary-interview quotes, and the standing channel descriptions (issue #418). Reviewed editorial, not a moving upstream |
| **Staging** | `~/prod/dtc-data/content-staging/tour_page.json` (`schema_version` 1, one `page` record: hero/week/community/founder copy, the four survey tiles, the eight channel blurbs, https source URLs; `founder_source_url` is the quote's episode page on this site, e.g. `/podcast/s19/e03-datatalksclub-scaling-and-free-courses` — the episode URL scheme `/podcast/sNN/eMM-<slug>`, never the retired `/podcast/sNNeMM/<slug>`, and the optional `founder_question` is the interviewer's question the quote answers, drawn above it). Tour *member stories* do not ride in this file — they arrive through the testimonials staging file as `placement: "tour"` rows via `import_testimonials.py` |
| **Script** | `scripts/prod/import_tour.py` |
| **Writes** | Exactly one `content.models.ContentDocument` (`content_kind` `tour_page`, `stable_key` `tour`) under the `ContentSource` `dtc-tour-page`, through the shared reviewed-release machinery; `/about` reads it at request time via `content.tour_content.tour_page()`, and the homepage's About band reads the same record through `homepage_tour_page()` |
| **Does not read or write** | Nothing learner-identifying and no testimonial rows. Quotation content about members lives in `courses.Testimonial`, imported by the testimonials importer |
| **Idempotency** | Safe. Validation (shape, list sizes, https-only URLs — `javascript:` refuses as `reviewed_tour_invalid`) runs before any mutation; a re-run against an already-imported artifact reports `replayed` and writes nothing |
| **Bootstrap** | **Yes.** It populates its own document on an empty database and depends on no other source |

```
uv run --frozen python scripts/prod/import_tour.py \
    --database .tmp/local.sqlite3
```

`--dry-run` validates the staged record without writing. The page renders with
no fallback when nothing is published: the editorial sections disappear and the
catalogue-backed skeleton remains.

### 24 — Academy session signups → event registrations

| | |
| --- | --- |
| **Upstream** | The Academy signup backend (AWS Lambda, eu-west-1, double opt-in) that the retired `/academy/sessions/` form posted to (source `layoff_proof`). Its rows never lived in this database. The free sessions ("Hireable With AI") are ordinary site events now: people register on the event page, so this is a one-time move of the signups taken before the switch |
| **Staging** | An operator-pulled export of the backend's session signups under `~/prod/dtc-data/academy-signups/` (outside the repository; never copied into a worktree): a JSON array or JSON Lines, or the full `aws dynamodb scan` of the table that §24a reads (typed values are flattened; only `sk = SOURCE#layoff_proof` items are read). Per row only `email`, `sessions`, the confirmation (`confirmed` / `status` / `confirmed_at`), `unsubscribed`, `is_test`, `name`, `created_at`, `consent_version` and `academy_optin` are read; an unconfirmed, unsubscribed or test row is skipped. The backend is the `academy-signup-api` Lambda over the DynamoDB table `academy-signups` (eu-west-1, AWS profile `main`); session signups are the items with `sk = SOURCE#layoff_proof`, and the script's docstring holds the read-only `aws dynamodb scan` that exports them. Pulled 2026-11-25: `academy-signups-2026-11-25.json` (109 items: 75 confirmed real signups exported; 27 unconfirmed, 6 test, 1 without a session choice left out) |
| **Script** | `scripts/prod/import_academy_sessions.py` |
| **Writes** | (1) Events: each session of the synced sessions page (`academy/sessions.md`) is matched to the one event linked to the series at its position, else the one event titled `"<series name> #<n>:…"` (none or several → `unresolved_sessions`, never guessed); the event joins the `EventSeries` whose slug is the page's `calendar_slug` at that position (what `/academy/sessions/` and `/academy/` link by), and through `events.admin_services.update_event` gets `platform="zoom"`, the session's Zoom meeting as `zoom_join_url` and its materials without the legacy "Event link" to `/academy/sessions/`. (2) With `--signups`: one confirmed native `community_base.events.EventRegistration` per confirmed signup and chosen **upcoming** session, linked to the account holding the address if any, with `privacy_notice_version` `academy:<consent version>`, the signup time, `newsletter_consent` empty and `acquisition_metadata` `{source: academy-sessions, academy_session, academy_optin, academy_consent_version}` |
| **Does not read or write** | The backend's track, status, years, location, Bildungsgutschein interest, free text and campaign fields are preserved in the restricted archive (§24a). The import sends no mail. The site's event reminders skip these seats (`acquisition_metadata.source` `academy-sessions` is in `event_registrants.registrant_mail.IMPORTED_SOURCES`), because the Academy Lambda's own EventBridge rule `academy-signup-api-session-reminders` (every 10 minutes) sends their 24h and 1h reminders. An address already registered for the event is left as it is |
| **Idempotency** | Safe. Dry run by default (computed in a rolled-back transaction); `--apply` writes. A second `--apply` reports every event `unchanged` and every seat `already_present`. The report is counts, session ids and public event ids only |
| **Bootstrap** | **No.** It reconciles against the synced Academy pages (step 4's editorial sync) and the events (step 5); it belongs to step 6 |

```
uv run --frozen python scripts/prod/import_academy_sessions.py \
    --database .tmp/local.sqlite3 \
    --signups ~/prod/dtc-data/academy-signups/<export>.json          # dry run
uv run --frozen python scripts/prod/import_academy_sessions.py \
    --database .tmp/local.sqlite3 \
    --signups ~/prod/dtc-data/academy-signups/<export>.json --apply
```

Without `--signups` only the events half runs. On a deployed database use the shared
target selection (`--deployment-target NAME --allow-production-write NAME`) as for the
other step-6 importers.

### 24a — Academy waitlist, syllabus and recording requests → `AcademySignup`

| | |
| --- | --- |
| **Upstream** | The same retired Academy signup backend (`academy-signup-api` Lambda over the DynamoDB table `academy-signups`, eu-west-1, AWS profile `main`). Until December 2026 the waitlist, "send me the syllabus" and QR recording forms posted there; they post to the site now (`academy.signups`, `_docs/runbooks/academy.md` "Forms") |
| **Staging** | An unfiltered operator scan under `~/prod/dtc-data/academy-signups/` (outside the repository). Pull it after the Django forms are live, using the command in the importer docstring. The archive requires the complete raw, typed scan with matching `Count`, `ScannedCount` and item length |
| **Scripts** | `scripts/prod/academy_backend_export.py` and `scripts/prod/import_academy_signups.py` |
| **Writes** | The operator-only `academy_cutover.dynamodb_archive` schema holds the exact typed source items, including old page-view counters, published PDF bytes and session lead details. Native `academy.AcademySignup` rows (`origin = academy-backend`) contain waitlist requests, syllabus requests and one recording request per QR session, including historical timestamps, attribution, answers and test flags. Session seats move with §24 |
| **Mail eligibility** | The import sends no mail. Unconfirmed and unsubscribed rows are imported without a confirmation. Newly imported test requests retain the test flag. A present website request keeps its existing data and can gain a valid upstream confirmation for the same request |
| **Idempotency** | Dry run by default (rolled-back transactions). `--apply` writes. An archive replay reconciles the entire key set and typed contents. A native replay creates no duplicates. Reports contain counts only |
| **Bootstrap** | **No.** It belongs to the one-time production cutover after a fresh website dump, S3 copy and test restore |

```
uv run --frozen python scripts/prod/import_academy_signups.py \
    --database .tmp/local.sqlite3 \
    --signups ~/prod/dtc-data/academy-signups/<scan>.json          # dry run
uv run --frozen python scripts/prod/import_academy_signups.py \
    --database .tmp/local.sqlite3 \
    --signups ~/prod/dtc-data/academy-signups/<scan>.json --apply
```

On production run it through `deploy/oneoff.sh run --input <scan>` with
`--deployment-target website-production --allow-production-write website-production`
and `--signups /oneoff/input/<scan>.json`.

Run the archival import with a database operator's `psql -X` command for the
website primary that reads stdin. The archive is restricted to database
operators. Its `pk`, `sk` and `item` columns store JSON text to preserve every
DynamoDB string, including escaped characters PostgreSQL JSONB cannot store.

```sh
uv run --frozen python scripts/prod/academy_backend_export.py \
    --scan ~/prod/dtc-data/academy-signups/<scan>.json \
    --psql-command "$ACADEMY_OPERATOR_PSQL" [--apply]
```

The website's normal erasure CLI does not have archive access. For an approved
erasure, the database operator must also delete archived items whose `pk`
equals `to_json('SIGNUP#' || lower(btrim(<bound email parameter>)))::text`.
Verify zero matches for that key and report only counts in the restricted
case. Apply the same erasure case to the retained DynamoDB source and handle
the scan and backups under the restricted backup retention process. Do not
replay an archive scan after erasures have been performed on its contents.

### 25 — Podcast episode pictures

Since 2026-12-05 these pictures are **off-site only**: the episode cards (the
`/podcast` timeline, the homepage) draw the episode in HTML from its title and
guests (`templates/public/_event_art.html`), so a new episode needs no picture to
appear. The stored rows feed the episode page's `og:image` (`social`) and the
platforms. A new or renamed episode gets its pictures on demand, rendered by the
deployed banner generator instead of this import:
`manage.py render_speaker_pictures episode <slug> --store`. DataOps takes the
same pictures without storing anything through the CLI,
`dtc podcast pictures download <slug> --format spotify|youtube`
(`event-cli.md`, "Podcast episode artwork"); its `spotify` cover is 1400 x 1400,
drawn at that size, and is not a stored variant.

| | |
| --- | --- |
| **Upstream** | Pictures rendered with banner-generator's `dtc-podcast-episode` template (the episode's exact title and guests and its `DataTalks.Club · S<n> E<n>` season line; the template has no date or time slot). The legacy import read pictures drawn with the `dtc-event-speaker` template |
| **Staging** | `~/prod/dtc-data/episode-pictures-<date>/`: `<slug>.png` (1000 x 1000 card, every episode), `<slug>-yt.png` (1280 x 720 video poster, also the YouTube thumbnail), `<slug>-og.png` (1200 x 630 social preview) |
| **Script** | `scripts/prod/import_podcast_episode_pictures.py` |
| **Writes** | `content.models.PodcastEpisodePicture` rows keyed on `(episode_slug, variant)`, served at `/podcast/<slug>/picture`, `/poster` and `/social` (`content.podcast_pictures`). Every podcast surface draws the dateless card first, the dated event banner only as a fallback (event pages keep the banner); the episode page's video poster and `og:image` read the poster and social rows |
| **Idempotency** | Safe. Every slug must be a published episode before anything is written; a re-run replaces the bytes in place |
| **Bootstrap** | No. It validates slugs against the podcast catalogue, so it runs after the content sync |

```
uv run --frozen python scripts/prod/import_podcast_episode_pictures.py \
    --database .tmp/local.sqlite3 \
    --reviewed-file ~/prod/dtc-data/episode-pictures-2026-11-25
```

### 26 — Podcast episode URLs moved to `/podcast/sNN/eMM-<slug>` (2026-11-26)

Episode pages moved from `/podcast/sNNeMM/<slug>` to `/podcast/sNN/eMM-<slug>` (two-digit
zero padding; season pages are `/podcast/sNN/`). The old form is a 404 with **no
redirects**, by the owner's choice, so every stored link had to move with it:

- `DataTalksClub/content` commit `88e6c36` ("Links: podcast episodes at
  /podcast/sNN/eMM-<slug>") rewrote the 20 old-form links in 10 articles and 3 episode
  `resources` — 14 `/podcast/sNNeMM/<slug>` and 6 legacy `/podcast/<slug>.html` — each
  mapped from the episode's own `podcasts/sNN/eMM.yaml`. `legacy_path` fields and
  `images/podcast/sNNeMM-…jpg` image paths are not page links and were left alone.
- `~/prod/dtc-data/content-staging/tour_page.json`: `founder_source_url` →
  `/podcast/s19/e03-datatalksclub-scaling-and-free-courses` (backup
  `tour_page.before-podurls-2026-11-26.json` next to it).
- `podwiki` needs no source edit: wiki citations are `[[cite:<slug>]]`, resolved to the
  episode's synced public path at sync time, so a re-sync after the content sync is
  enough.

Production, after the release carrying the new URL scheme is on every container, in
this order (the forced content sync rewrites every podcast row's public path, and the
podwiki sync then re-resolves its citations against those paths):

```bash
deploy/oneoff.sh run --name sync-dtc-content -- python manage.py sync_content --source dtc-content --force
deploy/oneoff.sh run --name sync-dtc-podwiki -- python manage.py sync_content --source dtc-podwiki --force
uv run --frozen python scripts/prod/import_tour.py <target>
```

`<target>` is `--deployment-target website-production --allow-production-write
website-production`, as for the other step-6 importers. `--force` is required because the
content and podwiki commits may already be synced. Then check that `/about`, `/podcast`,
the season pages, `/wiki` and the blog link only to `/podcast/sNN/…` URLs that return 200.

### 27 — Newsletter audience merge: CMP + Mailchimp + Relay + website

The rules are in [`email-audience-merge.md`](../architecture/email-audience-merge.md).
This step answers "who is subscribed now" and writes one merged audience. It runs
after the CMP learners (§12), because it reconciles onto existing accounts.

| | |
| --- | --- |
| **Upstream** | A CMP SQLite export (`/data/tmp/rds-export/cmp/rds-prod-<ts>.db`; pick it deliberately and record it), a full Mailchimp audience export (subscribed, unsubscribed and cleaned CSVs, either the UI's Export Audience ZIP or a Marketing API members dump; the latest is `~/prod/dtc-data/mailchimp-export-2026-11-26/`) and a Relay export (`relay-contacts.csv` from the SQL export, or one `relay operator contacts csv-export --full` file per audience/client scope; optionally `relay-category-preferences.csv`). All are read in place under `~/prod`. Missing exports are requested in `~/prod/dtc-data/requests/relay-audience-export-2026-11-26.md` and `~/prod/dtc-data/requests/mailchimp-export.md` |
| **Script** | `scripts/prod/import_email_audience_merge.py`. A typed operator command, never part of a dataset rebuild |
| **Writes** | Into `--output-dir`, which is refused inside the repository: `report.json` (counts only), `relay-import-dtc.csv`, `evidence.jsonl` (real addresses), `site-account-changes.json` (ids). With `--apply`, also `User.newsletter_subscribed`, through `bulk_update`, never stamping `newsletter_preference_changed_at` |
| **Idempotency** | Safe. The output files are byte-identical for the same inputs. A second `--apply` changes no row. It never creates an account and never resubscribes an opt-out |
| **Bootstrap** | **No.** It only reconciles onto existing accounts |

1. Dry run against a local copy and the staged exports. Each run gets a fresh
   directory; never empty an old one:

   ```bash
   uv run --frozen python scripts/prod/import_email_audience_merge.py \
       --database .tmp/audience/dataset.sqlite3 \
       --cmp-export /data/tmp/rds-export/cmp/rds-prod-<ts>.db \
       --mailchimp-export-dir ~/prod/dtc-data/mailchimp-export-<date> \
       --relay-export-dir ~/prod/dtc-data/relay-export-<date> \
       --output-dir ~/prod/dtc-data/email-audience/run-<timestamp>
   ```

2. Review `report.json`:
   - `buckets`: both CMP and Relay subscribed, CMP only, Relay only, Mailchimp
     only, unsubscribed somewhere, bounced or complained, conflicting, no
     consent evidence;
   - `conflicts` and `no_evidence_reasons`;
   - `inputs.*`. `"relay": "missing"` means the merge is incomplete.

   Only counts go into issues or chat.
3. Relay first, dry run then apply, on the Relay host, with the file copied over
   securely and deleted afterwards:

   ```bash
   python manage.py import_audience_csv --csv relay-import-dtc.csv \
       --organization datatalksclub --audience dtc --client dtc-newsletter --dry-run
   ```

   Then run it again without `--dry-run`. Relay keeps existing opt-outs, and the
   file never asks it to resubscribe anyone.
4. The website: rerun step 1 with
   `--deployment-target website-production --allow-production-write website-production --apply`
   in place of `--database`, into a new run directory. Check that its
   `site_accounts.to_true`/`to_false` match the dry run's.

Dry run of 2026-11-26, against the local dataset copy, CMP export
`rds-prod-20261126-153117` and Mailchimp export `mailchimp-export/` (cut around
2026-09-03), with **no Relay export**. The counts are for 165,594 addresses:

| Bucket | Addresses |
| --- | ---: |
| Subscribed, total | 145,048 |
| — both CMP and Relay | 0 (no Relay export) |
| — CMP only | 14,195 |
| — Mailchimp only | 126,298 |
| — CMP and Mailchimp | 4,555 |
| — Relay only | 0 (no Relay export) |
| Unsubscribed somewhere | 7,260 |
| Bounced or complained | 1,400 |
| Conflicting (consent in one source, opt-out in another) | 109 |
| — of which consent is newer than the opt-out | 83 |
| No consent evidence (registration without the box, unconfirmed address) | 11,886 |

On the website it would set 9,282 accounts to not subscribed and 0 to
subscribed. 20,968 subscribed addresses have an account, and 124,080 are
newsletter-only contacts. The `--apply` rehearsal on a scratch copy changed
9,282 rows, and a second run changed 0.

Dry run of 2026-11-27, with the same CMP export and site copy but the Mailchimp
members dump `mailchimp-export-2026-11-26/` (taken 2026-11-26), still with **no
Relay export**. The counts are for 170,167 addresses:

| Bucket | Addresses | Change from 2026-11-26 |
| --- | ---: | ---: |
| Subscribed, total | 144,275 | −773 |
| — CMP only | 13,051 | −1,144 |
| — Mailchimp only | 125,667 | −631 |
| — CMP and Mailchimp | 5,557 | +1,002 |
| Unsubscribed somewhere | 11,640 | +4,380 |
| Bounced or complained | 2,410 | +1,010 |
| Conflicting (consent in one source, opt-out in another) | 254 | +145 |
| — of which consent is newer than the opt-out | 88 | +5 |
| No consent evidence | 11,842 | −44 |

Per address, 4,054 that were subscribed are now unsubscribed and 856 are
suppressed; 4,089 new addresses are subscribed, 40 that had no evidence now
have Mailchimp consent, and 11 resubscribed in Mailchimp. On the website it
would set 9,607 accounts to not subscribed (+325) and 0 to subscribed.

Dry run of 2026-12-01 (`run-20261201-dryrun-1`), with the same inputs as
2026-11-27 and the 2026-08-25 CMP bulk import counted as consent
(`cmp_bulk_import`, decision 1 of the merge rules), still with **no Relay
export**. The counts are for the same 170,167 addresses:

| Bucket | Addresses | Change from 2026-11-27 |
| --- | ---: | ---: |
| Subscribed, total | 156,071 | +11,796 |
| — CMP form only | 12,715 | −336 |
| — CMP bulk import only | 11,796 | +11,796 |
| — Mailchimp only | 119,607 | −6,060 |
| Unsubscribed somewhere | 11,640 | 0 |
| Bounced or complained | 2,410 | 0 |
| Conflicting (consent in one source, opt-out in another) | 1,055 | +801 |
| — of which consent is newer than the opt-out | 88 | 0 |
| No consent evidence (unconfirmed address) | 46 | −11,796 |

The bulk import covers 19,862 addresses: 19,026 are subscribed and 836 stay
out because of an opt-out. On the website it would set 9,175 accounts to not
subscribed (−432) and 0 to subscribed.

### 28 — Event course cohorts and the website Q&A (2026-12-05)

Events now belong to course cohorts (`event_registrants.EventCohort`, schema
migration `event_registrants.0010_eventcohort`) and every event's Q&A is the
website's own room, the cohort's shared one when the cohort has a Q&A host
(`events.cohorts`, [event-qna-integration](../architecture/event-qna-integration.md#shared-cohort-qa-rooms)).
No migration carries data: the links, the hosts and the description cleanup
come through this one reviewed script.

| | |
| --- | --- |
| **Upstream** | A reviewed mapping JSON under `~/prod/dtc-data/event-cohort-mapping-<date>/mapping.json` (2026-12-05: 52 entries — 34 high, 15 medium, 3 low — with `summary.md` beside it). Format in `events/cohort_mapping.py`: a list of `{event_id \| event_public_id \| event_path \| content_id, course_slug, cohort_identifier \| cohort: "<course>/<id>", confidence: high\|medium\|low\|0..1, evidence[, qna_host]}`; extra keys such as `event_title` are ignored, and several event identifiers in one entry must name the same event |
| **Script** | `scripts/prod/import_event_cohorts.py` — three steps, each by its flag: `--mapping` (link events to cohorts; `--min-confidence`, default `high`; `--replace` to move an event already linked elsewhere; `--assign-qna-hosts` gives each mapped cohort without a host its earliest linked event still ahead), `--clean-qna-links` (drop the `qna.dtcdev.click` lines/paragraphs from `description` and `description_html`), `--open-upcoming-qna` (open the still-`draft` rooms of published events not yet ended — rooms made before 2026-12-05 were created `draft`) |
| **Writes** | `event_registrants_eventcohort` rows; `events_event.description`/`description_html` of events with external Q&A links (with `update_fields`, one redacted `core.AuditEvent` `events.qna_links_cleaned` each, digests only); `event_qna_eventqnasession.state` `draft → open` for upcoming events (lifecycle audit) |
| **Idempotency** | Safe. A replay reports `unchanged`, `cleaned: 0`, `opened: 0`. Nothing outside the mapping is ever unlinked; an event linked to a different cohort is refused (`conflict_existing_link`) unless `--replace`; one event mapped to two cohorts is refused (`conflicting_entries`). A link inside a longer paragraph is reported `needs_manual_edit` and that event is left untouched |
| **Bootstrap** | **No.** It links existing events to existing cohorts |
| **Report** | JSON on stdout and `--output`: per-entry outcome, host choices, cleaned event ids and the external room slugs they named — no description text, no personal data |

1. Rehearse on a copy (never the shared preview file) — `--database` is any
   local SQLite path:

   ```bash
   PUBLIC_MEDIA_STORE_BACKEND=local \
   PUBLIC_MEDIA_LOCAL_ROOT=.tmp/production-prep-dataset/media-store \
   uv run --frozen python scripts/prod/import_event_cohorts.py \
       --database .tmp/<copy>.sqlite3 \
       --mapping ~/prod/dtc-data/event-cohort-mapping-2026-12-05/mapping.json \
       --assign-qna-hosts --clean-qna-links --open-upcoming-qna \
       --output ~/prod/dtc-data/event-cohort-mapping-2026-12-05/run-<timestamp>-dry.json
   ```

   Review the medium/low entries in `summary.md`; to take medium ones too, rerun
   with `--min-confidence medium` (low ones should be promoted to `high` in the
   file by a person, not taken wholesale).
2. Add `--apply`, then run it once more to see the replay change nothing.
3. Production, the same flags with the target:

   ```bash
   uv run --frozen python scripts/prod/import_event_cohorts.py \
       --deployment-target website-production \
       --allow-production-write website-production \
       --mapping ~/prod/dtc-data/event-cohort-mapping-2026-12-05/mapping.json \
       --assign-qna-hosts --clean-qna-links --open-upcoming-qna --apply
   ```

   Needs a release with `event_registrants.0010_eventcohort`. Re-run
   `--clean-qna-links` after any later description import (Luma, Eventbrite,
   reviewed content), which may carry the old link back.

Local copy of the preview dataset, 2026-12-05, `--min-confidence high`: 34
linked, 18 skipped below the floor; 1 event cleaned (public id 547, room
`production-ai-agents-for-generative-media`, one line and one paragraph); 2
upcoming draft rooms opened; no cohort host assigned, because every
high-confidence mapped event is already past (a host is only auto-chosen among
events still ahead — name one with `qna_host: true` in the mapping or
`dtc events update <event> --cohort-qna-host`). The replay reported 34
`unchanged`, 0 cleaned, 0 opened.

---

## 8.1 Rebuilding a local dev database end to end

`uv run --frozen python scripts/production_data.py dataset` does the whole rebuild,
in the step table of §11 — run it rather than the steps by hand. It needs an ambient
`DTC_SQLITE_PATH`/`DTC_ENVIRONMENT`/`DJANGO_SETTINGS_MODULE` unset first (a stale
ambient value silently points a command at the wrong database), and reads
`PRODUCTION_PREP_DATASET_ROOT` (portable default `.tmp/production-prep-dataset`; on the Hetzner host, `~/prod/dtc-website-data/production-prep-dataset` is preferred when present, and `.tmp/production-prep-dataset` is a symlink to that copy),
`LEGACY_ZOOMCAMP_SOURCE` (default `~/git/zoomcamp-scoring`; empty skips the legacy
import, a path that is not a checkout refuses), `PRODUCTION_PREP_CMP_SOURCE`,
`PRODUCTION_PREP_COURSE_SOURCE_DIR`, `PRODUCTION_PREP_EDITORIAL_SOURCE_DIR` (default
`<root>/editorial-sources`), `PRODUCTION_PREP_FRESH=1` (refuse an existing database)
and `PRODUCTION_PREP_WITH_REGISTRANTS=1` (opt in to attendee rows, below; off by
default, and only `1`/`true`/`yes` turn it on).
**On a fresh root, `dataset` exits 1 at the media-store check** of
`verify_local_dataset.py`: the rebuild syncs the media *records* but never hydrates the media
*objects* (hydration is a separate operator command, §7), so every record reports missing. That
exit is expected, not a regression. Hydrate the local store offline from the dataset's own
editorial checkouts, then re-run the gate, which should exit 0:

```bash
uv run --frozen python scripts/prod/sync_public_media_hydrate.py \
    --database <root>/dataset.sqlite3 --source checkout \
    --checkout DataTalksClub/content=<root>/editorial-sources/dtc-content \
    --checkout DataTalksClub/datatalksclub.github.io=<root>/editorial-sources/dtc-main-site
uv run --frozen python scripts/production_data.py verify --database <root>/dataset.sqlite3
```

`<root>` is `PRODUCTION_PREP_DATASET_ROOT`. Both commands write and read the store that
`PUBLIC_MEDIA_LOCAL_ROOT` names (default `.local-media/public`), so give them the same
value. Those two `--checkout` repositories are the only ones the synced media records name.

The same order, by hand:

1. `manage.py migrate`
2. Course catalogue, in order: `import_legacy_zoomcamp.py --source-repo ~/git/zoomcamp-scoring`
   (§13), then `scripts/prod/sync_course_repositories.py` against each registered course
   repository checkout (§3), then `scripts/prod/import_cmp_content.py --source <rds export>`
   (§11). CMP runs last because it reconciles.
3. The independent, order-free reviewed one-time imports (§4, §11 item 4):
   `import_sponsors.py`, `import_testimonials.py`, `import_project_repo_enrichment.py`
   (§22), `import_tour.py` (§23).
4. The editorial catalogue (articles/podcasts/books/people/media/wiki/docs/FAQ):
   `manage.py seed_content_sources`, `scripts/content.py editorial-checkouts --database
   <database> --checkout-root <root>`, then for each of `dtc-content`, `dtc-main-site`,
   `dtc-docs`, `dtc-faq`, `dtc-podwiki`:
   `manage.py sync_content --source <slug> --from-disk <root>/<slug>`.
5. `import_events.py` (§14-15) — one call, its legs internally sequenced; the rebuild
   passes the synced `dtc-main-site` checkout's `_data/events.yaml` as discovery's
   type-and-speaker metadata (§14.3).
6. `import_mailchimp_course_tags.py` (§18) — after step 2, since it needs the course
   catalogue's cohorts to already exist.

**Deliberately not part of a routine rebuild** (§11 "Not in the bootstrap order, and
why"): `import_cmp_learners.py` + `import_cmp_learner_history.py` (real accounts and
learner activity — run only when you actually need them, and record which export you
used), `import_event_registrants.py` and the remaining Mailchimp importers (attendee-level
personal data, need provider credentials), and `import_account_reconciliation.py` (merges
real people, no rollback).

`prepare_local_data.py` honours that for registrants too: it imports the Luma and
Eventbrite attendee rows **only with `--with-registrants`**
(`PRODUCTION_PREP_WITH_REGISTRANTS=1` through `production_data.py dataset`; only `1`,
`true` or `yes` opt in — `0`, `false` or anything else does not), and
otherwise reports `event_registrations: {"skipped": "registrants_not_requested"}` and
does not require the Eventbrite export to exist. The Luma export is still read for
event discovery (§14.3) — event identities, not attendees. Before this, the rehearsal
imported registrants unconditionally, so a rebuild could not run without attendee
data.

## 9. What is file-backed and what is database-backed

The owner decided "all the content" moves into the database. **That has happened for
the serving path**: no public request reads a file from the source tree. What survives
of the old arrangement is naming, not behaviour. `content/public_data.py` — the
compatibility layer that kept returning the dict shape the files had — is deleted;
`content/catalogue.py` is a query function per kind, `content/public_routes.py`
holds the route inventory and `content/public_graph.py` the graph safety contract.
The name still shows on `content/media_store.py`'s `PROJECTION_ROOT`. Describe
that as "database-backed, still wearing the projection's name", not as unfinished
ingest. `content/docs_projection.py` is gone: since D7.1 the documentation and
wiki pages are `community_base.knowledge_base` rows read by
`content/docs_reader.py` and `content/wiki_reader.py`.

| Area | Serving path | Source |
| --- | --- | --- |
| Wiki pages (hub, detail, feed, sitemap) | **Database** | `KnowledgeBasePage`, via `content/wiki_reader.py` |
| Wiki search and graph | **Database** | `SyncedDocument` singletons, via `content/catalogue.py` |
| Podcasts (hub, episodes, guests, transcripts, resources) | **Database** | as above |
| Articles (hub, detail) | **Database** | as above |
| Article FAQ accordions | **Database** | `content/article_faq.py` over `ContentDocument` |
| People / authors | **Database** | `ContentDocument` |
| Books | **Database** | `ContentDocument` |
| FAQ (`/faq/`) | **Database** | `content/faq_data.py` over `ContentDocument` |
| Docs (`/docs/`) | **Database** | `content/docs_reader.py` over `KnowledgeBasePage`, assets from `content/docs_assets/` |
| Editorial redirects | **Database** | `ContentDocument` (the route manifest is one document) |
| Media (`/images/…`) | **Database record + object store** | record from `ContentDocument`, bytes from the store (`content/media_store.py`) |
| Event listing, descriptions and links | **Database** | `events.EventContent` / `EventLink` |
| Event speakers | **Database** ⋈ **database** | `events.EventSpeaker`, biography joined from the person's catalogue record at request time (`content/event_speakers.py`) |
| Event detail | **Database** | `Event` identity, `EventContent`, `EventQnaSession`, registration totals |
| Sitemaps | **Database** | catalogue sections plus `Cohort` for courses |
| Courses / curriculum | **Database** | `courses` models |
| Sponsors | **Database** | `core.models.Sponsor` |
| Testimonials | **Database** | `courses.models.Testimonial` |
| Certificates | **Database** | `Enrollment.certificate_url` |

The one file a public request still touches is the wiki's default social card,
`content/wiki_assets/og-default.png` — a design asset that ships with the app, and the
route serving it still checks the published manifest first. `content/media_store.py`'s
`media_records()` — the record set of the media operator tooling and the offline fixture
store — is `content.catalogue.media()`, the same synced rows the `/images/…` view
resolves from; it no longer reads the staged `media.json` (issue #463).

### The pipeline, and what is still wired to nothing

`content/models.py` defines `ContentSource`, `ContentRelease`, `ActiveContentPath`,
`ContentDocument`, `ContentRelation`, `ContentAsset`.

- **`ContentSource`** is the repository registry — written by
  `content_sync/course_repository_registration.py`, read by
  `scripts/prod/sync_course_repositories.py` and the webhook view. It is not a content
  store and never was.
- **`ContentDocument`, `ContentRelease`, `ActiveContentPath` and `ContentAsset` are
  dead for the editorial catalogue, FAQ and docs.** `import_public_content.py`,
  `import_faq.py` and `import_docs.py`, which used to write those three collections
  into this mechanism, are gone — `content/catalogue.py`, `content/faq_data.py` and
  `content/docs_projection.py` read `content.models.SyncedDocument` rows now, written
  by the live `community_base.content_sync` engine. Nothing in this repository writes
  `ContentDocument`/`ContentRelease` for those three collections any more, and nothing
  reads them for a public request either.
- **The staged release half is gone.** *Historical:* `content_sync/dtc_content/`
  (including `prepare_dtc_content_candidate`, which would have turned a pushed
  `DataTalksClub/content` revision into a `ContentRelease`), `scripts/prod/sync_content.py`,
  `scripts/prod/sync_content_verify.py` and `manage.py verify_dtc_content` were deleted in
  `1cd976a4` because nothing that serves a request read their output. The current owner of
  editorial synchronisation is `community_base.content_sync` with the parsers in
  `content/sync_parsers/`, writing `SyncedDocument` rows directly.

So the database is the serving path, and editorial content arrives through
`manage.py sync_content` (from the GitHub archive, against a checkout with `--from-disk`, or from its webhook).
There is no out-of-band drift report for `DataTalksClub/content` any more (§10.3).

---

## 10. How we check that content is synchronised

Once content is push-synchronised the operational question is *"is what we are
serving actually what the content repository says?"* — at any moment, not only at
import time. **Neither `DataTalksClub/content` nor the course repositories has an
out-of-band check today.** *Historical:* the editorial drift report
(`scripts/prod/sync_content_verify.py`, behind the retired `scripts/content.py checkout`
and `drift` commands) compared `ContentRelease` rows that no public request reads any
more, and was deleted with the staged pipeline in `1cd976a4` (issue #427 removed the
wrappers). For the editorial repository the sync itself is the convergence step: each
`content/sync_parsers/` parser keys a `SyncedDocument` on its source path, skips a
record whose source checksum is unchanged, records the source revision in the record's
provenance, and deletes only its own source's rows of its own kind. §10.3's course
section is still a design rather than a tool.

### 10.1 What already exists

The mechanisms that still exist, each solving part of the problem for a different source.

| Mechanism | Compares | Runs | Catches |
| --- | --- | --- | --- |
| `manage.py sync_content` (`community_base.content_sync`) | a checkout's files against the stored `SyncedDocument` checksums, per source and kind | by hand / webhook | creates, updates and deletes rows to match the checkout; a parser refusal leaves that kind's rows and the source's last synced revision unchanged |
| `CourseCurriculumImportRun` + `replayed` | this commit against previously applied runs | during ingest | re-applying a commit; a commit that produces a different manifest checksum |
| `scripts/prod/sync_public_media_verify.py` | the synced media rows (`content.catalogue.media()`) against the object store, **both directions** | by hand / ops | missing, unreadable, mismatched and **orphaned** objects; exit 2 on a database with no synced media |
| `ci/content_update.py` | on-disk artifact digests against `manifest.json`, per family | CI | a hand-edited projection artifact |

*Historical, deleted in `1cd976a4`:* `scripts/prod/sync_content_verify.py` (served
`ContentRelease` catalogue against a checkout), `manage.py verify_dtc_content` (a
checkout against pinned contract constants) and `content_sync/dtc_content/parity.py`
(adapter bundle against the committed projection). The descriptions of them below are
kept as history for the course-repository design; none of them can be run.

Detail worth knowing at 2am:

**`replayed`** (`courses/services/curriculum_import.py:876`) means *this exact commit
and parser version was already applied; nothing was written*. It is reported by
`scripts/prod/sync_course_repositories.py` as `" (replayed)"` and in the JSON summary. It also
re-asserts the projection still exists — a missing Course or Cohort raises
`idempotent_projection_missing` (`:833, :841`). Guards `source_commit_checksum_conflict`
and `source_import_identity_conflict` (`:882, :885`) fire when the same commit
produces a different manifest checksum or a different repository identity. **This is
the closest thing in the tree to a real drift assertion.**

*Historical (deleted):* **`verify_dtc_content`** (`content_sync/dtc_content/repository.py:290-355`) asserted:
absolute non-symlink checkout, `git rev-parse --show-toplevel` matches,
**`HEAD == expected_commit`**, `origin` in the allowlist, **`git status --porcelain`
empty**, then materialised the commit tree into a temp dir and re-parsed everything
against `DTC_CONTENT_CONTRACT`. Fully offline, no database. But it needed git, a full
clone on the box, and scratch space under `<repo>/.tmp/content-verification` — it was a
**CI gate, not an operator health check**, and it compared against *hardcoded* pins,
never against upstream HEAD.

*Historical (deleted):* **`parity.py:311`** was 90% of an editorial drift check. It proved the adapter
bundle equals what the projection serves, modulo eight declared transforms, down to
per-record provenance, route contract identity, media content type/size/checksum, and
two canonical digests. Its two limits: it is **pinned to `ACCEPTED_CONTENT_COMMIT`**
(`parity.py:318`, gated at `repository.py:353-355`), so it verifies *a historical
acceptance* rather than today's upstream; and it only iterates projection → bundle
(`:410-415`, `projection_document_missing`), never bundle → projection.

**`sync_public_media_verify.py`** (`content/media_tooling.py` `verify_media`, over the synced media rows) is **the only true
bidirectional set-diff in the codebase** — `missing` / `unreadable` / `mismatched`
from the record side, `extra` from the store side, `clean` overall, non-zero exit.
Copy its report shape.

### 10.2 What a drift check must assert, and what is closest today

The third column is the closest existing mechanism for each class. It is the state for
every source; the editorial-only report that once answered all four classes for
`DataTalksClub/content` was retired (below).

| Question | Assert | Closest existing |
| --- | --- | --- |
| **(a)** Upstream document never arrived | for every upstream path admitted by `path_allowlist`, a served record exists at its identity; report `upstream − served` | `parity.py:410-415` — but **inverted** and frozen-commit gated. Counts-only: `EXPECTED_COUNTS` + `_validate_collection` (`build_public_projection.py:2469`). Shape to copy: `verify_media` `report.missing` |
| **(b)** We serve what upstream deleted | the reverse diff `served − upstream` | `curriculum_import.py:583-588, 697-699, 751-777` reconciles deletions **during** ingest (with `protected_question_removal` when submissions exist) but never detects out of band. `media_tooling.py:344-352` `report.extra` is the only orphan detector |
| **(c)** Upstream changed, we did not re-ingest | recompute per-record digest from upstream, compare to stored | Course rows store `source_checksum` (`curriculum_import.py:257`) — but it digests the **parsed dataclass**, not file bytes, so comparison requires re-parsing. `manifest_checksum` conflict (`:876-877`) fires only inside an ingest of the same commit. Editorial: `provenance.checksum` is stored in every projection record and **nothing recomputes it from upstream** |
| **(d)** Our commit is behind upstream HEAD | resolve `refs/heads/<branch>` upstream, compare to ingested commit, assert ancestry not fork | **Nothing does this.** No code path resolves an upstream ref. Closest: `course_repository_checkout.py:77` `commit_is_public` answers "is our commit on the public remote?" — one `git rev-parse <remote>/<branch>` from answering "is it the tip?". `scripts/content.py checkouts` already prints upstream HEAD per source and compares it to nothing |

*Historical:* between #323 and `1cd976a4`, `scripts/prod/sync_content_verify.py`
answered all four classes for `DataTalksClub/content` as JSON report buckets over the
`ContentRelease` catalogue. That catalogue is no longer what a request serves, so the
report was deleted rather than re-pointed. For the live `SyncedDocument` rows, (a), (b)
and (c) are closed by running `manage.py sync_content` itself — the parsers create,
delete and checksum-update per source and kind — and (d) is answered by comparing the
source's `last_synced_commit` with the upstream branch by hand.

**The schema is still waiting, and the check deliberately does not touch it.**
`ContentSource` declares `last_webhook_at` (`content/models.py:70`),
`last_reconciled_at` (`:71`), `pending_follow_up` (`:73`) and
`freshness_target_minutes` (`:74`). All four still have **zero writers and zero readers**
anywhere in the tree. `last_successful_commit` (`:65`) is the "what we hold" pointer and is written
only by the unused release pipeline — the course-repository route never sets it.

### 10.3 How an operator runs it

**For `DataTalksClub/content` there is no separate drift command any more.**
*Historical:* the singular `scripts/content.py checkout` and `scripts/content.py drift`
commands wrapped `scripts/prod/sync_content_verify.py`, which was deleted with the
staged pipeline in `1cd976a4`; issue #427 removed the wrappers. Do not look for them,
and do not confuse the plural course-repository `scripts/content.py checkouts` (§3),
which never covered this repository.

**`DataTalksClub/content` is synchronised automatically by CI/CD.**
`.github/workflows/content-sync.yml` is dispatched every ten minutes by the operator
host's `dtc-website-content-sync.timer` (alexeygrigorev/machine-management
`deployments/`, installed with `deployments/install-dtc-website-content-sync.sh`). Its own
GitHub cron stays only as a safety net: GitHub throttles scheduled workflows to about two
runs a day (53 between 20 Nov and 11 Dec 2026), and until the timer existed a content push
stayed unpublished until somebody dispatched the workflow by hand. The workflow also runs
on manual dispatch (with an
optional `force` input) and on a `repository_dispatch` of type `content-push`. Each run
compares the content repository's HEAD with the production source's
`last_synced_commit`; when they differ it asks production to sync and waits for the
resulting sync log, failing the run if the sync fails. The endpoint is
`/api/content-sync/ci/` (`content_sync/ci_trigger.py`): `GET` reports the source state and
latest sync log, `POST` starts `sync_content_source` in the background (a full sync takes
about a minute, longer than the CDN waits for an origin response) and answers 202.
The sync runs in a thread of a serving web container, so a deploy or restart can kill
it mid-run (2026-12-07 16:16 UTC: a prod promote two minutes into a dtc-content sync
left its `SyncLog` `running` forever and the workflow timed out). While a CI-started
sync runs it refreshes the source's `sync_locked_at` every 15 s; `GET`/`POST` reap a
`running` log whose lock is gone or older than 90 s as `failed` with an `interrupted:`
error and release the lock, and the workflow re-requests such a sync up to twice.
A by-hand `manage.py sync_content` of a CI source does not heartbeat, so a CI run
during it may reap its log after 90 s; the hand run still writes its own final status.

**A parser change and the content that needs it ship importer-first.** The sync
runs in production with the importers of the release production serves, and a
release lands only after its certification and the next 30-minute promotion; the
content repository's HEAD is read within ten minutes. A push that needs a newer
importer than production runs fails every sync as `partial` until the release
lands: the other content kinds still sync, the refused kind keeps its previous
rows, and `last_synced_commit` does not advance. On 11 Dec 2026
`DataTalksClub/content` commit `d8c8adc` moved `newsletter.yaml`'s `issue_parts`
to `example_title`/`example_url` at 22:19 UTC, 63 minutes before website
`df50958d9` (the importer for those fields) reached production (`dbab9f3` →
`997b7cc`), and the six sync runs from 22:23 to 23:13 UTC failed with
`newsletter page issue_parts entry rejected: newsletter.yaml`. So push the parser
change first, wait until `https://datatalks.club/health/ready` reports its
commit, then push the content. `DataTalksClub/content`'s "Validate content"
workflow holds each push to that order: it runs
`manage.py check_content_checkout` from the website commit production serves over
the pushed tree (the sync's discovery and nothing after it: no row, no media, no
`SyncLog`), so a file the running importers refuse fails that repository's CI with
the sync's own message. Before pushing a schema change by hand, run the same
command from a website checkout: `uv run --frozen python manage.py
check_content_checkout <content-checkout>`.

There is no shared secret. The workflow presents a GitHub Actions OIDC token for the
audience in `settings.CONTENT_SYNC_CI`; production verifies it against GitHub's signing
keys and accepts only this repository (name and immutable id), this workflow file on
`refs/heads/main`, and the three triggers above. Only the sources listed in
`CONTENT_SYNC_CI["sources"]` (today `dtc-content`, `dtc-faq`, `dtc-docs` and `dtc-podwiki` for
the `/wiki/` pages; the workflow runs them one after the other as a matrix, the wiki last
because its graph and search corpus resolve podcast, book and people paths from the other
sources' rows) can be synced this way. The content
repositories have no webhook to production; the timer publishes a push within ten minutes.
To publish at once, dispatch the workflow yourself
(`gh workflow run content-sync.yml -R DataTalksClub/website`; add
`-f force=true` to re-run the parsers at an already synchronised commit). If the web
process restarts mid-sync, the engine's source lock expires after ten minutes and the next
timer run converges.

The manual commands below remain for the other sources and for break-glass use; they are
not how the CI sources are published.

To bring the served editorial rows up to the source repository by hand, run the sync itself.
**On production, sync straight from GitHub — no checkout, no `--from-disk`:**

```bash
deploy/oneoff.sh run --name sync-dtc-content -- python manage.py sync_content --source dtc-content
deploy/oneoff.sh run --name sync-dtc-main-site -- python manage.py sync_content --source dtc-main-site
```

Without `--from-disk` the engine resolves the default branch's HEAD from the git ref
advertisement (`github.com/<repo>.git/info/refs`), streams that commit's tarball from
`codeload.github.com` to a private temporary directory, and extracts it under the
same rules as a checkout: no absolute or `..` paths, no hard links or special files, and no
symlinks outside a top-level dot-directory (issue #462). It needs no `git` binary, which the
production container does not have. Do not stream commits into a scratch directory, and do
not put a fake `git` on `PATH` to satisfy `--from-disk`: `--from-disk` reads the commit with
`git rev-parse HEAD` and is for a local checkout only. Without `--force` a source whose
`last_synced_commit` is already HEAD reports `skipped`; pass `--force` to re-run the parsers
at the same commit (`--force` also includes disabled sources, so always pair it with
`--source`).

**GitHub quota and failures.** Production has no GitHub App
credentials (`CONTENT_SYNC_GITHUB_*` are unset), so the public sources are read
anonymously. A CI-started sync uses the HEAD the workflow resolved with its own token and
downloads it from codeload (`content_sync.ci_trigger.PinnedCommitGitHubClient`), which is
not charged against the REST API's anonymous quota of 60 requests an hour per IP, which every container on contabo-a shares;
on 2026-12-09 from ~15:52 UTC the sign-in keep-warm (`HEAD https://api.github.com/` from every Gunicorn worker every 60-90 s, since fixed to the uncharged `/rate_limit`) exhausted that quota and failed every sync with `GitHub request
failed with status 403`. Manual syncs also resolve HEAD from the git ref advertisement and
download from codeload (`DataTalksClub/community-base#430`, `v0.5.52`), and refusals name
rate limit vs credentials, quota and reset time. A
failed CI-started sync also logs `content_sync_failed source=… sync_log_id=… errors=…` and
queues an ops-alert mail (`core.operator_alerts`, event `content_sync_failed`) to
`OPS_ALERT_EMAIL`. A private source would need a GitHub App installation token (the
three `CONTENT_SYNC_GITHUB_*` settings), never a personal token.

**Archive bound.** `COMMUNITY_BASE["CONTENT_SYNC_MAX_ARCHIVE_BYTES"]` caps both the
compressed tarball and the summed size of its extracted files; a larger archive fails the
sync with `GitHub archive exceeds configured size limit` and writes nothing. The package
default is 100 MB, below the two image-heavy repositories (measured 2026-11-17: content
150 MB compressed / 170 MB extracted, main site 154 MB / 176 MB; docs, FAQ and podwiki are
each under 30 MB), so `website/settings/base.py` sets 400 MB — a 2x margin over the largest.
A sync needs roughly three times the extracted size in scratch disk (tarball, extracted tree,
immutable snapshot), about 0.5 GB today. When a repository approaches the bound, re-measure
and raise the setting in a reviewed change; never work around it at the command line. The
bound and the extraction refusals are covered by `GitHubArchiveSyncTests` in
`content/tests/test_sync_parsers.py`.

A local checkout still works for development and the local rebuild (§8.1):

```bash
uv run --frozen python manage.py sync_content --source dtc-content --from-disk <checkout>
```

It is source-scoped and checksum-driven: an unchanged record is reported `unchanged`, a
file a parser refuses fails that content kind without touching its rows, and the
source's `last_synced_commit` advances only on a run with no errors. A record's change
checksum covers every input it derives from, not only the file it is keyed on: a podcast
episode updates when only its transcript file changes, or when an episode its resources
link to moves (issue #464), and an article updates when an embedded image is replaced at a
new size. Commit-scoped provenance (`revision`, `source_url`) is left out of that checksum,
so a push that touches none of a record's inputs leaves the row alone. The first sync after
this rule shipped reports every podcast and article `updated` once; existing transcript-only
edits that never reached the database need one `--force` run of `dtc-content` if its
`last_synced_commit` is already HEAD.

**For the course repositories there is still no such check.** What follows is the design
it would be built from, unchanged except that its step 7 is struck:

1. **Enumerate** sources exactly as `sync_course_repositories.select_sources` does
   (`:77-111`) — `ContentSource.objects.filter(enabled=True, adapter_type=…)`.
2. **Resolve upstream HEAD** with the same offline git primitives as
   `course_repository_checkout._git`, plus `git rev-parse <remote>/<branch>`; reuse
   `commit_is_public` for ancestry. Compare to the ingested commit → **(d)**.
3. **Read the snapshot** through the already-shared reader path
   (`read_course_repository_checkout` / `fetch_course_repository_snapshot` →
   `read_course_repository_archive`). Same tar, same ceilings, no second
   implementation.
4. **Parse and digest** with `parse_course_repository` and `_checksum`. **Never write.**
5. **Diff** against the served side by stable identity (absent-in-served → **a**,
   absent-in-upstream → **b**) and by digest (→ **c**).
6. **Emit** one line of sorted JSON; exit non-zero unless clean — the house style of
   `sync_public_media_verify.py:52-53` and `sync_course_repositories.py:449`.
7. ~~**Record** the outcome in `last_reconciled_at` and `pending_follow_up`, using
   `freshness_target_minutes` as the staleness threshold for (d).~~ **Struck.** That is
   a write, it belongs to #273, and the retired editorial check did not do it. A
   course-repository check must not either until #273 says what those fields mean.

One thing the retired editorial check settled that this sketch got wrong: the served side is the
**database**, not `~/prod/dtc-data/content-staging/public_projection/*.json`, and `parity.py` is not
the way in. `parity.py` is pinned to `ACCEPTED_CONTENT_COMMIT` and only iterates
projection → bundle; that check read the served rows and diffed both directions,
which is why it needed neither the adapter nor the bundle.

### 10.2 Should the content repo reuse the course-repository machinery?

**Yes, and it is not a close call.**

The course-repository ingest already solves exactly this problem: one implementation
(`content_sync/course_repository_ingest.py`) shared by a signed push webhook and
`scripts/prod/sync_course_repositories.py`, with the repository list coming from registered
`ContentSource` rows rather than a hardcoded list. The owner was explicit when that
was built that the two transports must use the same code, and the reason holds here:
a second entry point is a second set of bugs and a second answer to "what is
registered".

`DataTalksClub/content` is the same shape of problem — a GitHub repository whose
pushes should land in our database — and it is *already* modelled as a `ContentSource`
and synchronised by `community_base.content_sync` into `SyncedDocument` rows (the
staged `content_sync/dtc_content/` contract that once described it was deleted in
`1cd976a4`). `scripts/prod/__init__.py` states the intent directly: the
course-repository path *"is the shape the rest of this package is being gathered
into; adding a second entry point for it would undo it."*

What genuinely differs, and needs care rather than a separate pipeline:

- **Content kinds.** The course ingest writes curriculum models; the content adapter
  produces `ContentDocument`/`ContentRelation`/`ContentAsset`. That is an adapter
  difference, which `ContentSource.adapter_type` already exists to express.
- **Media.** Course repositories carry no 154 MB of images. Content ingest has to
  hand assets to the object store and rewrite references (§7). This is the real new
  work.
- **The read side is dead** (§9). Ingest without switching the views over changes
  nothing a visitor sees.

---

## 11. Ordering, and what to run

### Bootstrap order

1. `manage.py migrate` — **required first, and it seeds no content.** Exactly one
   data-bearing migration survives repo-wide (`courses/0002_simplify_registration_counts.py`)
   and it publishes nothing. Event identities, homepage testimonials and the sponsor
   directory used to arrive this way; they are explicit imports now.
2. **A bootstrapping importer, in the order below.** An importer either *bootstraps* —
   it can populate a database holding no prior rows of its own domain — or it
   *reconciles*, matching upstream rows against rows already present and writing
   nothing where it finds no match. Running a reconciler first is not an error, it is a
   silent no-op, which is the trap. A module that bootstraps declares
   `BOOTSTRAPS_EMPTY_DATABASE = True`; the rest either declare it `False` or, like
   `import_account_reconciliation`, declare nothing and are read as not bootstrapping.
   `scripts/prod/__init__.py` lists the bootstrapping set in
   `BOOTSTRAPPING_ENTRY_POINTS`, and `scripts/tests/test_prod_conventions.py` checks the
   two agree. Nine modules bootstrap today — `import_cmp_content`, `import_cmp_learners`,
   `import_legacy_zoomcamp`, `import_project_repo_enrichment`, `import_sponsors`,
   `import_testimonials`, `import_tour`, `sync_course_repositories` and
   `sync_course_repository_sources` — and the rest do not, among them `import_events`,
   `import_event_registrants`, `import_mailchimp_event_tags`,
   `import_mailchimp_subscriptions`, `import_mailchimp_course_tags`,
   `import_cmp_learner_history`, `import_account_reconciliation`,
   `import_shared_course_platform` and the three media `sync_public_media_*` scripts
   (which read the synced media rows and refuse an empty database).
   `import_cmp_learner_history` is the sharpest case — on a database without
   `import_cmp_content` and `import_cmp_learners` it resolves nothing, writes nothing
   and reports success.
3. **Course catalogue, in the declared order** (`COURSE_CATALOGUE_ORDER`, same module):
   `import_legacy_zoomcamp` (the frozen pre-2024 editions, which nothing else has), then
   `scripts/content.py sources` / `checkouts` / `pull`
   (`sync_course_repositories` — the git-synchronized upstream, which owns module and
   unit curricula, and the only networked step), then
   `scripts/prod/import_cmp_content.py`, which is run directly with
   `--database <database> --source <export>`. **CMP runs last because it
   reconciles.** It no longer needs a placeholder seeder to reconcile against — it
   mints its own cohort and family from the reviewed catalogue — but the reverse
   order still refuses on a homework slug collision the first time one cohort is
   described by both CMP and a repository.
   `scripts/tests/test_prepare_local_data_order.py` holds the orchestrator to it.
4. `scripts/prod/import_sponsors.py`, `import_testimonials.py`,
   `import_project_repo_enrichment.py` (§22), `import_tour.py` (§23) — the reviewed one-time
   inputs under `~/prod/dtc-data/content-staging/` (outside this repository). All
   bootstrap; none depends on another. `import_public_content.py`, `import_faq.py`
   and `import_docs.py` used to be part of this step; they were removed once
   `content/catalogue.py`, `content/docs_projection.py` and `content/faq_data.py`
   moved to reading `content.models.SyncedDocument` exclusively — the live
   `community_base.content_sync` engine (`manage.py sync_content` against a real
   checkout, or its webhook) is the only way that content arrives now.
   **Decided (issue #463): a rebuild runs the live editorial sync.** After the one-time
   imports, `scripts/prepare_local_data.py` runs `manage.py seed_content_sources` and
   then `manage.py sync_content --source <slug> --from-disk <root>/<slug>` for each of
   the five declared editorial sources (`dtc-content`, `dtc-main-site`, `dtc-docs`,
   `dtc-faq`, `dtc-podwiki`), from disposable checkouts that
   `scripts/content.py editorial-checkouts` plans from the seeded `ContentSource` rows
   and refreshes through `scripts/checkout_refresh.py`. Any sync that does not finish
   `success` fails the run, naming the slug (`editorial_sync_failed_<slug>`). The
   rehearsal stays offline-capable: without `--editorial-checkout-root` it records
   `editorial: {"skipped": "checkout_root_not_supplied"}`, and
   `scripts/verify_local_dataset.py`'s editorial gate stays strict and fails such a
   dataset, because it is incomplete. `dtc-faq` and `dtc-docs` track `.claude/skills`
   symlinks; the pinned community-base (v0.5.29, #462) skips them, see "Symlinks" above.
5. `scripts/prod/import_events.py`, whose own `run()` performs five legs in a fixed
   order because each reconciles against the one before it: identity import (§14),
   content import (§14.2), the Eventbrite description-precedence overlay (landed
   2026-09-11 — overwrites the row content import just wrote, for every event whose
   Eventbrite id resolves against `~/prod/dtc-data/eventbrite-event-identities.json`;
   see `events.eventbrite_content`), new-event identity discovery (§14.3), staged
   content for those events (§14.4). Run it before anything else event-related.
6. `scripts/prod/import_event_registrants.py` — both providers now: `--luma-source`
   (always run) and, since 2026-09-11, `--eventbrite-source`/`--eventbrite-identities`
   (opt-in; a one-time backfill against Eventbrite's frozen export, not a recurring
   pull — see `_docs/runbooks/event-registration-pull.md` §4.5b) — and the Mailchimp
   importers, which reconcile against the events step 5 wrote. Then
   `scripts/prod/import_academy_sessions.py` (§24): it turns the free Academy
   sessions into Zoom events in their series and, with `--signups`, moves the Academy
   backend's confirmed session signups onto the upcoming events — after the editorial
   sync (step 4) and the events (step 5), dry run first, `--apply` to write. They have
   no Make target on purpose — see "Not in the bootstrap order, and why" below.
   **2026-11-25 Eventbrite top-up.** A second Eventbrite pull
   (`~/prod/dtc-data/eventbrite-export-2026-11-25/`, 26 events of May–Sep 2023 that
   aggregate-v1 lacks) is staged as `~/prod/dtc-data/eventbrite-staged-2026-11-25/
   aggregate-v2.zip` (aggregate-v1 plus the 26 CSVs) with the extended reviewed
   identities `~/prod/dtc-data/eventbrite-event-identities-2026-11-25.json` (+28
   resolved ids). Those CSVs are Eventbrite's current attendee report (`Order ID`,
   `Barcode number`, no status column, a trailing totals line); the reader takes
   either header per file (§16/17). Already-imported events are skipped as
   completed, so the run only adds the new events. Dry run first, then the same
   command without `--dry-run`:

   ```bash
   uv run --frozen python scripts/prod/import_event_registrants.py \
       --database … --luma-source … \
       --eventbrite-source ~/prod/dtc-data/eventbrite-staged-2026-11-25/aggregate-v2.zip \
       --eventbrite-identities ~/prod/dtc-data/eventbrite-event-identities-2026-11-25.json \
       --dry-run
   ```

   Local dataset, 2026-11-25: 26 events planned and written, 2,399 rows, 0 skipped,
   203 already completed, the same 6 awaiting identity.
7. **2026-11-25 local-work catch-up, on production** (production is never rebuilt —
   these commands carry the day's local data to it; dry run each first):
   1. Release current `main` (schema `event_registrants` 0004–0008: banner chunks,
      completeness triggers, `EventSponsor`). Every command below needs it.
   2. `import_event_duplicate_merges.py --pairs-file
      ~/prod/dtc-data/event-merges-2026-11-25.json` (§14.6).
   3. `import_event_backfill.py --manifest
      ~/prod/dtc-data/event-backfill-2026-11-25/manifest.json` (§14.6).
   4. `import_academy_sessions.py` — the Hireable With AI series, Zoom links and
      materials (events half needs no input; `--signups` once the Academy backend
      export is staged) (§24).
   5. `import_event_registrants.py --luma-source
      ~/prod/dtc-data/luma-export-2026-11-25-staged/luma-aggregate-v1 --refresh` (the
      2026-11-25 Luma pull, 19 events, 4 awaiting identity) and the Eventbrite command
      above with `aggregate-v2.zip` — production holds no Eventbrite rows yet, so it
      imports all 229 resolvable events, not only the 26 new ones.
   6. `import_podcast_episode_pictures.py --reviewed-file
      ~/prod/dtc-data/episode-pictures-2026-11-25` (§25), after the content sync.
   7. Content: `gh workflow run content-sync.yml -R DataTalksClub/website` (syncs the CI
      sources of §10.3, `dtc-podwiki` included); `dtc-main-site` by hand
      (`sync_content --source dtc-main-site`, §10.3). Verify each source's
      `last_synced_commit` is its `origin/main`.

### The rebuild step table

`scripts/production_data.py dataset` issues exactly the three commands below, once each.
`scripts/prepare_local_data.py` is the single owner of every nested step — `migrate`
and source registration run there and nowhere else, so `PRODUCTION_PREP_FRESH=1`
finds the database absent — and runs them in `STEP_ORDER`
(`scripts/prepare_local_data.py`); the course steps follow `COURSE_CATALOGUE_ORDER`.
`scripts/tests/test_production_data.py` holds the code to this table verbatim.

| Step | What it does |
| --- | --- |
| `scripts/rebuild_gate.py` | refuses an unsafe dataset path, removes the old database |
| `scripts/prepare_local_data.py` | owns every step below, in this order |
| ↳ `migrate` | `manage.py migrate` on the absent (fresh) database |
| ↳ `course_catalog` | `manage.py seed_local_courses` |
| ↳ `course_repository_sources` | registers the pinned course-repository sources |
| ↳ `legacy_zoomcamp` | `import_legacy_zoomcamp`, with `--legacy-zoomcamp-source` |
| ↳ `course_repository_checkouts` | `scripts/content.py checkouts`, with `--refresh-checkouts` |
| ↳ `course_modules` | `sync_course_repositories` pull from the checkouts |
| ↳ `cmp_content` | the CMP content reconcile, with `--cmp-source-db` |
| ↳ `one_time_imports` | sponsors, testimonials, tour, project-gallery enrichment |
| ↳ `editorial_seed` | `manage.py seed_content_sources`, with `--editorial-checkout-root` |
| ↳ `editorial_checkouts` | `scripts/content.py editorial-checkouts`, with `--refresh-checkouts` |
| ↳ `editorial_sync` | `sync_content --source <slug> --from-disk <root>/<slug>`, five sources |
| ↳ `events` | `import_events.run()` + events.yaml leg; registrants with `--with-registrants` |
| `scripts/verify_local_dataset.py` | the dataset gate, editorial and media store included |

`scripts/production_data.py bootstrap` is the same sequence: the legacy Zoomcamp import
used to be its only addition, and it now runs inside the rehearsal for every rebuild.
`IMPORT_LEGACY_ZOOMCAMP_ARGS` is gone with the separate pre-step; run
`scripts/prod/import_legacy_zoomcamp.py` directly for `--edition`, `--skip-*` or
`--no-homework-content`.

The orchestrator runs the whole of step 5 by composing `import_events.run()` itself —
one call, all its legs, in the fixed order, under its single transaction, after the
editorial block — and `verify_local_dataset.py` reports `database_event_identities` and
`database_event_content` separately, because an identity alone publishes no page. No
runner has an `import-events` call of its own: the rehearsal already ran the pipeline,
and a second pass would re-parse both provider exports and re-run every leg to
compensate for drift the first pass had not produced. Read
`_docs/runbooks/local-course-modules-preparation.md` for prerequisites.

### Not in the bootstrap order, and why

`scripts/production_data.py bootstrap` runs steps 1–5 and stops. Three groups of entry
points are deliberately outside it, and the exclusions are checked by
`scripts/tests/test_prod_conventions.py` rather than left to prose.

- **Step 6** — `import_event_registrants`, `import_mailchimp_event_tags`,
  `import_mailchimp_subscriptions`, `import_academy_sessions` and `import_email_audience_merge`
  (§27). They read attendee-level personal data and need
  provider credentials, so they stay separately invoked runs. The rehearsal's own
  registrant leg is opt-in for the same reason (`--with-registrants`, §8.1).
- **The CMP learner importers** — `scripts/prod/import_cmp_learners.py`,
  `scripts/prod/import_cmp_learner_history.py`, and the explicit ordered runner for the pair
  in order. Between them they write 20,009 real accounts and 472,690 learner rows. A
  local dataset rebuild is a routine developer action and must never pull real
  accounts into a dev SQLite file on its way past. The export is not frozen either —
  a new dump lands daily and there is no `latest` symlink — so an unattended rebuild
  could neither choose one deliberately nor record the choice in the run log, which
  `_docs/runbooks/production-data-migration.md` §4 step 4 requires. Use
  the same importer scripts with `--status` to
  read a resumable run's progress without opening the export at all.
- **Account reconciliation** — `scripts/prod/import_account_reconciliation.py` (the dry run)
  and its `--rollback-check` mode. It merges real people, and
  `_docs/runbooks/account-reconciliation.md` §4 calls the apply out as the one step of
  the migration with no rollback. **There is no `--apply` target and there must never
  be one**: the apply stays a consciously typed command against a human-reviewed
  mapping document.

`scripts/prod/import_cmp_content.py` is the exception that proves the shape. It reads content
only, so it is safe in a rebuild — and it is still not added to
`production_data.py bootstrap` as a separate call, because that runner already runs
it through `prepare_local_data.py --cmp-source-db`, and a second call would import it
twice.

`--source` and `--database` have no default value for these production importers. Every
command refuses with exit 2 before any Python starts when its source or destination is
missing; a missing value is never a skip, a warning or a guess.

### Where the consolidation got to

As of 2026-09-05, `scripts/prod/` is the single set of production entry points and the
explicit script commands resolve:

- `import_legacy_zoomcamp.py` and `import_events.py` both run, against
  `scripts/prod/import_legacy_zoomcamp.py` and `scripts/prod/import_events.py`. The
  window in which `import-events` pointed at a script that did not exist is over.
- The provider export readers have left the `events` domain.
  `scripts/prod/registration_sources/` holds the Luma and Eventbrite parsers, the Luma
  registrant CSV reader and `safe_source_facts`; `events/importers.py` is a port
  (registry, result types, `SourceReader`) that the ingest entry point registers readers
  into. The domain no longer hard-codes provider names, row counts or CSV header
  digests.
- The projection build helpers live in `scripts/projection_build/`, and the staging
  files they produce live under `~/prod/dtc-data/content-staging/` (outside this repository).
- The four CMP entry points — `import_cmp_content`, `import_cmp_learners`,
  `import_cmp_learner_history` and `import_account_reconciliation` — have explicit script
  commands, listed under "Not in the bootstrap order, and why" above. They were runbook-only
  prose that nothing executed and nothing held to an order. `scripts/prod/__init__.py`
  declares `CMP_LEARNER_ORDER` for the run order and `SCRIPT_COMMAND_EXCLUSIONS` for the
  entry points that deliberately have no general runner, and
  `scripts/tests/test_prod_conventions.py` closes the set: a new `scripts/prod` module
  either has a script command or carries a written reason. The three
  `sync_public_media_*` scripts take the shared target selection (#463) and stay typed
  operator commands outside the rebuild, for the reasons `SCRIPT_COMMAND_EXCLUSIONS`
  records; `sync_content` runs inside the rebuild's editorial stage.
- `_docs/runbooks/ingest-script-inventory.md` is the maintained map of ingest scripts.

---

## 12. Known defects and gaps

Ordered by how much they will hurt. Every entry's **structural** claims — a file exists
or does not, a symbol is present, a repo-wide grep returns nothing, a cited line range
still holds what it is cited for — were re-checked against the code on **2026-09-07** at
`6899c616`. Figures measured over data outside this repository were **not** re-measured
that day: the CMP and AISL exports under `/data/tmp/rds-export/`, anything from a full
`import_events.py` run, the directories under `.local/migration-data/`, and the legacy
upstream drift in §6.1. Each such figure keeps the date it was taken and says so, so a
freshly checked line number never implies a freshly taken number. §12.1 records what
closed, so an old item number still leads somewhere.

1. **The revision the served editorial catalogue was built from does not exist
   upstream** — issue #326. `scripts/build_public_projection.py:92` pins
   `PREFERRED_CONTENT_REVISION = "1375c506dbce85c7c0e5e61f83c753128c5a48d1"`, and
   `gh api repos/DataTalksClub/content/commits/1375c506…` answers **HTTP 422, "No commit
   found for SHA"** (checked 2026-09-07; upstream `main` is `8be8587c`). All **1,116**
   content-owned served records carry that revision — 55 articles, 203 podcasts, 201
   transcripts (in `transcript_provenance`), 98 books and 559 media objects, counted
   2026-09-07 over `temporary/content/public_projection/*.json`. So what we serve was
   built from a source nobody else can fetch, and its provenance resolves only on the
   machine holding the unpushed clone. **This is the most serious entry in the list**,
   and two others are pieces of it: it makes item 4 unfixable rather than merely un-run,
   because a rebuild cannot obtain its inputs at all; and it makes item 13 an
   understatement for this source, because the content pin is not behind upstream, it is
   off the upstream graph. *Historical:* the retired `scripts/content.py drift` reported
   it as `revision_status.state = "unreachable"` (§12.1 item 10); that command was
   removed with its deleted verifier (#427), so the check is by hand again (§10.3).

2. **Provider rows still depend on reviewed event identity resolution.**
   `scripts/prod/import_event_registrants.py` never guesses an event target. Luma can
   use the reviewed `--luma-identities` document and Eventbrite requires
   `--eventbrite-identities`; a Luma event neither resolves falls back to its own
   normalized title and start (exact instant, else Berlin date), unambiguous only
   and always reported (§16/17); any provider event still unresolved is reported
   under `awaiting_identity_events` and skipped. The source readers and
   consolidation path are live, so the remaining operational work is to keep those identity documents
   reviewed and to use `--refresh` deliberately when a newer Luma export supersedes a
   completed import.

3. **The only remaining route to 438 of the media objects is the legacy repository**
   (§5.2 a5), and the media tree is gitignored. The default is closed —
   `sync_public_media_hydrate.py` requires `--source` and refuses rather than reach for
   `DataTalksClub/datatalksclub.github.io` — but `--source github` is still the only way
   to fetch those bytes for anyone without a legacy checkout or a populated bucket. It
   stops mattering when the bucket becomes the origin of record.

4. **A full staging rebuild is not reproducible** — issue #253. Contract digests
   `PROJECTION_MANIFEST_SHA256` / `PROJECTION_TREE_SHA256`
   (`content_sync/dtc_content/contract.py:42-43`) were already stale before #301
   changed the digest scope, and the comment above them still says they were
   deliberately left untouched. Whichever of #253/#301 lands second must regenerate
   them. **Regenerating them is not enough on its own:** item 1 means the content
   revision a rebuild would have to read cannot be fetched, so #253 cannot be closed
   before #326 is.

5. **The FAQ and docs staging files have no builder in this repository, and are no
   longer an import input either.** `~/prod/dtc-data/content-staging/faq_projection.json`
   and `~/prod/dtc-data/content-staging/docs_projection.json` are reviewed in by hand and
   only shape-checked (`ci/content_update.py:47-48`). `scripts/prod/import_faq.py` and
   `scripts/prod/import_docs.py`, which used to read them into the database, are gone —
   the live `community_base.content_sync` engine reads `DataTalksClub/faq` and
   `DataTalksClub/docs` checkouts directly, not these staged snapshots, so nothing in
   this repository reads either file any more. (`test_support/reference_data.py`'s
   `DOCS_PROJECTION`/`FAQ_PROJECTION` are a separate, small synthetic fixture pair
   under `test_support/fixtures/reference/`, not these files.) The reproducer gap this
   item originally recorded no longer blocks anything a public request reads.

6. **`/faq/` and `/docs/` are both served by Django and 302'd away by CloudFront**
   (§5.3). Django still routes them (`website/urls.py:62-84` → `content/review_views.py`),
   now out of the database rather than a file; the CloudFront viewer-request function
   still fires first in production. Two mechanisms disagree; one should go.

7. **The event description bridge structurally cannot describe a discovered event.**
   `apply_bridge_to_events` (`scripts/projection_build/event_description_bridge.py:557-592`)
   matches on the legacy `_data/events.yaml` tuple and **blanks the description of any
   event it has no entry for**. An event minted from a provider export has no such
   tuple, so a rebuild of the 421-record corpus would erase it. This is why discovered
   events get their own staging artifact (§14.4) rather than a bigger bridge; it is
   recorded here because anyone reaching for "just add it to the bridge" needs to know
   it does not work.

8. **`~/prod/dtc-data/content-staging/event_speaker_bio_normalization.json` pins exactly
   421 events and has no generator in this repository.** A 422nd event fails the build with `event
   speaker-bio projection count mismatch`
   (`scripts/projection_build/event_speaker_bio_normalization.py:483-485`). Since §14.3
   now mints identities for genuinely new events, the count this file pins and the
   number of events we hold are no longer the same thing by construction.

9. **The second production database is out of scope — decided 2026-09-05.**
   `/data/tmp/rds-export/aisl/rds-aisl_prod-*.db` (the loose
   `rds-aisl_prod-*.db` files at the top of `/data/tmp/rds-export/` are the
   same export before it was filed into `aisl/`) is the database of **AI Shipping
   Labs, a different product**. Measured on the 2026-09-04 export: 108 tables,
   **121,265 rows**, with its own `events`, `content`, `payments`, `plans`,
   `questionnaires`, `bookclub`, `crm` and `analytics` apps; the row count moves
   every day (151,402 on 2026-09-02), so treat any single figure as a snapshot.
   **Owner ruling: it is not migrated here.** No script in this repository reads
   it and none should — re-verified 2026-09-07: a repo-wide grep for `aisl`
   matches no Python file. The entry stays so that the next person to find
   a second `.db` under `/data/tmp/rds-export/` learns it was excluded
   deliberately rather than rediscovering it. Full statement:
   `production-data-migration.md` §14. *The row figures are carried forward from
   2026-09-05 and were not re-measured.*

10. **`backfill_event_qna` and `retry_event_qna` have zero callers.** Repo-wide grep for
    either name returns no reference outside the command modules themselves. The
    *service* `retry_event_qna_provision` is reachable from Studio
    (`events/qna/studio_views.py:121`), the admin API (`management_api/views.py:1046`)
    and its capability (`events/qna/capabilities.py:151`); only the two CLI wrappers are
    dead.

11. **`_conferences` (2 records) has no declared fate**, reaches no page, and **6 event
    rows carry links to conference pages that do not exist on our site** — the links are
    dropped at `scripts/build_public_projection.py:1878-1881` and the drop is
    count-asserted at `:1923-1924`, so it is deliberate and visible rather than silent
    (§6).

12. **The projection's `courses` collection (12 records) was imported and read by no
    view even before `import_public_content.py` (which wrote it into `ContentDocument`)
    was removed entirely** — `/courses` is served from `courses.models.Cohort`, never
    through those documents. Nothing reads that collection out of the database.

13. **The pinned revisions are behind upstream, so the site is missing records that
    exist today** — 4 people, 3 podcast episodes, 1 book, 8 event rows, 1 wiki page
    (§6.1). *Not re-measured in either pass (2026-09-05, 2026-09-07): it needs a fresh
    clone of the upstream repositories, and the gap can only have grown.* Those figures
    are against the legacy `datatalksclub.github.io` and podwiki pins; for
    `DataTalksClub/content` the problem is not drift but item 1. Not a defect in itself;
    it is the strongest practical argument for push-sync. The retired
    `scripts/content.py drift` once counted the editorial half per family; it was
    removed with its deleted verifier (#427), and none of these pins has a drift check
    of its own now, so they stay hand-counted.

14. **The `_people` front-matter field allowlist is enforced only in the projection
    builder** (`scripts/build_public_projection.py:1757-1793`), along with `short == stem`
    and the `picture` path pattern. Move the folder to `DataTalksClub/content` without
    carrying those rules across and the constraint is silently lost.

15. **The podwiki graph asserts our record counts.**
    `scripts/build_public_projection.py:2315-2326` fails unless the graph holds 1,070
    nodes and 12,987 links and references exactly 203 podcasts, 98 books and 438 people.
    **Changing our counts requires a matching podwiki graph rebuild**, across a
    repository boundary, or the projection build fails (§6.2).

16. **Two importer docstrings and one service still name files that moved to
    `~/prod/dtc-data/content-staging/`.** `scripts/prod/import_sponsors.py` and
    `scripts/prod/import_testimonials.py` name `core/sponsor_directory.json` and
    `courses/homepage_testimonials.json`; `core/sponsors.py` names the same. Each
    script's `REVIEWED_PATH` is correct, so only the prose misleads. Recorded, not
    fixed. (`import_faq.py` and `import_docs.py`, which this item also used to name
    for `content/faq_projection.json`/`content/docs_projection.json`, are gone —
    those two collections no longer have an importer at all, see item 5 above.)

    The `--identity-manifest` half of this item is closed:
    `scripts/prepare_local_data.py` imports `IDENTITY_MANIFEST_PATH` from
    `scripts/prod/import_events.py` instead of re-deriving the path, which is the
    fix that stops it drifting again.

### 12.1 Closed since the last revision

Recorded with the old item number so a reader arriving with a stale reference finds
the answer rather than re-investigating. **A `Was item` number is the number the entry
held in the revision that closed it** — the numbering a stale reference was written
against, not a number that survives later revisions. §12 renumbers contiguously
whenever an entry leaves it or a new one is ranked above it, so the same `Was item`
number can appear twice in this table for two unrelated defects.

| Was item | Was claimed | Closed by |
| --- | --- | --- |
| 1 | "CMP learner data beyond accounts has no importer — that importer does not exist, and it is the largest remaining gap in the migration" | `scripts/prod/import_cmp_learner_history.py` over `courses/services/cmp_learner_history_import.py`, whose `TABLE_ORDER` (`:171-181`) covers all nine remaining learner tables — course registrations, enrollments, submissions, answers, project submissions, peer reviews, criteria responses, project evaluation scores and Wrapped statistics. Rehearsed end to end on 2026-09-05: 20,469 accounts and 414,768 history rows, replay a no-op, SIGKILL-and-resume identical (`production-data-migration.md` §8.3 step 4). §8 source 12 |
| 2 | "The content database pipeline is dead at both ends — nothing writes them and nothing reads them" | `scripts/prod/import_public_content.py` writes `ContentDocument` rows; `content/catalogue.py`, `content/article_faq.py` and `content/faq_data.py` read them on every public request, and `content/docs_reader.py` and `content/wiki_reader.py` read the knowledge base pages. §9 |
| 7 | "Sponsors have no ingest at all" | `scripts/prod/import_sponsors.py`, reading `temporary/content/sponsor_directory.json` through `core.sponsors`' shared services. `core/sponsor_history.py` and its hardcoded `FEATURED_SUPPORTERS` tuple are deleted |
| 8 | "Testimonials arrive only through a data migration" | `scripts/prod/import_testimonials.py`, reading `temporary/content/homepage_testimonials.json`. The seeding migration is gone; the two `RunPython` migrations left repo-wide (`courses/0002_simplify_registration_counts.py` and `data/0002_redact_datamailer_audit_pii.py`) seed no content |
| 10 | "`.local/migration-data/events/luma-aggregate-v1` has drifted off the pin — it holds 174 events against the 166 `_docs/migration-data/event-registration-sources.json` pins, so the default `--luma-source` fails, and somebody has to decide whether the pin moves or the directory is discarded" | The decision was taken and the pin moved: `f100d16d` (2026-09-06) re-pins `luma.event_total` to **174** and `luma.tree_sha256` to `2e18d184…`, the digest of that directory, with the row, registration and status totals moved together. Reviewed per [`event-registration-pull.md`](event-registration-pull.md) §4.3. *Closed on the pin file alone; no import was re-run for this pass* |
| 10 | "No drift check exists for `DataTalksClub/content` — nothing in the repository compares what we serve against what the content repository says, at any moment" | *Historical, since reopened:* closed by #323 with `scripts/prod/sync_content_verify.py`; that verifier was deleted with the staged pipeline in `1cd976a4` and #427 removed the wrappers, so no drift report exists today (§10.3). What follows describes the retired tool: run as `scripts/content.py drift` over a checkout refreshed by `scripts/content.py checkout` (§10.1, §10.3) — issue #323. Read-only in both directions and offline: it diffs the five families `DataTalksClub/content` owns — articles, podcasts, podcast transcripts, books, media — keyed on `provenance.source_key` and digested against `provenance.checksum`, and reports `missing` / `extra` / `mismatched` per family plus `revision_status` for drift class (d). Exit 0 clean, 1 drift, 2 refusal. It writes nothing, including the `last_reconciled_at` / `pending_follow_up` this section's step 7 used to ask for — that slice is #273's. Two things it does **not** close: the course repositories still have no equivalent (§10.3), and no CI or scheduled job runs it, because against today's data it exits 1 by design (item 1) and `_docs/PROCESS.md` does not permit carrying a red required job |
| 15 | "The ingest contract's `path_allowlist` declares flat `podcasts/*.yaml` and `podcasts/transcripts/*.yaml` while the content repository's layout is season-hierarchical, so any push-sync built against it would match nothing" | The premise was wrong. `DataTalksClub/content` `main` is `8be8587c` and its layout is flat — checked 2026-09-07 through the API: `podcasts/` holds **205** `*.yaml` files plus one directory, `podcasts/transcripts/` holds **203**, which is exactly what `content_sync/dtc_content/contract.py:121-124` declares, what `ACCEPTED_SOURCE_COUNTS` records and what [`content-authoring.md`](../content-authoring.md) `:26-32` requires normatively. The season-hierarchical tree the entry described is what the unobtainable pinned revision `1375c506…` holds in an unpushed local clone (§6.1, and item 1) — not what a push-sync would be built against. The count half was already closed: `ACCEPTED_SOURCE_COUNTS` (205/203) and `ACCEPTED_COUNTS` (203/201) are two named constants with a comment explaining that they describe different commits |
| 20 | "`content_sync`'s test suite fails wholesale on `main` — 104 failures and 8 errors, every one `DatabaseOperationForbidden`" | `a218361d` and `abc3890c` (both 2026-09-06): the adapter and repository suites moved from `SimpleTestCase` to `TestCase`, and the preparation suite stopped needing the one-time `dtc-public-content` source. Re-run on 2026-09-07 at `6899c616`: `manage.py test content_sync` → **`Ran 101 tests … OK (skipped=11)`**, exit 0. The two figures this entry carried alongside it were also wrong: `content.tests.test_editorial_route_migration_contract` is **not** failing (`Ran 5 tests … OK (expected failures=1)` — its human gate is encoded as an `expectedFailure`), and `content.tests.test_public_media_view` passes under the repository default `PUBLIC_MEDIA_STORE_BACKEND=memory`; forcing `local` against an unhydrated media root gives 6 failures and 3 errors, which is the condition `manage.py check` already reports as `content.W001` (`content/apps.py:59`, issue #301). What is left for **#324** is narrow: `content_sync/tests/test_dtc_content_accepted_checkout.py:95-96` is still a `SimpleTestCase` that reads the catalogue, but it is `@skipUnless(ACCEPTED_CHECKOUT, …)` and `DTC_CONTENT_ACCEPTED_CHECKOUT` is unset in every default environment, so the wall has never been observed |
| — | "Event content has no importer" | `scripts/prod/import_events.py`'s `import_content()` over `events/content_import.py`. Measured 2026-09-05: 421 events, 159 described, 456 speakers, 682 links (§14.2) |
| — | "New-event discovery mints a duplicate identity for events we already have" | Fixed. Against the pinned 166-event export it created **164** identities, **144** of them duplicates; it now creates **20**, recognises **144** as events already held, and reports 2 it cannot name (§14.3) |

---

## 13. Quick reference

| I need to… | Run |
| --- | --- |
| Register **course** repositories | `scripts/content.py sources` |
| Fetch the **course** checkouts, one per registered course repository (network) | `scripts/content.py checkouts` — plural. Course repositories only; it does **not** cover `DataTalksClub/content` |
| Ingest curriculum from those checkouts (offline) | `scripts/content.py pull` |
| Check the committed projections | `uv run --frozen python scripts/ci.py content-update-check` |
| Rebuild the whole local dataset | `uv run --frozen python scripts/production_data.py dataset` |
| Verify that dataset | `uv run --frozen python scripts/production_data.py verify --database …` |
| Import pre-2024 Zoomcamp history | `uv run --frozen python scripts/prod/import_legacy_zoomcamp.py` |
| Import events | `uv run --frozen python scripts/prod/import_events.py` |
| Import CMP course content | `uv run --frozen python scripts/prod/import_cmp_content.py --database … --source …` |
| Import CMP learner accounts | `uv run --frozen python scripts/prod/import_cmp_learners.py --database … --source …` (the account layer of step 4 — §8) |
| Import CMP learner history | `uv run --frozen python scripts/prod/import_cmp_learner_history.py --database … --source …` (the other nine tables; run it after the two above, against the same database — §8) |
| Sync the editorial catalogue, FAQ and docs (articles/podcasts/books/people/wiki/faq/docs) | `manage.py sync_content` against a real checkout, or its webhook — there is no offline importer for these any more (§4 item 5) |
| Import sponsors and testimonials | `uv run --frozen python scripts/prod/import_sponsors.py --database …`, then `import_testimonials.py` |
| Import the tour page and its stories | `import_testimonials.py --reviewed-file ~/prod/dtc-data/content-staging/tour_testimonials.json --database …`, then `import_tour.py --database …` (§23) |
| Import event identities and content | `uv run --frozen python scripts/prod/import_events.py --database … --luma-source … --eventbrite-source …` (identity import is always the first step; content follows it in the same run) |
| Import new/changed entries of the legacy `_data/events.yaml` (§14.7) | `uv run --frozen python scripts/prod/import_events.py --database … --source ~/git/datatalksclub.github.io --event-pictures … --event-descriptions … [--dry-run]` |
| Create identities for new events in a fresh Luma export (§14.3) | `uv run --frozen python scripts/prod/import_events.py --database … --luma-source … --discover-new-events-only` |
| See what a description export still needs from a person (§14.4) | `uv run --frozen python scripts/prod/import_events.py --database … --luma-source … --discover-new-events-only`, then `uv run --frozen python scripts/build_luma_event_descriptions.py --database … --source-root …` |
| Build the staged descriptions once that report is clean (§14.4) | the same command with `--write`; then re-run `import_events.py` |
| Find the duplicate identities an unguarded discovery run left behind (§14.3) | `uv run --frozen python scripts/prod/import_events.py --database … --luma-source … --report-duplicate-identities`; add `--remove-duplicate-identities` to delete only the provably inert ones |
| Materialise media | `uv run --frozen python scripts/prod/sync_public_media_hydrate.py --database .tmp/<db>.sqlite3 --source checkout --checkout …` (`--source` is required; run it without one to see the options) |
| Publish media to the store | `uv run --frozen python scripts/prod/sync_public_media_publish.py --database .tmp/<db>.sqlite3` |
| Verify media against the synced media rows | `uv run --frozen python scripts/prod/sync_public_media_verify.py --database .tmp/<db>.sqlite3` |
| Refresh the editorial checkouts | `uv run --frozen python scripts/content.py editorial-checkouts --database … --checkout-root .tmp/…` |

### Never do these

- Do not hand-edit anything in `~/prod/dtc-data/content-staging/`. Nothing checks it at startup any
  more — `content.E002` is gone and the app's remaining checks (`content/apps.py`,
  `content.E003`–`E005`, `content.W001`) only cover the media store — so an edit here
  is silently carried into the database by the next import instead of refusing to boot.
- Do not copy `/data/tmp/rds-export/` into the worktree. Read it in place,
  read-only. (This is the stable, protected location; the old `/data/tmp/rds-export/`
  scratch copy still exists too, but `~/prod/dtc-data/` is what scripts should be
  pointed at now.)
- Do not add a second entry point for course-repository ingest. There is one, and
  both transports share it deliberately.


## Private homework solutions

[`scripts/prod/sync_homework_solutions.py`](../../scripts/prod/sync_homework_solutions.py)
imports a complete private Git snapshot into database-owned publication records.
It needs existing homework targets and is excluded from general dataset rebuilds.
Credentials, schema, release/revocation steps and failure behavior are in
[Publish homework solutions](homework-solutions.md). No private data is staged in
the website checkout or image.

## Community survey editions (`import_community_surveys`)

Source: the two Google Forms exports in `~/prod/community-surveys/` (mode 0600, never
copied into the repository, logs or artifacts). `scripts/prod/import_community_surveys.py`
is dry-run by default and prints counts only; `--apply` creates one closed `surveys.Survey`
per edition with the original response timestamps (zone not exported, stored as UTC) and
`results_public` aggregate pages at `/surveys/community-survey-<edition>/results/`.
Purpose-bound email columns (raffle, results update) are not imported; the report states
how many populated cells were omitted. Refusals are condition codes:
`source_schema_changed`, `row_count_mismatch`, `email_cell_count_mismatch`,
`published_definition_differs`, `reconciliation_failed`. The column kinds are registered
in `scripts/prod/community_surveys/schema.py`; multi-select cells are split on `", "`.

### Loading the next edition's draft (`load_survey_draft`)

A reviewed, not-yet-public definition (for 2026:
`~/prod/community-surveys/draft-2026-definition.json`, mode 0600, never copied into the
repository) reaches a one-off production container as a read-only input and lands only in
`Survey.draft_definition` of an unpublished survey. It never publishes, so the public URL
stays a 404 and no response can be collected; staff check it at
`/studio/surveys/<slug>/preview/`, which draws the public take template and stores nothing.

```
deploy/oneoff.sh run --name survey-draft-2026 \
    --input ~/prod/community-surveys/draft-2026-definition.json \
    -- python manage.py load_survey_draft /oneoff/input/draft-2026-definition.json \
    --slug community-survey-2026 --edition 2026 \
    --title "DataTalks.Club community survey 2026" [--apply --allow-production-write]
```

Dry-run is the default. The report is counts and an outcome only: `create`,
`fill_empty_draft`, `unchanged`, `kept_staff_edits` (a draft staff changed in Studio is
never overwritten unless `--replace-draft` is given) or a refusal (`definition_invalid`,
`survey_already_published`). A country question is `{"type": "single",
"options_source": "countries"}`: it renders as the registration country dropdown, and
publishing freezes the resolved list into the version.

### Changing a published edition's questions (`patch_survey_definition`)

`load_survey_draft` refuses a published survey. To change the questions of one that is
already live, keep small reviewed patch files outside the repository
(`~/prod/community-surveys/patches-<date>/*.json`, mode 0600) and apply them with
`patch_survey_definition`. It starts from the live definition, applies each patch
(replace a question, change a question's prompt and options, insert questions, insert an
option, change an option label, change the survey's `intro` or `thanks` text with
`definition_field` + `before` + `after`), validates the result and publishes it as the **next
version**: earlier versions, every response, private edit links, account links and
profile mappings stay exactly as they were, a response keeps the version it answered, and
the survey's open or closed status is kept. Studio's results page tallies the latest
version only, by design; the per-version response counts remain visible.

```
deploy/oneoff.sh run --name survey-patch-<date> \
    --input ~/prod/community-surveys/patches-<date>/a.json [--input ... b.json] \
    -- python manage.py patch_survey_definition --slug community-survey-2026 \
       /oneoff/input/a.json [/oneoff/input/b.json ...] [--apply --allow-production-write]
```

Dry-run is the default and reports counts and an outcome only: `would_publish`,
`published`, `unchanged` (replay-safe: an operation whose result is already in place is
skipped) or a refusal code: `patch_conflict` (the live definition no longer matches what a
patch expects), `patch_unsupported`, `edition_mismatch`, `survey_not_published`,
`draft_differs_from_live` (unpublished Studio edits are never published or lost) and
`definition_invalid`. The read-back fails the run, rolling it back, only if an earlier
version changed, a response was lost or the status moved; responses arriving during the
run are fine.

## Historical course registrations and certificates backfill

Two one-time, replay-safe backfill scripts restore historical course data into the
production database via `deploy/oneoff.sh` (always after a verified `pg_dump` + S3 copy):

- **Historical course registrations (`scripts/prod/import_historical_course_registrations.py`)**:
  reads Mailchimp export directories (flat CSVs or pre-cleanup `.zip` archives with
  subscribed, unsubscribed, and cleaned CSVs), maps reviewed cohort tags to existing
  `Cohort` rows, creates an inactive historical `RegistrationCampaign` per cohort,
  deduplicates by normalized email per cohort, preserves original timestamps, and stores
  `--batch-tag` (e.g. `mc-20261126`, `mc-2022-precleanup`, `mc-20260903`) in
  `CourseRegistration.source` for rollback. Supports `--cohort` filtering and `--dry-run`.
  ```bash
  deploy/oneoff.sh run --name historical-course-registrations \
      --input ~/prod/dtc-data/mailchimp-export-2026-11-26 \
      -- python scripts/prod/import_historical_course_registrations.py \
         --deployment-target website-production \
         --allow-production-write website-production \
         --export-dir /oneoff/input/mailchimp-export-2026-11-26 \
         --batch-tag mc-20261126
  ```
- **Historical cohort certificates (`scripts/prod/import_historical_certificates.py`)**:
  restores missing `Enrollment.certificate_url` rows from `zoomcamp-scoring` graduate
  CSVs (`email, name, hash`, excluding test sentinel entries) for a given `--cohort` and
  `--url-prefix` (e.g. `dezoomcamp/2024`, `smazoomcamp/2024`), never overwriting existing
  certificate URLs. Supports `--dry-run`.
  ```bash
  deploy/oneoff.sh run --name historical-certs-de2024 \
      --input ~/git/zoomcamp-scoring/courses/dezoomcamp-2024/graduates-01.csv \
      -- python scripts/prod/import_historical_certificates.py \
         --deployment-target website-production \
         --allow-production-write website-production \
         --cohort de-zoomcamp-2024 \
         --csv /oneoff/input/graduates-01.csv \
         --url-prefix dezoomcamp/2024
  ```
