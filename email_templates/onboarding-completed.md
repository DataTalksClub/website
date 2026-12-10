---
name: Your signup is complete
subject: "Your DataTalks.Club signup is confirmed"
optional_context: [result_url, result_label]
---

Hi{% if user_name %} {{ user_name }}{% endif %},

Thanks for confirming your email. {{ result_message }}
{% if result_url %}
[{{ result_label }}]({{ result_url }})
{% endif %}
{% if slack_request %}**Your Slack request.** The button below opens your request page on our
website. There you can see its status and ask a member who knows you to
vouch for you. You get the invitation by email once our team approves it.
{% else %}**Talk to the community on Slack.** Ask questions, find study partners and
meet people who work in data and AI. Joining Slack is a separate request:
the button opens the request page on our website, and our team reviews every
request before you get an invitation.
{% endif %}
[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

— {{ site_name }}
