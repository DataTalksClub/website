---
name: Event reminder
subject: "Reminder: {{ event_title }} starts {{ starts_in }}"
optional_context: [join_url, stream_url, qna_url]
---

Hi {{ user_name }},

{{ event_title }} starts {{ starts_in }}.

When: {{ event_when }}
{% if join_url %}
Join on Zoom: [{{ join_url }}]({{ join_url }})

This link is for you: please don't share it.
{% endif %}
{% if stream_url %}
[Watch on YouTube]({{ stream_url }})
{% endif %}
{% if qna_url %}
[On-site Q&A]({{ qna_url }})
{% endif %}
[Add to calendar]({{ calendar_url }}) · [Event page]({{ event_url }})

Best,<br>
The {{ site_name }} team
