---
name: Survey thank-you with the respondent's tree
subject: "Your tree 🌳 Thank you for the {{ survey_title }}"
optional_context: [confirm_url, confirm_note, greeting_name, certificate_url, certificate_image_url, edit_url]
---

Hi{% if greeting_name %} {{ greeting_name }}{% elif user_name %} {{ user_name }}{% endif %},
{% if confirm_url %}
[Confirm newsletter subscription]({{ confirm_url }}){: .button}

{{ confirm_note }}
{% endif %}
Thank you for filling in the survey. To thank you for your time, we will plant a tree on your behalf.
{% if certificate_url %}

Here is your certificate:
{% if certificate_image_url %}

<a href="{{ certificate_url }}"><img src="{{ certificate_image_url }}" width="560" alt="Your Tree Planting Certificate" style="display:block;width:100%;max-width:560px;height:auto"></a>
{% endif %}

[Download your certificate (PDF)]({{ certificate_url }})
{% endif %}

Share it with your network: [your tree page]({{ tree_page_url }}) · [square picture]({{ tree_square_url }}) · [PDF to keep]({{ tree_pdf_url }}).
{% if edit_url %}

If you want to update your answers, [sign in to edit your response]({{ edit_url }}).
{% endif %}

{% if confirm_url %}
If this email landed in Spam, mark it as Not spam. If it landed in Promotions, move it to Primary. A short reply, like "Looking forward to learning", also tells your email provider that you want to hear from us. Only the button confirms your email.
{% endif %}

Best,<br>
Alexey
