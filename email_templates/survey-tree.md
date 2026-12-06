---
name: Survey thank-you with the respondent's tree
subject: "Your tree 🌳 Thank you for the {{ survey_title }}"
optional_context: [confirm_url, confirm_note, greeting_name]
---

Hi{% if user_name %} {{ user_name }}{% elif greeting_name %} {{ greeting_name }}{% endif %},
{% if confirm_url %}
One click left: please confirm your email.

[Confirm your email]({{ confirm_url }})

{{ confirm_note }}
{% endif %}
## Thank you. We planted a tree for you

Thank you for taking the time to fill in the **{{ survey_title }}**. For every
response we plant one tree, and this one is yours.

<a href="{{ tree_page_url }}"><img src="{{ tree_image_url }}" width="560" alt="I planted one tree together with DataTalks.Club" style="display:block;max-width:100%;height:auto"></a>

Share it with your network, so more people plant one too:
[your tree page]({{ tree_page_url }}) ·
[square picture]({{ tree_square_url }}) ·
[PDF to keep]({{ tree_pdf_url }})

## Your answers

{{ answers_summary }}

To change an answer, use the private edit link from the thank-you page. We
don't send that link by email.
{% if confirm_url %}
**Help your email land in Primary (optional)**

1. **Move this email to Primary** if it's in Promotions or Updates. In Gmail
   on a computer, drag it onto the Primary tab and click Yes when Gmail asks
   about future emails. In the Gmail app, tap the three dots, then "Move to",
   then Primary.
2. **Reply "Got it"** if you like. It helps Gmail learn that you want our
   emails. We don't read or process replies, and a reply doesn't confirm
   anything: only the button does.
{% endif %}
Thank you,

— {{ site_name }}
