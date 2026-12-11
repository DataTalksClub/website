---
name: Series session added
subject: "You're registered: {{ event_title }}"
optional_context: [stream_url, qna_url]
---

Hi {{ user_name }},

A new session was added to {{ series_name }} and you're registered.

{{ event_title }}

When: {{ event_when }}

[View the session]({{ event_url }}){: .button}

{% if stream_url %}
[Watch on YouTube]({{ stream_url }})
{% endif %}
{% if qna_url %}
[On-site Q&A]({{ qna_url }})
{% endif %}

Best,<br>
The {{ site_name }} team
