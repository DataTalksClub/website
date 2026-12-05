---
name: Daily applications digest
subject: "{{ application_count_label }} to review"
optional_context: [recipient_name]
---

Hi{% if recipient_name %} {{ recipient_name }}{% elif user_name %} {{ user_name }}{% endif %},

{{ application_count_label }} came in from {{ period_label }} (Berlin time).

{% for course in digest_courses %}## {{ course.title }}

{{ course.new_label }}, {{ course.pending_label }} waiting for review in total.{% if course.unconfirmed_label %} {{ course.unconfirmed_label }}.{% endif %}

[Review applications]({{ course.review_url }})

{% endfor %}This digest is sent once a day, only when new applications arrived.

— {{ site_name }}
