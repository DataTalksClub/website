---
name: Website ops alert
subject: "[DTC website ops] {{ alert_kind }}"
---

Hi {{ user_name }},

Website operational alert: {{ alert_kind }}

{{ alert_summary }}

Counts only; no addresses. Runbook: _docs/runbooks/newsletter-sync.md

— {{ site_name }}
