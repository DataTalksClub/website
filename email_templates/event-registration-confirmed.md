---
name: Event registration confirmed
subject: "You're registered: {{ event_title }}"
optional_context: [join_url, stream_url, qna_url]
---

Hi {{ user_name }},

You're registered for {{ event_title }}.

When: {{ event_when }}
{% if join_url %}
Join on Zoom: [{{ join_url }}]({{ join_url }})

This link is for you: please don't share it. We will also send it in the
reminder before the event.
{% endif %}
{% if stream_url %}
[Watch on YouTube]({{ stream_url }})
{% endif %}
{% if qna_url %}
[On-site Q&A]({{ qna_url }})
{% endif %}
[Add to calendar]({{ calendar_url }}) · [Event page]({{ event_url }})

New to DataTalks.Club? [Read the community rules]({{ site_url }}/welcome) and see how to show that you're a member.

Talk to the community on Slack. Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

Best,<br>
The {{ site_name }} team
