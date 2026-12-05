# Apex SEO cutover

> Completed 2026-12-05: the site is live on datatalks.club; prod.datatalks.club was removed and does not resolve.

The application canonical origin is independent of the serving hostname and of
indexing. The canonical origin must be `https://datatalks.club` and
non-apex hosts such as `dev.datatalks.club` stay blocked from indexing. See the 2026-11-15 migration
audit §3 row 7 and §6.3–6.4.

After deploying the reviewed application, run from the operator checkout using
the current production web container name (the minimal runtime has no uv):

```sh
uv run --no-sync ssh contabo-a 'sudo docker exec <production-web> python manage.py prepare_public_seo'
uv run --no-sync ssh contabo-a 'sudo docker exec <production-web> python manage.py prepare_public_seo --apply --allow-production-write'
```

The first command previews counts only. The second uses the typed, revisioned,
audited operational-settings writer and repairs imported podcast slugs ending
in `.md`. It preserves source keys, provenance, transcripts and checksums. The
parser normalizes subsequent imports, so fresh source syncs preserve the repair.
No data migration or checked-in content projection is involved. Repeating the
command makes no further changes.

Production defaults to `NOINDEX=True`: robots.txt disallows `/` and responses
carry `X-Robots-Tag: noindex, nofollow`. Development remains blocked
independently, and every host other than the apex stays noindex.

The live apex needs `DTC_APEX_CUTOVER=true` in the production application's
persistent environment. This flag switches the application robots body and
public response header together for the apex only; private surfaces remain
noindex. Keep the `dev.` edge noindex policy. Setting the flag to `false` and
redeploying blocks indexing again. This runbook does not authorize DNS or CDN
changes.

Verify with curl that representative public pages have one apex canonical;
every sitemap `<loc>` starts with `https://datatalks.club/`; the mentoring
episode is `/podcast/s01/e05-mentoring-in-tech-how-to-find-and-become-a-mentor`
without `.md`; and non-apex hosts such as `dev.datatalks.club` stay blocked.
Verify the apex robots allows public paths and advertises the apex sitemap,
with no public noindex header, while private routes stay blocked.
No change to `courses.datatalks.club` is part of this procedure.
