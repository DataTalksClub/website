---
name: You started a course self-paced
subject: "You're registered for {{ course_title }}, self-paced"
---

Hi {{ user_name }},

You're registered for **{{ course_title }}**. No live cohort is running right
now, so you can start on your own, at your own pace.

[Start module 1]({{ start_url }})

Homework and projects are practice only until a live cohort starts: you can
read and work through them, but nothing is submitted or graded.

{% if rollover %}When a live cohort is announced, we'll move you into it and email you. Your progress stays.{% else %}We won't move you into the next cohort. You can change that on your home page.{% endif %}

**Talk to the community on Slack.** Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.

[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

— {{ site_name }}
