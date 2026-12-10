# Project gallery repository enrichment — playbook

How the project gallery's repository enrichment is produced, reviewed, staged
and injected — and how to run the whole pipeline again for a **new cohort of
projects** (for example, when a new zoomcamp year's capstone repositories
land). Issue #416 produced the first release; this runbook is the recipe so
the next round is a repeat, not an archaeology dig.

The direction of work is the ingest rule from `data-ingest.md`: **source →
staging → production database**, one way. Everything analytical lives in
`.tmp/` scratch (ephemeral); the only durable artifacts are the two staged
JSONL files under `~/prod/dtc-data/content-staging/` and the rows in the
database.

## 0. After each scored project round (the repeatable run)

Run this once a project attempt's peer-review scoring has closed (its
results are final). It enriches only submissions whose repository has no
`ProjectRepoEnrichment` row yet, so a rerun is cheap and safe. The DataOps
SOP "Enrich scored course projects" schedules it after the course deadline
workflow's results step.

Entry point: `scripts/build_project_repo_enrichment.py`. It is a staging
builder (source → `~/prod` staging), not a `scripts/prod` importer: it needs
the network and a model key, so it is always started by hand. For every
missing repository it probes GitHub (live / renamed / gone / private), fetches
the README **anonymously** from raw.githubusercontent.com, asks a Z.ai GLM
Flash model for the gallery prose, validates every record, and writes a dated
staging file plus an empty structured companion and a `.manifest.json`
(model, prompt and its sha256, counts, failures, skipped repositories with the
reason, token usage, GitHub calls).

Guards (tested in `scripts/tests/test_build_project_repo_enrichment.py`):

- a repository owned by an internal organisation (`INTERNAL_OWNERS`, shared
  with the importer: `datatalksclub`) is skipped without a single request;
- a private repository is skipped before its README is fetched, and the README
  fetch itself carries no credential, so it cannot read a private repository;
- emails and phone numbers are removed from the README before the model sees
  it, and a record that mentions personal data, the account owner, or
  assessment language (scores, grading, passing, peer review) is sent back
  for correction, then dropped and listed under `failures` (a guarded word the
  README itself uses, such as a grade-prediction dataset, is subject matter
  and allowed);
- the README is passed as delimited data; the prompt tells the model never to
  follow instructions inside it.

```bash
# 1. What would be enriched (no network, no writes), against a fresh copy of prod data
cp .tmp/production-prep-dataset/dataset.sqlite3 .tmp/enrich-check.sqlite3
env -u DJANGO_SETTINGS_MODULE -u DTC_SQLITE_PATH -u DTC_ENVIRONMENT \
uv run --frozen python scripts/build_project_repo_enrichment.py \
    --database .tmp/enrich-check.sqlite3 --course ml-zoomcamp --cohort 2026 --dry-run

# 2. Generate. ZAI_API_KEY comes from the environment (on the ops machine: the
#    opencode Z.ai credential); never commit or print it. GitHub metadata uses
#    GITHUB_TOKEN or `gh auth token`.
ZAI_API_KEY=… env -u DJANGO_SETTINGS_MODULE -u DTC_SQLITE_PATH -u DTC_ENVIRONMENT \
uv run --frozen python scripts/build_project_repo_enrichment.py \
    --database .tmp/enrich-check.sqlite3 --course ml-zoomcamp --cohort 2026 \
    --output ~/prod/dtc-data/content-staging/project_gallery_repo_enrichment-<date>.jsonl

# 3. Check the import on the same copy (add --import to step 2 to do it in one go)
env -u DJANGO_SETTINGS_MODULE -u DTC_SQLITE_PATH -u DTC_ENVIRONMENT \
uv run --frozen python scripts/prod/import_project_repo_enrichment.py \
    --database .tmp/enrich-check.sqlite3 \
    --enrichment-source ~/prod/dtc-data/content-staging/project_gallery_repo_enrichment-<date>.jsonl \
    --structured-source ~/prod/dtc-data/content-staging/project_gallery_structured-<date>.jsonl
```

Omit `--course`/`--cohort` (or add `--project`) to widen or narrow the scope.
The README snapshots are cached under `.tmp/project-repo-snapshots/`, so an
interrupted run resumes without refetching.

