---
name: Cohort session invitation
subject: "New session for {{ cohort_name }}: {{ event_title }}"
optional_context: [qna_url]
---

Hi {{ user_name }},

You're invited to a new session for {{ cohort_name }}.

{{ event_title }}

When: {{ event_when }}

Open the session page to see the details and register.

[View the session]({{ event_url }}){: .button}

{% if qna_url %}
[On-site Q&A]({{ qna_url }})
{% endif %}

Best,<br>
The {{ site_name }} team
