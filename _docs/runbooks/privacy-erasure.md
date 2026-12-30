# Erasure by exact email (website and retained CMP database)

Use this procedure after the privacy contact verifies the requester and approves
the scope under the [live privacy policy](https://datatalks.club/privacy).
Record the approval and the address in the restricted privacy case before
running the CLI. Keep any legal or security hold in that case and resolve it
before applying. Use case IDs and aggregate counts in engineering tickets.

In every erasure case, erase the website source before erasing records from
any other source.

## Back up first

Every `apply` writes to a production database. Before it, take a fresh backup
of that database with the CLI:

```bash
dtc privacy backup --database website
dtc privacy backup --database cmp
```

The command streams a fresh `pg_dump -Fc` and copies it to S3. It downloads the
S3 object back and requires the same SHA-256, then restores that copy into a
throwaway local `postgres:16` container with no network. It checks the restored
table count against the dump's table of contents. It writes a manifest without
row data under `~/.local/state/dtc/privacy-backups/` and deletes the local
dump. Both `apply` commands require `--backup-manifest` for their own database.
They refuse a manifest older than 6 hours or one whose S3 object is gone or has
a different size.

The command needs Docker, the AWS CLI with write access to the backup bucket,
and these settings:

* `DTC_PG_DUMP_WEBSITE` and `DTC_PG_DUMP_CMP`: commands that write
  `pg_dump -Fc` of that database to stdout. For example, they can run `pg_dump`
  over SSH inside the `pg-shared` container as its superuser.
* `DTC_PRIVACY_BACKUP_S3_PREFIX`: an `s3://bucket/prefix`. The command appends
  `<database>/YYYY/MM/DD/<database>-pre-erasure-<UTC stamp>.dump`.

Take the host, container and bucket values from the private infrastructure
inventory (`pg-shared` and its backup bucket). Use a prefix whose lifecycle
expires the copy, because the copy still contains the person's data.

## Run the website request

Orin uses the dedicated `service:orin-website-privacy` principal. Its standing
grant is `accounts.erase_website_records`. The DataOps secret
`website-production.orin-dtc-privacy-token` supplies the scoped bearer. After
activating the CLI environment, use this Bash function for the website commands.
It reads the current token on each invocation and passes it only to that
command. Orin can handle approved cases without a Studio sign-in.

```bash
website_erasure() {
  local website_privacy_token
  website_privacy_token="$(dataops secrets get website-production.orin-dtc-privacy-token --field token)" || return 1
  test -n "$website_privacy_token" || return 1
  DTC_URL=https://datatalks.club DTC_TOKEN="$website_privacy_token" dtc privacy erasure "$@"
}
```

The credential grants `privacy.erasure.inspect`, `privacy.erasure.export`,
and `privacy.erasure.apply` only. Rotate it before the vault's `expires_at`
using the standard management credential rotation service and replace the
vault entry with the successor. A production credential administrator can
immediately revoke the active credential by its vault `credential_id` using
the audited `management_auth.services.revoke_credential` operation. Rotation
and revocation are independent of case work.

For staff using a personal credential, grant `accounts.erase_website_records`
explicitly and use a current CLI from website `main`. Approve the device in
the operator's own Studio session after `dtc login --url https://datatalks.club`.
The website commands use the six-hour companion credential saved in that
profile. An explicit `DTC_TOKEN` takes precedence.

Preview and verify require `privacy.erasure.inspect`, export requires
`privacy.erasure.export`, and apply requires `privacy.erasure.apply`.
Obtain approval for the specific case before applying.

```bash
website_erasure export --output ~/.local/state/dtc/privacy-exports/<case-id>.json
website_erasure preview
website_erasure apply --confirm --backup-manifest ~/.local/state/dtc/privacy-backups/website-<stamp>.manifest.json
website_erasure verify
```

The commands prompt without echo for the exact email. Apply also prompts for the
preview token and the export token. Enter the same address each time and apply within 15 minutes using
the same operator principal. Preview counts the records selected for erasure.
Django also deletes dependent records, such as social sign-in tokens and peer
reviews of deleted submissions. Apply reports the actual deletion counts and
replays the recorded result if retried with the same token. Verify checks the
primary database and exits with status 1 if matches remain. The server audits
the operation under its request ID and the credential's principal.

Matching trims surrounding whitespace and ignores case. It keeps plus tags and
dots as entered. A primary account address or verified sign-in alias identifies
at most one account. Account-linked records follow that account. Guest records
match only the requested address. Conflicting account ownership and privileged
accounts require manual review. If the records change or a mail job is running,
follow the CLI error and obtain a fresh preview before applying.

## Export the person's data first

`dtc privacy erasure export --output <new file>` (scope
`privacy.erasure.export`, same permission as erasure) returns the person's
operator-approved website records. It selects them with the erasure rules:
exact address, verified aliases, the one linked account, guest records and
source records. A privileged, conflicting or ambiguous identity is refused
with the erasure error codes (`protected_account`, `ownership_conflict`,
`ambiguous_account`) and nothing is exported.

The records go to a new file created with mode 0600 (an existing file is never
overwritten) under the restricted case storage. Stdout carries only counts,
exclusions, unsupported sources, the file's SHA-256 and the export token. The
file lists the approved fields per source (`APPROVED_FIELDS` in
`accounts/services/privacy_export.py`). It never contains passwords, token
hashes, session or job data, other accounts' rows or staff decisions. Other
email addresses in free text and JSON answers are replaced with
`[redacted-other-address]`, and their count is reported. Review free text for
other people's names before releasing the file; the redaction only recognises
addresses.

The output names what it did not hand over: `exclusions` lists every selected
source that is not exported and why (sessions, queued job data, identity-merge
and CMP import mappings, broadcast bookkeeping, staff moderation decisions), and
`unsupported_sources` lists what the website export cannot reach (the retained
CMP database, the DynamoDB archive, certificate files, the newsletter provider,
Slack archives, the security audit log, backups, unlinked editorial content).
Cover those through their own procedures and record the result in the case.

`apply` requires the export token. The token binds the export to the exact
deletion selection (same operator principal and row set) and to the exported
content. Apply recomputes both under the erasure lock and refuses with
`export_required` or `stale_export` when the token is missing, forged, older
than 24 hours, or the rows or values changed since the export. Export again,
deliver the new file, then take a new preview. Order: export, preview, apply.

DataOps (intake 899cc17d) contract: `dtc privacy erasure export --email ...
--output F` prints JSON with `scope`, `output`, `sha256`, `counts`,
`exclusions`, `unsupported_sources`, `redactions` and `export_token`; exit 0
on success and non-zero with `{"error": {...}}` on refusal. Pass the token to
`apply --export-token`. Never copy the output file into Hub, Git or logs.

## What the website erasure covers

The CLI removes website account and profile data, signup records, event and
course registrations, enrollments and their dependent learning records, and
linked website surveys, downloads, Slack applications and delivery records.
It revokes mapped sign-in sessions and removes matched queued mail work. It
preserves the privacy policy's security audit evidence and Slack abuse-prevention
lineage, detaching account links. Public editorial records and pseudonymous Q&A
with no account or email link require separate identification.

When the shared mail app contains email sequences, preview counts the account's
sequence runs and steps, and export reports them as delivery bookkeeping
exclusions. Apply deletes the owned runs and steps before their matching
deliveries. A delivery still referenced by another account's sequence requires
operator review.

If preview reports certificate references, identify the files through the
restricted case, resolve any retention hold, and remove the public certificate
files and cached copies through the storage owner before applying with
`--certificates-handled`. Keep any required evidence in the restricted case.
The CLI checks database references and does not change object storage.

The website erasure also removes the CMP import claims
(`accounts.CmpLearnerClaim`, `courses.CmpHistoryClaim`) that map the erased
account and learning records to the person's rows in the CMP database.

## Run the retained CMP request

The Course Management Platform stopped on 2026-12-12 and its repository is
archived. The original retention setup kept its `cmp` database in
`pg-shared` with `CONNECT` revoked from the application role.
`dtc privacy cmp` runs erasure SQL through `psql`. When the retained database
is reachable, run preview for every request. Preview reports zero matches
when the person never used CMP.

Confirm that the retained live `cmp` database exists before treating a
connection failure as a preview result. If it is unavailable and only
retained archives can be located, keep the source unresolved and coordinate
archive retention or restore handling with the database owner.

Set `DTC_CMP_PSQL` to a command that runs `psql` on the `cmp` database as a role
that can connect. The command must read SQL from stdin. For example, run it
over SSH with `docker exec -i` in the `pg-shared` container as its superuser.
The CLI appends `-X -q -A -t -v ON_ERROR_STOP=1`. It sends the address hex-encoded on stdin and
never passes it as an argument.

```bash
dtc privacy cmp preview
dtc privacy cmp apply --confirm --backup-manifest ~/.local/state/dtc/privacy-backups/cmp-<stamp>.manifest.json
dtc privacy cmp verify
```

Preview and verify run in a transaction that is always rolled back. Preview
lists the rows apply would delete per table, the blockers, records with other
addresses, and where remaining mentions would be redacted. It also prints a
preview token covering the exact row set. Apply recomputes the plan and fails
with `stale_preview` if anything changed. It then deletes and redacts in a
single transaction and commits only if a full scan finds no remaining mention.

Matching follows CMP's own erasure. The subject is every account whose primary
address or any sign-in address is the exact address, plus every course
registration with that address. Apply deletes:

* the accounts with their tokens, sign-in addresses, social accounts and
  tokens, sessions, group and permission links, and admin log entries;
* enrollments, homework submissions and answers, and project submissions
  with peer reviews, criteria responses, scores, votes and system evaluations;
* leaderboard complaints on the person's enrollments and wrapped statistics;
* matched registrations with their application notifications and referral
  rewards;
* Datamailer contact and outbox events about the person, and the person's
  entry in the wrapped leaderboard.

It keeps other people's rows. Registrations referred by the person are
detached. Complaints the person reported or resolved lose that link. After the
deletions, every remaining text or JSON value that names the exact address as a
whole token is replaced with `erased@redacted.invalid`. This covers aggregate
mail audit logs, for example.

Apply refuses `cmp_in_use` while any other client is connected to the `cmp`
database. Preview reports them as `other_connections`. A CMP process that is
still running can write the person's data back, for example through Datamailer
contact events. Stop the remaining CMP processes before applying. On
2026-12-13 a CMP web container was still connected as `cmp_app`. Revoking
`CONNECT` does not end sessions that are already open.

Apply refuses `protected_account` for staff or superuser accounts and for
accounts that created system project evaluations. It refuses
`other_address_records_present` when a matched account has other addresses or
registrations with another address, or when a matched registration belongs to
another account. Review those records in the restricted case. Pass
`--allow-other-addresses` only if they belong to the same requester. The
account's other registrations are then kept with the account link cleared, as
CMP's `SET_NULL` did. `verify` scans every text and JSON column of the database
and exits 1 if the address remains anywhere.

## Retention and follow-up

Track Relay subscriptions and delivery or tracking data, Slack moderation
archives, and other processor copies in the same restricted case when
applicable. For backups, retain the approved request and its completion date
outside the restored database. Before bringing a restored database into service
or enabling its workers, replay approved erasures completed after the backup and
verify each against the restore. Use the retained approval and the CLI's fresh
preview/apply sequence for both `website` and `cmp`. The final CMP shutdown dump
is kept indefinitely in the backup archive. Record in the restricted case that
it still holds the person's data, and replay the CMP erasure on any restore of it.

For a production smoke check, use a unique synthetic address in a reserved test
domain. `dtc privacy cmp preview` and `verify` never commit, so they are safe
smoke checks against the retained database. For the website, proceed with a
no-op apply only if preview reports zero matches, and verify the resulting zero
counts. Use isolated synthetic fixtures for a check that actually deletes
records. `dtc_cli/tests/test_privacy_cmp_postgres.py` does that for CMP against
the retained schema (`DTC_CMP_INTEGRATION=1`, needs Docker).
