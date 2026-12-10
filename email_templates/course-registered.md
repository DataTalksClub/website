---
name: You're registered for a course
subject: "Your registration for {{ course_title }}"
optional_context: [start_date]
---

Hi {{ user_name }},

{% if requires_approval %}Thanks, your application for **{{ course_title }}** is in. We review every
application and will email you once it is reviewed; submitting does not reserve a seat.
{% else %}You're registered for **{{ course_title }}**.{% if start_date %} It starts on {{ start_date }}.{% endif %}
{% endif %}
[Open the course]({{ course_url }})

**Talk to the community on Slack.** Ask questions, find study partners and
meet people who work in data and AI. Joining Slack is a separate request:
the button opens the request page on our website, and our team reviews every
request before you get an invitation.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

— {{ site_name }}
