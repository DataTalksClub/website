# OAuth identity cutover

One login key represents either a normalized email or a provider and UID.
The database enforces uniqueness of each key and of the user and provider
pair. A member can use multiple providers. A disputed email has no owner.
An established provider UID takes precedence over an email change.

The Google callback reads the keys, user, eligibility and allauth account in
one indexed SELECT. Session load and rotation remain separate. The rotation
write also retires the old key and records the user mapping. Never reuse
a cached anonymous session after login. First links and signups require
writes. First links still protect privileged users and revoke old sessions.
A historical account redirect checks the surviving owner's provider.
GitHub uses the same lookup when addresses are ready. When they arrive
late, a UID miss requires an email read so a returning member never waits
on the addresses endpoint.

## Before every production migration

1. Save a fresh full custom-format PostgreSQL dump outside the checkout
   under restrictive permissions. Check its SHA-256 digest. Upload the dump
   to the configured private S3 backup bucket. Verify its object length and
   compare the full readback SHA-256 to the local dump before proceeding.
2. Restore into an empty, isolated PostgreSQL instance of the same major
   version with no network or application workers. Use pg_restore with
   --exit-on-error, --no-owner and --no-acl. Require success, compare user,
   provider, address and migration counts with the snapshot, and require
   zero invalid indexes. Record aggregate evidence in Hub. Stop if any
   check fails. Destroy the isolated instance and retain the protected dump.
3. Before accounts.0020, group social accounts by provider and UID and by
   user and provider. Require zero duplicate groups in both. Group nonempty
   normalized addresses from accounts_user, accounts_ext_identitystate
   and account_emailaddress by distinct user. Review disputed keys without
   exposing addresses. Never merge accounts or choose a winner.
4. Rehearse on restored data. Check counts, index plans and write lock time.
   Keep the previous application digest. Confirm no other pending migrations
   have entered the release without their own backup and restore checks.

## Rollout and checks

The migration adds accounts_loginidentity, installs transactional triggers
for the four source tables and backfills keys while writes to those tables
are locked. PostgreSQL gives up acquiring the locks after three seconds.
The migration transaction rolls back on constraint or count failure.
The existing user, provider and address records are untouched. Old and new
workers can coexist. Trigger updates cover bulk writes and signup SQL too.
After upgrading Python's Unicode tables, verify casefold parity before
changing the immutable normalizer and rebuilding its expression indexes.

Compare the migration's provider count with the social account count,
email count with distinct nonempty normalized addresses, and ownerless
count with disputed addresses. Require zero provider mapping mismatches.
Check the standby has replayed the migration before switching readers.
Run the callback tests for login, signup, duplicate rejection, provider
changes, quarantined accounts and session rotation. Check real callback
status, statement counts and p50/p95 against a matched production window.
Report sample sizes and provider, database and queue timings separately.

## Rollback

Return all web and worker replicas to the previous image first. Leave
the additive table in place during the rollback. If the triggers or indexes
must be removed, take and restore-check another backup, check the reverse
migration plan for dependents, then use the image containing the migration
to run `uv run python manage.py migrate accounts 0019`. This removes the
triggers, functions, auxiliary indexes and login keys. It leaves all source
rows and sessions intact. Verify login and counts again. Restore the full
backup only into an isolated recovery database for reconciliation. Never
overwrite intervening production signups with an older snapshot.
