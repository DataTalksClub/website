"""Entry points for imports that read real production data.

Everything under this package touches a genuine upstream source: a CMP production
export, an event registration archive, a course repository.  Nothing that invents rows
belongs here, and nothing here may import a seeder -- the split is by *what data a
module touches*, so a reader can tell from the path whether a script is safe to point
at a scratch database.

Which database a run writes
---------------------------

Not this package's business to decide per module: ``scripts.prod.target`` owns it, and
every entry point that writes rows takes its selection from there.  ``--database PATH``
is a local SQLite file and ``--deployment-target NAME`` is a reviewed deployed one.
There is no default and no ambient way in, and a deployed write additionally needs
``--allow-production-write NAME`` naming the same target.  Read that package before
changing how anything here is configured.

Two sync models, said by the filename
-------------------------------------

``sync_*``
    **Git-synchronized.** Upstream keeps changing and we re-run this whenever it
    does.  Re-running is the normal case, not the exception.

``import_*``
    **One-time.** Frozen history, read once at migration.  Re-running is still
    safe -- every write is keyed on a natural key -- but nothing upstream is
    going to move.

So a person opening this directory can tell at a glance which scripts they would
ever run twice.  Each module also declares ``SYNC_MODEL`` and
``scripts/tests/test_prod_conventions.py`` checks that the declaration and the
filename agree, so the convention cannot quietly rot.

The course-repository curriculum is git-synchronized and has exactly one ingestion
path, ``content_sync.course_repository_ingest``, shared by the signed push webhook and
``sync_course_repositories`` below.  Registration (``sync_course_repository_sources``)
and pulling (``sync_course_repositories``) are the only entry points here for it --
neither invents a second way in; both call the same registration and ingestion
functions the webhook path calls.  Registered ``ContentSource`` rows say which
repositories exist.

Bootstrapping, and why the order matters
----------------------------------------

An importer either **bootstraps** -- it can populate a database that has no prior rows
of its own domain -- or it **reconciles**: it matches upstream rows against rows that
are already present and writes nothing where it finds no match.

Running a reconciling importer first is not an error.  It is a *silent no-op*, and
that is the trap: ``import_cmp_content`` reported success while writing nothing,
because it only updated cohorts that already existed, so the only way to get data in
was to run a placeholder seeder first and let the real import overwrite the invented
copy.  A production ingest that depends on fake rows existing first is backwards, so
that importer now creates the cohort and its family from the reviewed catalogue.

:data:`BOOTSTRAPPING_ENTRY_POINTS` records which modules bootstrap.  It is checked by
``scripts/tests/test_prod_conventions.py``, so a module that gains or loses the ability is
a deliberate edit rather than a surprise.

``import_shared_course_platform`` is the P6 step of the production data migration
(``_docs/runbooks/production-data-migration.md``, step 9): it is **reconciling, not
bootstrapping** -- it reads only rows that steps 1-4 already wrote, so it runs after
step 4 and before anything serves from the shared course tables (that flip is D5.2,
DataTalksClub/website#415, not this step).

Course catalogue order
----------------------

Three sources write cohorts, and they are not interchangeable:

1. ``import_legacy_zoomcamp`` -- the frozen pre-2024 editions.  Nothing else has them.
2. ``sync_course_repositories`` -- the git-synchronized upstream.  It owns module and
   unit curricula.
3. ``import_cmp_content`` -- reconciles CMP's titles, homework, questions, projects
   and criteria against what the first two wrote.

CMP runs **last** because it reconciles.  The reverse order happened to work only
while no cohort was described by both CMP and a repository; the first time one is,
a CMP-first rebuild refuses on a homework slug collision.

CMP learner order
-----------------

The CMP export also carries the learners, and those three legs are even less
interchangeable.  :data:`CMP_LEARNER_ORDER` records them: ``import_cmp_content``,
then ``import_cmp_learners``, then ``import_cmp_learner_history``.

The history importer reconciles every foreign key it writes against what the first
two wrote -- cohorts, homework, questions, projects and criteria from the content
import, accounts from the learner import -- and it resolves its learners through the
accounts claims file ``import_cmp_learners`` leaves behind, which it is pointed at
with ``--user-claims-file``.  So a reordered run is not an error: it is a silent
partial import that reports success while skipping every row whose parent is not
there yet.  The explicit production-data runner owns this order.

Explicit entry points and exclusions
------------------------------------

Every module here is either an explicit script entry point or named in
:data:`SCRIPT_COMMAND_EXCLUSIONS` with the reason it is deliberately reachable only by
a typed command.  An importer that reads attendee-level personal data or merges real
accounts must remain a consciously started operation rather than part of a local
dataset rebuild.

Being excluded is a statement about *who may start the run*, not about safety: an
importer that reads attendee-level personal data or merges real accounts should cost
a deliberate command, not ride along inside a rebuild.
"""

from __future__ import annotations

SYNC_MODELS = ("git-synchronized", "one-time")

# Modules that can populate a database with no prior rows of their own domain.
BOOTSTRAPPING_ENTRY_POINTS = frozenset(
    {
        "import_cmp_content",
        "import_cmp_learners",
        "import_community_surveys",
        "import_legacy_zoomcamp",
        "import_production_ai_campaign",
        "import_project_repo_enrichment",
        "import_sponsors",
        "import_testimonials",
        "import_tour",
        "sync_course_repositories",
        "sync_course_repository_sources",
    }
)

