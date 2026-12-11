---
name: Course registration confirmation
subject: "Confirm your registration for {{ course_title }}"
optional_context: [start_date, verify_email_prompt, suggested_courses]
---

Hi {{ user_name }},

{% if notify_only %}Thanks for asking to hear about the next cohort of **{{ course_title }}**! Please click the confirmation link to confirm your email address.{% else %}Thanks for registering for **{{ course_title }}**! Please click the confirmation link to complete
your registration.{% endif %}
{% if requires_approval and not notify_only %}
Your application will then wait for review: acceptance is not automatic, and we will
email you once it is approved.
{% endif %}
{% if confirmation_url %}[Confirm registration]({{ confirmation_url }}){: .button}

You MUST click this confirmation link to complete registration. The link expires after 7 days. If you did not register, ignore this email.

**Make sure our future course emails reach your inbox:**

1. **If this email landed in Spam**, mark it as **Not spam**.
2. **If it landed in Promotions**, drag it to **Primary** (or **Updates**).
3. **Click the button above** to verify your email and complete registration.
4. **Reply to this email** with a quick word like "Ready" or "Hi" — this tells your email provider you want to hear from us so future course updates reach your primary inbox.

{% endif %}{% if start_date %}The course starts on {{ start_date }}. {% endif %}Everything you need lives on the
course page:

[Open the course]({{ course_url }})

{{ verify_email_prompt }}

{{ suggested_courses }}

See you there,

— {{ site_name }}
