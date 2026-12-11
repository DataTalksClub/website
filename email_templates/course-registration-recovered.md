---
name: Registration completed for you (confirm-link error)
subject: "You're registered for {{ course_title }}"
optional_context: [start_date]
---

Hi {{ user_name }},

{% if requires_approval %}When you confirmed your application for {{ course_title }}, our site had an error. We have submitted your application for you, so there is nothing else you need to do. We review every application and will email you once it is reviewed. Sorry for the inconvenience.
{% else %}When you confirmed your registration for {{ course_title }}, our site had an error. We have completed your registration for you, so there is nothing else you need to do.{% if start_date %} The course starts on {{ start_date }}.{% endif %} Sorry for the inconvenience.
{% endif %}
[Open the course]({{ course_url }})

Best,<br>
The {{ site_name }} team
