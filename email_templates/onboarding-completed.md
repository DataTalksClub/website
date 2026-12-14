---
name: Your signup is complete
subject: "Your DataTalks.Club signup is confirmed"
optional_context: [result_url, result_label]
---

Hi {{ user_name }},

Thanks for confirming your email. {{ result_message }}
{% if result_url %}
[{{ result_label }}]({{ result_url }})
{% endif %}
New to DataTalks.Club? [Read the community rules]({{ site_url }}/welcome) and see how to show that you're a member.

{% if slack_request %}Your Slack request. The button below opens your request page on our
website. There you can see its status and ask a member who knows you to
vouch for you or submit a LinkedIn post for review.
{% else %}Talk to the community on Slack. Ask questions, find study partners and
meet people who work in data and AI. Use the button to request Slack access separately.
{% endif %}
[Join DataTalks.Club Slack]({{ slack_url }}){: .button}

Best,<br>
The {{ site_name }} team
