---
name: Website mail canary
subject: "[DTC website canary] large-payload mail check {{ canary_id }}"
---

Hi {{ user_name }},

This is the hourly mail canary {{ canary_id }} from the website. Nothing to do: it proves that the production host can still send a large request to Relay and that the mail is delivered. An alert is raised only when this mail stops arriving.

Runbook: _docs/runbooks/mail-canary.md

The rest of this mail is padding that keeps the request above the size limit of the Relay edge.

{{ canary_padding }}
