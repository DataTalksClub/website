---
name: Daily registration digest
subject: "Daily registration digest: {{ total_count }} new ({{ digest_date }})"
optional_context: [recipient_name, overdue_days]
---

Hi{% if recipient_name %} {{ recipient_name }}{% elif user_name %} {{ user_name }}{% endif %},

{{ registration_count_label }} came in from {{ period_label }} (Berlin time): {{ confirmed_count }} confirmed, {{ unconfirmed_count }} unconfirmed.

{% for course in digest_courses %}{{ course.title }}: {{ course.total_count }} new ({{ course.confirmed_count }} confirmed, {{ course.unconfirmed_count }} unconfirmed){% if course.review_url %}. {{ course.pending_review_label }} waiting for review in total.

[Review applications]({{ course.review_url }}){% endif %}

{% endfor %}{% if overdue_applications %}## Applications pending for more than {{ overdue_days }} days

{% for queue in overdue_applications %}- {{ queue.title }}: {{ queue.count_label }}. Oldest: {{ queue.oldest_age_label }}. [Review applications]({{ queue.review_url }}).
{% endfor %}
{% endif %}Unconfirmed means the registrant has not clicked the link in their email yet. This digest is sent when there are new registrations or overdue applications.
