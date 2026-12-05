---
name: Academy syllabus by email
subject: "{% if lang == 'de' %}Ihr Lehrplan: {{ program_name }} an der DataTalks.Club Academy{% else %}Your syllabus: {{ program_name }} at DataTalks.Club Academy{% endif %}"
---

{% if lang == 'de' %}Guten Tag{% if user_name %} {{ user_name }}{% endif %}, hier ist der Lehrplan als PDF, den Sie angefordert haben. Er
zeigt das Programm Woche für Woche, was Sie bauen und für wen es gedacht ist.
Das Programm ist für die Förderung per Bildungsgutschein (AZAV) konzipiert, und
die Zertifizierung folgt in Kürze.

[Lehrplan (PDF)]({{ syllabus_url }})

Der Link funktioniert 7 Tage lang. Wenn Sie eine Frage haben, antworten Sie
einfach auf diese E-Mail.

Alexey

Sie erhalten diese E-Mail, weil Sie den Lehrplan unter datatalks.club/academy
angefordert haben.{% else %}Hi{% if user_name %} {{ user_name }}{% endif %}, here is the syllabus you asked for, as a PDF. It lists the program week
by week, what you build, and who it is for. The program is designed for
Bildungsgutschein funding (AZAV), and certification is coming soon.

[Syllabus (PDF)]({{ syllabus_url }})

The link works for 7 days. If you have a question, just reply to this email.

Alexey

You are getting this because you asked for the syllabus at
datatalks.club/academy.{% endif %}
