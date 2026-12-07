"""``{% page_social_image "courses" as card %}``: a site page's in-app card path.

For pages whose view does not set ``og_image_url`` itself (the course list):
the digest path of the page card from ``content.social_images.subjects.PAGES``,
which ``{% social_image card %}`` makes absolute.  Page cards read no database.
"""

from __future__ import annotations

from django import template

from content.social_images.subjects import image_path, page_card

register = template.Library()


@register.simple_tag
def page_social_image(key: str) -> str:
    card = page_card(key)
    return image_path("page", key, card.digest()) if card else ""
