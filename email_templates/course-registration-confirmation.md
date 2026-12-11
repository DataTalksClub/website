---
name: Course registration confirmation
subject: "Confirm your registration for {{ course_title }}"
optional_context: [start_date, verify_email_prompt, suggested_courses]
---

Hi {{ user_name }},

{% if notify_only %}Thanks for asking to hear about the next cohort of {{ course_title }}. Please confirm your email address.{% else %}Thanks for registering for {{ course_title }}. Please confirm your email address to complete your registration.{% endif %}
{% if requires_approval and not notify_only %}
Your application will then wait for review: acceptance is not automatic, and we will
email you once it is approved.
{% endif %}
{% if confirmation_url %}
[Confirm registration]({{ confirmation_url }}){: .button}

The link works for 7 days. If you didn't register, ignore this email.

If this email landed in Spam, mark it as Not spam. If it landed in Promotions, move it to Primary. A short reply, like "Looking forward to learning", also tells your email provider that you want to hear from us. Only the button confirms your email.

{% endif %}{% if start_date %}The course starts on {{ start_date }}. {% endif %}Everything you need lives on the
course page:

[Open the course]({{ course_url }})

{{ verify_email_prompt }}

{{ suggested_courses }}

Best,<br>
The {{ site_name }} team
