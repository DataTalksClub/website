---
name: Survey thank-you with the respondent's tree
subject: "Your tree 🌳 Thank you for the {{ survey_title }}"
optional_context: [confirm_url, confirm_note, greeting_name, certificate_url, certificate_name]
---

Hi{% if greeting_name %} {{ greeting_name }}{% elif user_name %} {{ user_name }}{% endif %},
{% if confirm_url %}
One click left: please confirm your email.

[Confirm your email]({{ confirm_url }}){: .button}

{{ confirm_note }}
{% endif %}
We planted a tree for you. Thank you for taking the time to fill in the {{ survey_title }}: for every response we plant one tree, and this one is yours.

<a href="{{ tree_page_url }}"><img src="{{ tree_image_url }}" width="560" alt="I planted one tree together with DataTalks.Club" style="display:block;max-width:100%;height:auto"></a>

Share it with your network, so more people plant one too:
[your tree page]({{ tree_page_url }}) ·
[square picture]({{ tree_square_url }}) ·
[PDF to keep]({{ tree_pdf_url }})

{% if certificate_url %}
Here is the tree certificate you asked for{% if certificate_name %}, made out to {{ certificate_name }}{% endif %}: [download your certificate (PDF)]({{ certificate_url }}). The link is only in this email; the public tree page never shows your name.

{% endif %}To change an answer, use the private edit link from the thank-you page. We
don't send that link by email.
{% if confirm_url %}
If this email landed in Spam, mark it as Not spam. If it landed in Promotions, move it to Primary. A short reply, like "Looking forward to learning", also tells your email provider that you want to hear from us. Only the button confirms your email.
{% endif %}

Best,<br>
The {{ site_name }} team
