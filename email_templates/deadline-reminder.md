---
name: Deadline reminder
subject: "{{ email_subject }}"
footer_note: "You receive deadline reminders for courses you are enrolled in; opt out on your profile settings page."
---

Hi {{ user_name }},

{{ intro_text }}

Deadline: {{ deadline }}

[{{ action_text }}]({{ action_url }}){: .button}

Best,<br>
The {{ site_name }} team
