# Design review: monthly AI-referral read (self-review, 2026-12-23)

Surface: the monthly Markdown report in `_docs/analytics/ai-referral-channel/`,
read on GitHub by Marketer. It is a document, not a site page, so dakit
components do not apply. The review covers layout and readability.

**Layout plan (before coding):**
- One primary read: AI signups per site, then sessions and the AI share.
- Signups come before sessions, and the gaps come last per site.
- Methodology goes in one "About this read" section at the end.

**Self-review screenshots** (GitHub-flavoured Markdown rendered by GitHub's
markdown API with GitHub's table styling):

- `2026-12-desktop.png`: 1280px wide.
- `2026-12-mobile.png`: 360px wide.

**Found at 360px and fixed before push:**
- The six-column summary table showed only the site and the AI-signups
  column. A one-sentence headline per site now sits above the table.
- The landing table repeated the signup type on every row. It is now one
  table per signup type.
- An all-zero platform table for sessions is now one sentence.
- A long file path in the header pushed the page to 394px. It moved into
  "About this read", and the page is now exactly 360px.

**Remaining by design:** the platform-split tables (9 columns) scroll
horizontally inside their own box on mobile. The headline sentences carry the
read without them.

Verdict: APPROVED (self-review).
