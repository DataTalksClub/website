---
name: You started a course self-paced
subject: "You're registered for {{ course_title }}, self-paced"
---

Hi {{ user_name }},

{% if teach_out %}Thanks, your email is confirmed. The current live cohort of {{ course_title }} is already
running and closed to new registrations, so you can start on your own, at
your own pace.
{% else %}You're registered for {{ course_title }}. No live cohort is running right
now, so you can start on your own, at your own pace.
{% endif %}
[Start module 1]({{ start_url }})

{% if teach_out %}Homework and projects are practice only: you can read and work through
them, but nothing is submitted or graded.{% else %}Homework and projects are practice only until a live cohort starts: you can
read and work through them, but nothing is submitted or graded.{% endif %}

{% if teach_out %}{% if rollover %}You also asked to be enrolled in the next cohort. That does not happen automatically for this course, so check the course page for news.{% else %}We won't move you into the next cohort. You can change that on your home page.{% endif %}{% elif rollover %}When a live cohort is announced, we'll move you into it and email you. Your progress stays.{% else %}We won't move you into the next cohort. You can change that on your home page.{% endif %}

Talk to the community on Slack. Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

Best,<br>
The {{ site_name }} team
