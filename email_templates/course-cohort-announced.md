---
name: The next cohort is announced
subject: "The {{ cohort_year }} cohort of {{ course_title }} is announced"
optional_context: [start_date]
---

Hi {{ user_name }},

{% if requires_approval %}The {{ cohort_year }} cohort of {{ course_title }} is announced. You asked to join the next cohort, so your registration is now an application for it. We review every application and will email you once it is reviewed.
{% else %}The {{ cohort_year }} cohort of {{ course_title }} is announced, and you're in.{% if start_date %} It starts on {{ start_date }}.{% endif %} From then on your homework and projects are graded. Your progress so far stays.
{% endif %}
[Open the course]({{ course_url }})

Rather keep going on your own? [Stay self-paced]({{ stay_self_paced_url }})

Best,<br>
The {{ site_name }} team
