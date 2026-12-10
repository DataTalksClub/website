---
name: Daily registration digest
subject: "Daily registration digest: {{ total_count }} new ({{ digest_date }})"
optional_context: [recipient_name]
---

Hi{% if recipient_name %} {{ recipient_name }}{% elif user_name %} {{ user_name }}{% endif %},

{{ registration_count_label }} came in from {{ period_label }} (Berlin time): {{ confirmed_count }} confirmed, {{ unconfirmed_count }} unconfirmed.

{% for course in digest_courses %}## {{ course.title }}

{{ course.total_count }} new ({{ course.confirmed_count }} confirmed, {{ course.unconfirmed_count }} unconfirmed){% if course.review_url %}. {{ course.pending_review_label }} waiting for review in total.

[Review applications]({{ course.review_url }}){% endif %}

{% endfor %}Unconfirmed means the registrant has not clicked the link in their email yet. This digest is sent once a day, only when new registrations arrived.

— {{ site_name }}
