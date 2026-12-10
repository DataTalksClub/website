---
name: Event registration confirmed
subject: "You're registered: {{ event_title }}"
optional_context: [join_url]
---

Hi{% if user_name %} {{ user_name }}{% endif %},

You're registered for **{{ event_title }}**.

**When:** {{ event_when }}
{% if join_url %}
**Join on Zoom:** [{{ join_url }}]({{ join_url }})

This link is for you: please don't share it. We will also send it in the
reminder before the event.
{% endif %}
[Add to calendar]({{ calendar_url }}) · [Event page]({{ event_url }})

**Talk to the community on Slack.** Ask questions, find study partners and
meet people who work in data and AI. Joining Slack is a separate request:
the button opens the request page on our website, and our team reviews every
request before you get an invitation.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

See you there,

— {{ site_name }}
