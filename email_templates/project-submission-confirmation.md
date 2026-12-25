---
name: Project submission confirmation
subject: "Project submission saved: {{ project_title }}"
optional_context: [submitted_fields_text, next_steps_text, reviews_link_text, reviews_url]
footer_note: "You are receiving this because homework and project submission emails are enabled in your profile."
---

Hi {{ user_name }},

{{ intro_text }}

{{ update_text }} [{{ update_link_text }}]({{ update_url }})

{% if next_steps_text %}{{ next_steps_text }} [{{ reviews_link_text }}]({{ reviews_url }})

The project page always shows the current dates.

{% endif %}{% if submitted_fields_text %}Submitted details:

{{ submitted_fields_text }}

{% endif %}

Best,<br>
The {{ site_name }} team
