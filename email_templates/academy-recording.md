---
name: Academy session recording
subject: "Recording and materials: {{ session_title }}"
optional_context: [materials_url]
---

Hi{% if user_name %} {{ user_name }}{% endif %}, here is the recording of the
session **{{ session_title }}**:

[Watch the recording]({{ recording_url }})
{% if materials_url %}
The slides and materials are here: [materials]({{ materials_url }})
{% endif %}
The other free sessions are on [{{ sessions_url }}]({{ sessions_url }}).

Alexey

You are getting this because you registered for the session or asked for its
recording at datatalks.club/academy/sessions.
