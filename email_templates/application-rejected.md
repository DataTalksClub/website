---
name: Application rejected
subject: "Your application for {{ course_title }}"
optional_context: [cohort_full_message]
---

Hi {{ user_name }},

Thanks for applying for {{ course_title }}. {% if cohort_full_message %}{{ cohort_full_message }}{% else %}Seats for this edition are limited,
and we could not offer you a place this time.{% endif %}

You are welcome to apply again for a future edition, and the rest of
DataTalks.Club, including our free events and community, is open to you.

Best,<br>
The {{ site_name }} team
