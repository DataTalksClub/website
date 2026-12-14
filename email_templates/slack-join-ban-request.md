---
name: Slack join ban request for Orin
subject: "[Automated] Slack ban request: {{ request_id }}"
---

Hi {% if user_name %}{{ user_name }}{% else %}Orin{% endif %},

A Slack join request is ready in the Moderator queue. Its ID is `{{ request_id }}`.

Use the Slack ban procedure for this exact request. Look it up with
`ban-queue.py show {{ request_id }}`, then read the current Moderator
authorization and the Slack account state. Use the existing Orin
desktop browser for Slack admin. Proceed only if Moderator still authorizes
the same active account in DataTalks.Club. Confirm the deactivation in Slack
before resolving the Moderator request.
