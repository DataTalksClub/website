"""In-app 1200 x 630 social (link-preview) images, drawn without a browser.

A card is the site's event art (``public/_event_art.html``) redrawn as an SVG
template (``public/social_card.svg``) and rasterized to PNG with resvg, using
fonts bundled in ``fonts/``.  Nothing here calls the banner-generator Lambda or
a headless browser.

* :mod:`.cards` -- what a card shows (:class:`~.cards.SocialCard`) and its
  digest, the hash of everything drawn plus the template version;
* :mod:`.render` -- the layout, the SVG and the PNG;
* :mod:`.subjects` -- the card of each subject (an event, a podcast episode,
  a course, a site page) and its public URLs;
* :mod:`.store` -- lazy generation: the first request renders and keeps the
  PNG in ``content.SocialImage``, keyed by the digest.

The page's ``og:image`` names ``<subject path>/social/<digest>.png``.  A changed
title, date, speaker or photo changes the digest, so the URL changes and Slack,
X and LinkedIn fetch the new picture; the old URL redirects to the new one.
"""