**Spot-check before production**: read 10-20 random analysed rows against
their READMEs and record accurate / minor / wrong. The 2026-12-06 run
(686 repositories, the 2026 cohorts): 16 of 20 accurate, 4 minor
inaccuracies, 0 wrong.

**Cost**: the model is `glm-5.3-flash` on Z.ai's credit-billed endpoint
(`api.z.ai/api/paas/v4`; the coding-plan endpoint has a weekly quota shared
with every coding agent and must not be drained by a batch). The 2026-12-06
run: 927 requests (about 260 of them corrections), 2.14M prompt and 0.20M
completion tokens, about 2,000 GitHub API calls. A typical attempt
(100-400 repositories) costs a fraction of that.

**Production** is the importer through the one-off runner (branch
`zero-downtime-deploys`, `deploy/oneoff.sh`), dry run first:

```bash
deploy/oneoff.sh run --name project-enrichment-<date>-dry \
  --input ~/prod/dtc-data/content-staging/project_gallery_repo_enrichment-<date>.jsonl \
  --input ~/prod/dtc-data/content-staging/project_gallery_structured-<date>.jsonl \
  -- python scripts/prod/import_project_repo_enrichment.py \
     --deployment-target website-production --allow-production-write website-production \
     --enrichment-source /oneoff/input/project_gallery_repo_enrichment-<date>.jsonl \
     --structured-source /oneoff/input/project_gallery_structured-<date>.jsonl --dry-run
deploy/oneoff.sh logs project-enrichment-<date>-dry
# then the same with --name project-enrichment-<date> and without --dry-run
```

The import upserts by repository and leaves every other row alone; a replay
reports `unchanged`. **Rollback**: correct the row in a new dated staging
file and re-import (an upsert), or delete the row; a submission with no row
simply renders without a summary.

## 0a. Set descriptions and tags through `dtc` (no model calls)

The sanctioned write path for one-off and agent-written gallery text is the
management API, through the CLI. It never calls an LLM: the value you send is
the value stored.

```bash
dtc projects enrichment get --submission 12345           # or --repo owner/name | GitHub URL
dtc projects enrichment set --repo owner/name \
    --description "One line, at most 200 characters." \
    --tags "rag,qdrant,fastapi" [--source agent-readme] [--dry-run]
dtc projects enrichment import --file rows.jsonl --dry-run   # then without --dry-run
dtc projects enrichment missing --course llm-zoomcamp --cohort 2025 [--format table]
```

- `import` JSONL: one object per line, `{"repo"|"submission", "description",
  "tags", "source"}`. The CLI validates the whole file on the server first;
  one bad line writes nothing and the failing lines are listed.
- Validation: description one line, at most 200 characters, no assessment
  language, emails or handles (`project_titles.summary_problems`, without
  its 120-character card cap); 1-6 tags, lowercase kebab-case, at most 40
  characters each; `source` is `manual` (default) or `agent` /
  `agent-<kind>`.
- Each write records `source`, `edited_by` (`api_principal:<id>`) and
  `edited_at`. A row with source `manual` or `agent*` is **protected**:
  `import_project_repo_enrichment.py` (both passes) and
  `build_project_repo_enrichment.py --refresh` skip it and report it as
  `protected`. The gallery shows a protected row's description regardless
  of the ingest `confidence`.
- `missing` lists one item per repository (its newest submission) that has
  no enrichment row (`row`) or no description (`description`).
- Endpoints (`/api/v1/admin/`): `GET project-enrichment?submission=|repo=`,
  `POST project-enrichment/set`, `POST project-enrichment/import`
  (`{"records": [...], "dry_run": bool}`, at most 500 records), `GET
  project-enrichment/missing?course=&cohort=&project=&limit=&offset=`.
  Scopes `courses.project_enrichment.{read,write,import,missing}` on the
  `courses.view_project` / `change_project` permissions; device login grants
  them to an approver holding those.

## 0c. Filterable facets (project-facets-v1, 2026-12-09)

Facets are `(key, value)` rows in `ProjectRepoFacet` (cloud, deployment,
domain, app type, practices, per-course stack). Vocabulary, course scope,
aliases and the validator live in `courses/services/project_facets.py`; the
approved design is the 2026-12-09 facets proposal. No step calls an LLM:
agent workers read the briefs and write JSONL by hand.

