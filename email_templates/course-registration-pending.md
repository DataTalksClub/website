---
name: Confirm your email to register for a course
subject: "Confirm your email for {{ course_title }}"
optional_context: [start_date]
---

Hi{% if user_name %} {{ user_name }}{% endif %},

{% if notify_only %}Confirm your email address to finish signing up to hear about the next cohort of **{{ course_title }}**.{% else %}Confirm your email address to finish {% if requires_approval %}your application for{% else %}registering for{% endif %} **{{ course_title }}**{% if start_date %} (starts {{ start_date }}){% endif %}.{% endif %}

[{% if notify_only %}Confirm your email{% elif requires_approval %}Confirm and apply{% else %}Confirm and register{% endif %}]({{ confirm_url }})

This is the only step you need: the button opens a page with one more click,
and nothing is registered until you make it. The link works for 7 days, on
any device. If you did not ask for this, ignore this email.

**Optional: help our emails reach you.** If this email landed in Promotions
or Updates, move it to Primary (in Gmail on a computer, drag it onto the
Primary tab and click Yes when Gmail asks about future emails; in the Gmail
app, tap the three dots, then "Move to", then Primary). Replying "Got it"
also helps delivery. Replies are not read by a machine and do not confirm
anything.

— {{ site_name }}