# The declared course-catalogue order. The reconciler goes last.
COURSE_CATALOGUE_ORDER = (
    "import_legacy_zoomcamp",
    "sync_course_repositories",
    "import_cmp_content",
)

# The declared CMP learner order. The history importer reconciles against both
# of the legs before it and reads the claims file the second one writes.
CMP_LEARNER_ORDER = (
    "import_cmp_content",
    "import_cmp_learners",
    # Fills the learner profiles (work data, confirmation time) from the CMP
    # registrations through the claims the step before wrote.
    "import_cmp_learner_profiles",
    "import_cmp_learner_history",
)

# Modules that deliberately have no general script command: module name -> why. An entry
# here is a decision someone has to argue with, not an omission.
SCRIPT_COMMAND_EXCLUSIONS: dict[str, str] = {
    "import_community_surveys": (
        "Reads respondent-level survey exports that hold purpose-bound contact "
        "emails (never imported); a deliberate, separately invoked run."
    ),
    "sync_homework_solutions": (
        "Requires a private-repository credential or external private checkout and "
        "existing homework targets; never part of a general dataset rebuild."
    ),
    "import_event_registrants": (
        "Reads attendee-level personal data and provider credentials, so it stays a "
        "deliberate, separately invoked run rather than something a local rebuild "
        "does on its way past."
    ),
    "import_academy_sessions": (
        "Reads attendee-level personal data (the Academy backend's session-signup "
        "export) and writes registrations for upcoming events only, so it is a "
        "deliberate, dry-run-first operator command (step 6), never part of a "
        "dataset rebuild."
    ),
    "import_event_duplicate_merges": (
        "Deletes Event rows and moves their registrations, and only for pairs a person "
        "named after reviewing a dry run, so it is a typed operator command and never "
        "part of a dataset rebuild."
    ),
    "import_event_backfill": (
        "Rewrites existing events (pictures, descriptions, speakers, dates, sponsors, "
        "materials) from a reviewed manifest staged outside the repository, so it is "
        "a dry-run-first operator command and never part of a dataset rebuild."
    ),
    "import_historical_certificates": (
        "Reads graduate-level zoomcamp-scoring CSVs and restores missing "
        "Enrollment.certificate_url values on existing cohorts. Deliberate, "
        "dry-run-first operator command, never part of a local dataset rebuild."
    ),
    "import_historical_course_registrations": (
        "Reads subscriber-level Mailchimp export data and restores historical "
        "CourseRegistration rows against existing cohorts. Deliberate, "
        "dry-run-first operator command, never part of a local dataset rebuild."
    ),
    "import_mailchimp_course_tags": (
        "Needs Mailchimp provider credentials and reads subscriber-level personal "
        "data, and additionally depends on the course catalogue already existing "
        "(it reconciles against cohorts, never creates one). Excluded from the "
        "local dataset runner, same as its two Mailchimp siblings."
    ),
    "import_mailchimp_event_tags": (
        "Needs Mailchimp provider credentials and reads subscriber-level personal "
        "data. Step 6, excluded from the local dataset runner."
    ),
    "import_mailchimp_subscriptions": (
        "Needs Mailchimp provider credentials and reads subscriber-level personal "
        "data. Step 6, excluded from the local dataset runner."
    ),
    "import_email_audience_merge": (
        "Reads subscriber-level personal data from the CMP, Mailchimp and Relay "
        "exports and rewrites every account's newsletter flag, so it is a "
        "dry-run-first operator command (data-ingest section 27), never part of a "
        "dataset rebuild."
    ),
    "sync_public_media_hydrate": (
        "Takes the shared target selection but stays a typed operator command: it "
        "fills a media object root from a named source (a checkout, a store, or the "
        "network), which a local dataset rebuild deliberately never does."
    ),
    "sync_public_media_publish": (
        "Takes the shared target selection but stays a typed operator command: it "
        "uploads to the release asset bucket, which no local dataset rebuild may do."
    ),
    "sync_public_media_verify": (
        "Takes the shared target selection but stays a typed operator command: it "
        "checks a configured object store, and verify_local_dataset.py already runs "
        "the same comparison as part of the dataset gate."
    ),
}

# Modules under scripts/prod that are libraries, not entry points: other
# importers compose them, so the entry-point conventions -- SYNC_MODEL, the
# shared target selection, a script command or a SCRIPT_COMMAND_EXCLUSIONS
# reason -- do not apply. `reviewed_release` allocates sequences and resolves
# replay receipts inside the composition of the reviewed editorial importers;
# a target of its own would write a release nothing reviewed describes.
# `identity_manifest` parses and applies the reviewed Event identity manifest;
# `registrant_import` consolidates registrant rows into identities and facts
# and mints provider-discovered Event identities.  Both are domain logic real
# entry points (`import_events.py`, `import_event_registrants.py`) compose --
# neither opens a database connection or a provider export file of its own.
# `event_pictures` looks up the picture every created event must carry in the
# directory those entry points are pointed at.
LIBRARY_MODULES = frozenset(
    {
        "academy_backend_export",
        "event_pictures",
        "identity_manifest",
        "registrant_import",
        "reviewed_release",
    }
)

__all__ = [
    "BOOTSTRAPPING_ENTRY_POINTS",
    "CMP_LEARNER_ORDER",
    "COURSE_CATALOGUE_ORDER",
    "LIBRARY_MODULES",
    "SCRIPT_COMMAND_EXCLUSIONS",
    "SYNC_MODELS",
]
