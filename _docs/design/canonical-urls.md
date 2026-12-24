# Canonical page URLs

**Decision by Alexey, 22 December 2026.** Canonical URLs have no trailing slash. The trailing-slash form redirects (301) to the canonical no-slash URL. The home page stays at `/`.

Copy and share the canonical address. Use it for internal links, canonical tags, Open Graph URLs and sitemap entries. Preserve the query string on a slash redirect. Only GET and HEAD take the redirect. When a migrated page also receives form submissions, the old form action still dispatches directly to the same view with its body and CSRF checks intact.

| URL family | Decision | Reason |
| --- | --- | --- |
| Home `/` | Unchanged | The slash is the root path. |
| Academy pages and enrollment landing pages | Slashless | Editorial and signup landing pages. Academy forms submit to separate API routes. |
| Course catalogue, families, cohorts, curriculum, FAQ and project gallery | Slashless | Existing canonical course paths are kept. Former slash spellings route to the associated pages or the existing legacy successor. |
| Wrapped public, personal and member-shared HTML | Slashless | Page and share URLs can be copied without the slash. |
| Blog, books, people, podcast, events, wiki, legal and top-level informational pages | Slashless | Existing clean paths and `.html` addresses remain canonical. A slash after an editorial `.html` path is an alias. |
| Documentation, FAQ hub, browser tools, survey pages, project directory and course certificates | Slashless | Browser destinations. Old form submissions to migrated survey pages still reach the handlers. |
| Slack entry, join methods, invite, redemption, appeal and vouch | Slashless | Old GET and HEAD links redirect. Old POST form actions still reach the original handlers. |
| API, management API, content sync, callbacks, webhooks, background jobs and MCP | Excluded | Client, provider and protocol URLs. |
| Studio pages | Slashless | Old GET and HEAD links redirect. Old POST form actions still reach the original handlers. (Added 24 December 2026.) |
| Auth/account and device-login routes, admin, and live host/Q&A controls | Excluded | Operational routes depend on package/provider URL contracts, forms, and companion clients. |
| Onboarding and campaign registration/confirmation flows, survey certificate-request, and Wrapped sharing actions | Excluded | Existing signed entry points, action handlers, or saved form POST URLs. |
| Feeds, probes, health, sitemap endpoints, document and asset files, JSON and Calendar downloads | Excluded | Machine and file addresses. The entries inside the sitemap use canonical page URLs. |
| Partner and retired redirect addresses | Excluded | The routes already forward visitors to their downstream destination. |
| Leaderboard score breakdowns (`.../leaderboard/<enrollment_id>/`) | Excluded | The slash route is load-bearing: legacy CMP slug redirects and the anonymous rate-limit/fast-404 contracts key on it, and a slashless alias would shadow the legacy redirect to the canonical cohort. |

Public pages share one CloudFront cache entry per path. The edge function in
`DataTalksClub/aws-infra` (`main/edge-live/website-cache.js`) strips tracking
parameters (`utm_*`, `fbclid`, `gclid`) before the lookup, and must not do so on a
slashed path: the origin would then redirect without them. The origin cannot
repair this, so a change to the function needs a Terraform apply to take effect.
