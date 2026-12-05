---
name: Academy confirmation request
subject: "Confirm your email for {{ request_title }}"
---

Hi{% if user_name %} {{ user_name }}{% endif %},

Please confirm your email for {{ request_title }}:

[Confirm my email]({{ confirm_url }})

Nothing else is sent until you click. The link works for 7 days. If you did
not ask for this, ignore this email and nothing happens.

Alexey
