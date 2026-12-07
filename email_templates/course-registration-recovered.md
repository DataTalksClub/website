---
name: Course registration completed after error
subject: "Your registration for {{ course_title }} is complete"
optional_context: [start_date]
---

Hi {{ user_name }},

When you clicked the confirmation link for **{{ course_title }}**, our site hit a temporary error. We have fixed it and completed your {% if requires_approval %}application{% else %}registration{% endif %} on our side{% if not requires_approval and start_date %} (starts {{ start_date }}){% endif %}.

{% if requires_approval %}We review every application and will email you once it is reviewed; submitting does not reserve a seat. You don't need to do anything else.
{% else %}You don't need to do anything else.
{% endif %}
Sorry for the inconvenience.

[Open the course]({{ course_url }})

— {{ site_name }}
