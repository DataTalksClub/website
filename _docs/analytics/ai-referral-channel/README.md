# AI referral channel: monthly read

Visits that a person makes by clicking a link in an AI assistant (ChatGPT,
Gemini, Perplexity, Claude, Copilot) are their own channel. This folder holds
one report per month for datatalks.club (including the Academy pages) and
aishippinglabs.com. Marketer reads `<YYYY-MM>.md` here every month, next to
the server-log AI-agent panel
([`_docs/audits/2026-12-server-log-ai-agent-segmentation.md`](../../audits/2026-12-server-log-ai-agent-segmentation.md)).

## Run it monthly

On the first working day of the month, from the website checkout on the
operator host (it reads over SSH from `contabo-obs`, `contabo-c` and
`contabo-b`):

```bash
uv run python scripts/ops/ai_referral_channel.py --month YYYY-MM --write
```

Without `--month` it reads the last full month. `--write` stores
`<YYYY-MM>.md` (the read) and `<YYYY-MM>.json` (the same numbers for a panel)
in this folder. Commit both.

## How to read it

1. **Summary first:** signups from the channel, all signups, then sessions and
   the AI share of visits. The channel is judged on signups, not visits.
   Benchmark context: EU ~1.18% of visits in Nov 2026 (SE Ranking). That is
   context, not a target.
2. **Signups** are counted separately from sessions, per site and signup type,
   split by platform and by the page or course they signed up on.
3. **Sessions** are visits whose first page came from an assistant, split by
   platform and landing page.
4. **Gaps** name what the month cannot count yet and who owns the fix.

## Where the numbers come from

| Site | Sessions | Signups |
|---|---|---|
| datatalks.club | Self-hosted Umami visits (consent-gated, public pages). The pageview carries only the assistant's origin (`https://chatgpt.com/`) since 2026-12-23. Before that it carried no referrer at all. | Academy waitlist/syllabus/recording requests (`AcademySignup.attribution`, referrer + UTM). Course registrations: the "How did you hear about us?" free-text answer (self-reported, since 2026-12-22). |
| aishippinglabs.com | None yet: production records no pageviews (GA4 ID blank pending privacy approval, not in Umami). See Gaps. | Account signups and course enrollments by the user's stored first/last-touch referrer and UTM (`analytics.UserAttribution`). |

The platform list (hosts and `utm_source` values) is `ai_referrers` in
[`scripts/ops/bot_segmentation_rules.json`](../../../scripts/ops/bot_segmentation_rules.json).
That is the same file the server-log segmentation uses for AI agents. Add a
host there, then mirror it in `core/static/core/analytics_preferences.js`.
A test fails if the two lists drift apart.
