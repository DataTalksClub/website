---
name: Event registration confirmation request
subject: "Confirm your registration: {{ event_title }}"
---

Hi {{ user_name }},

Please confirm your registration for {{ event_title }}.

[Confirm my registration]({{ verify_url }})

Your seat is held only once you confirm. The link works for 24 hours; after
that, register again on the [event page]({{ event_url }}).

If you did not register, ignore this email and nothing happens.

Best,<br>
The {{ site_name }} team
