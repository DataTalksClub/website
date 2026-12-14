---
name: You're registered for a course
subject: "Your registration for {{ course_title }}"
optional_context: [start_date]
---

Hi {{ user_name }},

{% if notify_only %}Thanks, your email is confirmed. You asked to hear about the next cohort of {{ course_title }}.
{% elif requires_approval %}Thanks, your application for {{ course_title }} is in. We review every
application and will email you once it is reviewed; submitting does not reserve a seat.
{% else %}You're registered for {{ course_title }}.{% if start_date %} It starts on {{ start_date }}.{% endif %}
{% endif %}
[Open the course]({{ course_url }})

New to DataTalks.Club? [Read the community rules]({{ site_url }}/welcome) and see how to show that you're a member.

Talk to the community on Slack. Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

Best,<br>
The {{ site_name }} team