```bash
dtc projects facets queue --output .tmp/facets/repos.jsonl   # passed, not yet extracted
uv run python scripts/project_facets_prepare.py \
    --repos-from .tmp/facets/repos.jsonl --out .tmp/facets/run-1  # README + tree-only clone
# a worker reads run-1/batch-NNN.txt and writes run-1/batch-NNN.out.jsonl (proposal 5.3/5.4)
dtc projects facets import .tmp/facets/run-1/batch-001.out.jsonl --dry-run
dtc projects facets import .tmp/facets/run-1/batch-001.out.jsonl
dtc projects facets show owner/name
dtc projects facets vocab --course de
```

- `prepare` is deterministic: README from raw.githubusercontent.com (no API,
  no token), a tree-only clone for FILE FACTS, comments/images/badges
  stripped, 24,000-character cap, `readme_state` full/thin/missing, file
  facets (`has_docker`, `has_iac`/`iac_tool`, `has_ci`, `has_tests`,
  `languages`, `agent_config`) computed by the script. Batches of 25, one
  course scope per batch; `--include-failed` adds failed projects (default:
  passed only). Resumable through `--cache-dir`.
- `import` merges each worker line with its `batch-NNN.briefs.jsonl` file
  facets and checks the brief-dependent rules locally (evidence verbatim in
  the brief, `live_url` in the README, cloud service keyword, plain `looker`):
  the edge refuses request bodies over 8 KB, so the brief never travels. It
  sends `evidence_checked: "client"` plus the brief's SHA-256 (stored on the
  row as `facets_evidence_checked`/`facets_brief_sha256`) and chunks requests
  under 7 KB. `dtc projects enrichment import` chunks by size the same way. The server validates (proposal
  6.1): vocabulary after aliases, keys in the course's scope, `none` only
  with a full README, confidence and evidence on every fact, evidence
  verbatim in the brief or starting `FILE:`, `live_url` https and in the
  README, `deployment=live` needs `live_url`, aws/gcp/azure need a service
  keyword. Evidence with an email or the owner's handle is dropped (the fact
  stays). A valid record replaces that repository's facet set in one
  transaction and sets `facets_version`/`facets_extracted_at`; a replay is
  `unchanged`; rejected lines list every problem and change nothing.
- Endpoints (`/api/v1/admin/project-enrichment/`): `GET|PUT facets`, `POST
  facets/import` (at most 100 items), `GET facets/vocabulary?course=`, `GET
  facets/queue?course=&passed=&pending=`. Scopes
  `courses.project_facets.{read,write,import,vocabulary,queue}`.
- OpenSearch is `other` under `vector_store` (owner decision 2026-12-09).
- Gallery (`courses/services/project_gallery_facets.py`): single-value GET
  filters `cloud`, `deployment` (only `live`, "Live demo"), `domain`,
  `app_type`, `practice` (docker/iac/ci/tests), plus course-specific ones on
  a family page or with `?course=`. Options show repo counts; a filter whose
  key covers under 25% of the scope's repositories is hidden; an unknown or
  out-of-scope value is ignored and makes the page private. Cards show up to
  four facet chips (cloud, then the course stack), falling back to `topics`,
  and a "Live demo" link only for `deployment=live` with a `live_url`.

## 0b. Card titles, summaries and the showcase (2026-12-09)

Every enrichment row carries a human **title** (`title`, `title_source`:
`model` / `readme` / `repo`), the one-line `card_summary`, `is_coursework`
and `showcase_ok`. The rules live in one place,
`courses/services/project_titles.py`, and every writer and reader uses it:

- **Title**: 2-7 words, at most 60 characters, Title Case; never the course
  or assignment (zoomcamp, capstone, midterm, homework, "project 1"), never
  `tree`/`main`/`blob`, no underscores, no owner handle, not generic
  ("Machine Learning"). `clean_title` normalises a candidate (strips
  markdown, a course suffix, a subtitle) and returns it only when it passes.
