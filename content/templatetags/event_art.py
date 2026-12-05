"""Template helpers for the speaker tile drawn in HTML (``public/_event_art.html``).

The tile is the on-site picture of an event or a podcast episode: it is drawn
from the record's own title, type and speakers on every request, so it is
always current and no stored image is involved.
"""

from __future__ import annotations

from django import template

register = template.Library()

#: A title longer than this keeps only its main part on the tile.
_LONG_TITLE = 60


@register.filter(name="art_headline")
def art_headline(title: object) -> str:
    """The title as the tile prints it.

    The rule banner-generator's ``dtc-event-speaker`` template applies, so the
    tile and the off-site picture read the same: a title over 60 characters
    with a colon keeps only the part before it ("Production AI Agents for
    Generative Media: Live Q&A with ..." becomes "Production AI Agents for
    Generative Media"); a series episode ("Hireable With AI #3: Topic: details")
    keeps the series and the topic.  A main part shorter than 12 characters is
    too thin to stand alone, so the whole title stays.
    """

    text = str(title or "").strip()
    if len(text) <= _LONG_TITLE or ":" not in text:
        return text
    parts = [part.strip() for part in text.split(":")]
    head = parts[0]
    if head.rsplit("#", 1)[-1].isdigit() and "#" in head:
        return f"{head}: {parts[1]}" if len(parts) > 2 else text
    return head if len(head) >= 12 else text


@register.filter(name="art_title_size")
def art_title_size(headline: object) -> str:
    """The size step of the tile title: ``s`` short, ``m`` medium, ``l`` long.

    The off-site picture fits its title with a script; the tile picks one of
    three sizes by length instead, each sized so that many characters fill at
    most the lines the title area holds.
    """

    length = len(str(headline or ""))
    if length <= 40:
        return "s"
    if length <= 64:
        return "m"
    return "l"
