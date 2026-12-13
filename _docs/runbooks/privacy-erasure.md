# Website erasure by exact email

Use this procedure after the privacy contact verifies the requester and approves
the scope under the [live privacy policy](https://datatalks.club/privacy).
Record the approval and the address in the restricted privacy case before
running the CLI. Keep any legal or security hold in that case and resolve it
before applying. Use case IDs and aggregate counts in engineering tickets.

## Run the request

Use the repository's normal `dtc` installation and a management credential
issued to the operator. Grant `accounts.erase_website_records` and the
`privacy.erasure.inspect` scope to preview and verify. Apply additionally
requires `privacy.erasure.apply`. Use a short-lived credential and check the
selected `dtc` origin before entering the address.

```bash
dtc privacy erasure preview
dtc privacy erasure apply --confirm
dtc privacy erasure verify
```

The commands prompt without echo for the exact email. Apply also prompts for the
preview token. Enter the same address each time and apply within 15 minutes using
the same operator principal. Preview counts the records selected for erasure.
Django also deletes dependent records, such as social sign-in tokens and peer
reviews of deleted submissions. Apply reports the actual deletion counts and
replays the recorded result if retried with the same token. Verify checks the
primary database and exits with status 1 if matches remain.

Matching trims surrounding whitespace and ignores case. It keeps plus tags and
dots as entered. A primary account address or verified sign-in alias identifies
at most one account. Account-linked records follow that account. Guest records
match only the requested address. Conflicting account ownership and privileged
accounts require manual review. If the records change or a mail job is running,
follow the CLI error and obtain a fresh preview before applying.

## Retention and follow-up

The CLI removes website account and profile data, signup records, event and
course registrations, enrollments and their dependent learning records, and
linked website surveys, downloads, Slack applications and delivery records.
It revokes mapped sign-in sessions and removes matched queued mail work. It
preserves the privacy policy's security audit evidence and Slack abuse-prevention
lineage, detaching account links. Public editorial records and pseudonymous Q&A
with no account or email link require separate identification.

If preview reports certificate references, identify the files through the
restricted case, resolve any retention hold, and remove the public certificate
files and cached copies through the storage owner before applying with
`--certificates-handled`. Keep any required evidence in the restricted case.
The CLI checks database references and does not change object storage.

Track Relay subscriptions and delivery or tracking data, Slack moderation
archives, and other processor copies in the same restricted case when
applicable. Legacy CMP has its own erasure process. For backups, retain the
approved request and its completion date outside the restored database. Before
bringing a restored database into service or enabling its workers, replay
approved erasures completed after the backup and verify each against the restore.
Use the retained approval and the CLI's fresh preview/apply sequence.

For a production smoke check, use a unique synthetic address in a reserved test
domain. Proceed with a no-op apply only if preview reports zero matches. Verify
the resulting zero counts. Use isolated synthetic fixtures for a check that
actually deletes records.