- **Summary**: one line, at most 120 characters; no certificate / pass /
  fail / score / points / grade / review / submission / coursework / homework
  words (fixed subject-matter phrases such as "credit scoring" and "movie
  reviews" are allowed), no names, handles or emails. The model's
  `public_summary` also refuses a stored line that fails these rules, so an
  old assessment-language summary never renders.
- **Display**: `ProjectRepoEnrichment.display_title` = stored title, else the
  humanised repository name (`ml-zoomcamp-churnPrediction-2025` → "Churn
  Prediction"), else the `owner/name` slug. Cards and the all-projects table
  link the title and show `owner/name` small and muted beneath it — the label
  always comes from the URL's `owner/name`, never a `/tree/<branch>/…` path.
- **Coursework** rows show no summary and never reach the showcase.
- **`showcase_ok`** (set by the importer, never by hand): live, confidence
  `high`, not coursework, a validated title and summary. The course page's
  "See what people have built" picks from passed submissions whose repository
  is `showcase_ok`, one card per learner and per repository, newest cohort
  first, then a deterministic weekly rotation (seeded by family + ISO week)
  over the newest 24; fewer eligible projects show fewer cards.

Where titles come from, in order:

1. **README titles already in the database.** The structured release
   (`structured.title.value`, 3,903 rows on prod) was imported in 2026-10 but
   never displayed. `--derive-readme-titles` cleans them into `title`
   (`title_source=readme`) when they pass the rules (about 3,200 do):

   ```bash
   deploy/oneoff.sh run --name project-titles-readme-<date>-dry \
     -- python scripts/prod/import_project_repo_enrichment.py \
        --deployment-target website-production --allow-production-write website-production \
        --derive-readme-titles --dry-run
   # then without --dry-run
   ```

2. **Model / writer titles for the rest.** `scripts/build_project_repo_enrichment.py
   --refresh title,card_summary,is_coursework` selects existing live rows
   with no passing title (counting a passing README title), a blank or
   failing summary, or blank/low/baseline confidence, reuses the cached
   README snapshots, asks the model for only those three fields (validated,
   corrected up to three times, cached per repository and prompt sha256 so a
   rerun costs nothing), and writes an importer *titles file*. The new-row
   path asks for `title` and `is_coursework` too, and both paths now send the
   repository's top-level file list. `ProjectSubmission.description` is never
   an input or an output.

   Without a model, `--emit-batches DIR` writes the same selection as
   README batches (`batch-NNN.jsonl`: repo, effective URL, description,
   topics, top-level files, a 4k README excerpt, the existing text) for
   writer agents; their output is the same titles file.
   `--repos-from <export.jsonl>` replaces the database as the row source (a
   read-only export of the prod rows).

**Titles file** (`--titles-source`, repeatable), one object per repository:

```json
{"repo": "owner/name", "title": "Seoul Bike Rental Demand Forecast",
 "card_summary": "Forecasts hourly bike rentals in Seoul from weather data with XGBoost",
 "is_coursework": false, "title_source": "model", "confidence": "high"}
```

The importer validates every record with the rules above: a failing title or
summary is dropped (listed under `partial`), a record with nothing valid is
`rejected`, a repository with no row is `rejected` as `no_enrichment_row`;
`is_coursework: true` clears the summary. It then recomputes `showcase_ok`
for every row. A release import (`--enrichment-source`) never replaces a
`model` title with a README one.

```bash
# local check first
uv run --frozen python scripts/prod/import_project_repo_enrichment.py \
    --database .tmp/<copy>.sqlite3 --titles-source out-001.jsonl ... --dry-run
# production, dry run first
deploy/oneoff.sh run --name project-titles-<date>-dry \
  --input <dir>/titles-<date>.jsonl \
  -- python scripts/prod/import_project_repo_enrichment.py \
     --deployment-target website-production --allow-production-write website-production \
     --titles-source /oneoff/input/titles-<date>.jsonl --derive-readme-titles --dry-run
deploy/oneoff.sh logs project-titles-<date>-dry
```

**QA before the production import**: read 50 random output rows against
their READMEs and record accurate / minor / wrong; more than 10% wrong stops
the import. Run the forbidden-term scan (`summary_problems` /
`title_problems` over every record; zero hits).

## 1. What exists

| Layer | Where | Shape |
| --- | --- | --- |
| Enrichment (prose) | `~/prod/dtc-data/content-staging/project_gallery_repo_enrichment.jsonl` | one row per distinct submitted repository (5,224 as of 2026-09-20: legacy-2021-2023 1,279 + prod-2024-2026 3,945): `repo`, `url`, `effective_url`, `era`, `availability`, `courses`, `years`, `assignments`, `n_submissions`, score facts (upstream only), `what_it_is`, `interesting`, `why_check`, `improvements`, `topics`, `confidence` |
| Structured content | `~/prod/dtc-data/content-staging/project_gallery_structured.jsonl` | `course-structured-v1` records from the same README snapshots (4,976 as of 2026-09-21: prod-era 2024-2026 3,775 + legacy 2021-2023 1,201), one per repo that has one: `repo`, `course`, `schema`, `confidence`, then omit-if-unevidenced `title`/`summary`/`provider`/`deployment_style`/`technologies`/`course_fields` |
| Database | `courses.models.ProjectRepoEnrichment` | keyed on lowercased `owner/name`; carries the gallery-facing fields plus the structured record stored whole as JSON |
| Read path | the gallery template (`/courses/projects` with `?course=`/`?cohort=`/`?project=` filters) and the course page's "See what people have built" cards | both link `display_title` with `owner/name` beneath; the gallery renders the card summary + up to 4 topics on one line + first 4 `course_fields` entries, the course page cards the summary + 3 topics (`ProjectRepoEnrichment.public_summary`: live, not coursework, `confidence` not `low`/`baseline`, and the line passes the summary rules). The showcase reads `showcase_ok` (§0b). A gone repository is listed after every available one. Field keys render dynamically — **a new course family needs no code change** |

The two staged files are **one reviewed release**: they are cross-checked at
import (a structured record without an enrichment row refuses with
`structured_without_enrichment_row`), so they are always replaced together and
imported together.

## 2. The pipeline, stage by stage

### A — Export the submission set

The upstream is the gallery's own submissions: distinct `owner/name` repository
slugs per course cohort, with each repo's course/cohort/assignment facts. Take
them from the database the gallery reads (never author them by hand). Freeze
the set — the rest of the pipeline analyses exactly this list.

### B — Probe liveness

For every slug, one GitHub API call resolves live / moved / gone and the
effective URL. **The org's API budget is shared (~5k requests/hour across
every agent and job on this machine) — never probe concurrently with another
fetching pipeline.** Probe scripts are resumable; re-run until zero pending.
Dead repositories stay in the enrichment with `availability` set accordingly;
the gallery renders them as "gone" chips. Nothing else downstream analyses a
dead repo's README.

### C — Snapshot READMEs and metadata

For each live repo: the GitHub metadata record (`meta`, includes
`description`) and the raw-CDN README text, stored as one JSON per repo —
`repos/<owner>__<name>.json` with `meta`, `readme_text`, `requested_slug`.
These snapshots are the **only** text the enrichment and structured passes may
ground claims in. Store them under `.tmp/<experiment>/repos/`. Sanity-check
the encoding on arrival: a README fetched UTF-16 but stored latin-1 comes out
NUL-interleaved (`\x00` between characters) and silently matches nothing at
the evidence audit — strip the NULs in place before extraction (first-release
case: 5 snapshots, see the experiment's `MOJIBAKE_REPAIR_LOG.md`).

### D — Prose enrichment (why a project is worth a look)

Per-repo prose fields (`what_it_is`, `interesting`, `why_check`,
`improvements`, `topics`, `confidence`) are produced offline: slice the repo
set into batches, have analyser agents read the snapshots, merge into one row
per distinct repo keyed on the lowercased slug. A repo may be submitted by
several learners across cohorts — the enrichment row is per **repository**,
and the per-learner facts (scores, cohort membership) stay with the
submissions upstream.

### E — Structured content (what the project is made of)

1. **Define the per-course fields first** (§3) for every course family in the
   batch — one table per family in the schema doc.
2. **Briefs**: slice the live repos into course cohorts (first course in the
   row's `courses` string), then batches of 30; clean each README (strip
   badges/images/HTML/table noise, cap ~2,400 chars) under a one-line header
   (`=== owner/name | course=… | conf=…`). One brief file per batch.
3. **Extraction**: per-cohort agents read the briefs and emit one JSONL record
   per repo, same order as the brief, per the schema contract
   (`course-structured-v1`). Every repo gets a record — a thin/empty README
   yields an envelope-only record with `confidence: "low"`.
4. **Validation**: the validator re-checks every record against its brief —
   required keys, enums, token charset, field bounds, allowed
   `course_fields` keys, brief coverage, duplicates — and warns when evidence
   is not verbatim in the brief. Iterate to **0 errors**; every warning needs
   a re-read and a deliberate keep (a real excerpt differing only in
   whitespace, never a paraphrase).
5. **Merge**: concatenate per-batch outputs and assert one record per live
   repo — the release merger (`merge_prod_release.py`) *refuses* a
   cross-cohort duplicate slug rather than silently deduping; adjudicate the
   collision by re-extracting or dropping one batch, then re-merge.
6. **Review queue (mandatory)**: scan every record for forbidden terms —
   scores, points, grading, passing/failing, peer review, the scoring
   pipeline, emails, personal names. Adjudicate every hit in writing:
   subject-matter vocabulary (a "grade-prediction dataset", exam-score data,
   sports "scores") is benign; anything touching learner assessment outcomes
   is a record change. Re-run until the queue closes clean.
7. **Run it as a wave (multi-agent)**: one extractor agent per 1–3 batches,
   each with a self-contained prompt (schema path, its stems, the write
   protocol, the gates). The rules that kept the prod-era wave (135 batches,
   2026-09-21) convergent:
   - **Claim files, first-writer-wins.** An extractor writes a
     `CLAIM_<range>.txt` before working and skips any stem whose
     `outputs/<stem>.jsonl` already exists when it goes to land.
   - **Takeovers.** A range whose scratch/output has been silent for ~1h is
     dead — re-dispatch it under a new claim name. Silence, not status
     reports, is the liveness signal; a dead range is cheaper to re-extract
     than to wait on.
   - **Idempotent writes only.** Same-command exec duplicates were observed
     throughout the wave: write part files with a truncate (`cat >` /
     `write_text`), never an append; merge parts into the final output with
     one write; never `rm` in the same command as a merge; re-check record
     counts after every merge — a doubled count is a duplicated write, so
     regenerate from the parts.
   - **Two local gates per batch**: the validator (0 errors) and the
     verbatim evidence check (0 bad excerpts). The validator's
     "evidence not found" warnings are structural — it matches the whole
     `README:`-prefixed string against brief text that never carries those
     markers — so the verbatim checker is the real evidence gate.
   - **The brief is not the evidence authority.** Briefs cap READMEs at
     ~2,400 chars, so excerpts quoted past the cap legitimately fail a
     brief-level verbatim check (first release: 1,296 such spans, every one
     verified in its full snapshot). The authoritative evidence gate is the
     snapshot audit run over all stems at merge time — `regen_residual.py`
     regenerates the worklist (first release: 23,193 evidence fields,
     0 fails).
   - **Evidence repair classes** seen repeatedly: a missing markdown prefix
     (`[`, `*`, `#`), a missing space before a capitalized sentence, a
     >160-char span (re-pick a shorter sub-span), and an excerpt lifted
     from the wrong repo's brief section.

### F — Stage (the reviewed release)

Copy the two canonical files into `~/prod/dtc-data/content-staging/` as
`project_gallery_repo_enrichment.jsonl` + `project_gallery_structured.jsonl`,
**together**, and record their md5s in the coordination log. The staged pair
is the release; nothing in the repo holds data (database-only content —
`_docs/architecture/database-only-content.md`).

### G — Inject

```bash
# rehearse against any local SQLite target first — reports would-be counts, writes nothing
env -u DJANGO_SETTINGS_MODULE -u DTC_SQLITE_PATH -u DTC_ENVIRONMENT \
uv run --frozen python scripts/prod/import_project_repo_enrichment.py \
    --database .tmp/production-prep-dataset/dataset.sqlite3 --dry-run

# apply (idempotent: a replay reports every row unchanged)
env -u DJANGO_SETTINGS_MODULE -u DTC_SQLITE_PATH -u DTC_ENVIRONMENT \
uv run --frozen python scripts/prod/import_project_repo_enrichment.py \
    --database .tmp/production-prep-dataset/dataset.sqlite3
```

The importer needs `courses_projectrepoenrichment` to exist in the target. A
dataset DB built before the gallery legs has no such table and no Django
migration bookkeeping — the fix is a full `scripts/production_data.py dataset`
rebuild (its gallery leg imports the staged pair itself), never a hand-made
table.

**Production is an operator step**, never an improvised shell: the importer
through the one-off runner, exactly as in §0 (the staged files go in with
`--input` and are read from `/oneoff/input/`).

### H — Verify

Row counts on the target (`SELECT COUNT(*), SUM(structured IS NOT NULL) FROM
courses_projectrepoenrichment;`), and the gallery page
(`/courses/projects`) rendering 200 with structured lines visible on
enriched cards. A local dataset rebuilt through
`scripts/production_data.py dataset` picks the gallery import up as part of
its normal legs, so a fresh dataset DB is also the end-to-end rehearsal.

## 3. Adding a new course family

Structured content is **per course family**: a small table of fields that
make sense for that course's projects, derived from the course's own
curriculum (its repository README — module list, project stages). Rules:

- Field values are either short free text (≤80–260 chars, say what it is) or
  a **tech token** (lowercase `[a-z0-9.+#_-]`, ≤28 chars, e.g. `airflow`,
  `qdrant`, `rag`) for a pipeline/tool slot.
- Keep families small (3–7 fields); reuse common slots (`problem_domain`,
  `data_source`, `serving`, `dashboard`, `model_type`, `eval_metric`)
  wherever they fit so cross-course rendering stays coherent.
- Add the family table to the schema doc and the allowed `course_fields`
  keys to the validator. The gallery template renders whatever keys exist —
  no runtime code changes.

Families so far: `de` (pipeline stages), `ml` (problem→deployment arc),
`mlops` (experiment→operations loop), `llm` (retrieval-to-agent arc:
`llm_provider`, `approach`, `vector_store`, `serving`), `adt` (AI-native
build: `tool_chain`, `dev_stage`, `llm_provider`), `sma` (market-analysis
loop: `data_source`, `analysis_focus`), `ai` (generic for the small AI
cohorts).

## 4. Non-negotiables

- **Privacy guard**: enrichment prose and structured records never mention
  scores, points, grading, passing/failing, peer review, or the scoring
  pipeline; no emails; no personal names. The review-queue scan is part of
  the release, and its adjudication is recorded.
- **Snapshots only**: every claim grounds in the frozen snapshot of that
  repo's README/description; evidence excerpts are verbatim and ≤160 chars.
- **Omit-if-unevidenced**: absence of evidence is absence of the field —
  never a guess, placeholder, or `unknown`.
- **One release, two files**: the enrichment and structured staging files are
  replaced and imported together, and their md5s recorded.
- **Scratch is ephemeral**: `.tmp/` working dirs (briefs, outputs, merge
  scripts) are disposable; this runbook + the staged files are the memory.

## 5. Where the first-release artifacts live

- Legacy pass (2021–2023 cohorts): `.tmp/project-gallery-416/structured/` —
  `SCHEMA.md`, briefs, per-batch outputs, validator, merge, review queue.
- Prod-era pass (2024–2026 cohorts):
  `.tmp/project-gallery-416/structured-prod/` — `PROD_SCHEMA.md` (adds the
  `llm`/`adt`/`sma`/`ai` families), briefs builder (`make_briefs_prod.py`),
  validator (`validate_records_prod.py`), outputs, and the release chain:
  `regen_residual.py` (snapshot-audit fails → worklist) →
  `repair_evidence.py` (align each failing excerpt to its verbatim snapshot
  span; dry-run by default) → `hand_fix_evidence_prod.py` (the cases alignment
  cannot settle) → `merge_prod_release.py` (full-coverage gate, quote
  normalization, forbidden-term scan, legacy+prod merge).
- Importer: `scripts/prod/import_project_repo_enrichment.py` (its docstring
  restates the release rules); ingest entry: `data-ingest.md` §22.
