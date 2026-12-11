---
name: Confirm your email to register for a course
subject: "Confirm your email for {{ course_title }}"
optional_context: [start_date]
---

Hi {{ user_name }},

{% if notify_only %}Confirm your email address to finish signing up to hear about the next cohort of {{ course_title }}.{% else %}Confirm your email address to finish {% if requires_approval %}your application for{% else %}registering for{% endif %} {{ course_title }}{% if start_date %} (starts {{ start_date }}){% endif %}.{% endif %}

[{% if notify_only %}Confirm your email{% elif requires_approval %}Confirm and apply{% else %}Confirm and register{% endif %}]({{ confirm_url }}){: .button}

The link works for 7 days. If you didn't ask for this, ignore this email.

If this email landed in Spam, mark it as Not spam. If it landed in Promotions, move it to Primary. A short reply, like "Looking forward to learning", also tells your email provider that you want to hear from us. Only the button confirms your email.

Best,<br>
The {{ site_name }} team
