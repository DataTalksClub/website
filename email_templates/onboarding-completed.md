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
vouch for you or submit a LinkedIn post for review.
{% else %}**Talk to the community on Slack.** Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.
{% endif %}
[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

— {{ site_name }}
