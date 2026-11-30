"""The persistent JSON-LD entities every page refers to by ``@id``.

One definition each, so the same ``@id`` always carries the same ``sameAs``
list wherever it is emitted: the homepage, the Academy pages and the people
pages.  No ``Offer``, price or Wikidata appears in any of them.
"""

from __future__ import annotations

import json
from typing import Any

SITE_ORIGIN = "https://datatalks.club"

CLUB_ID = f"{SITE_ORIGIN}/#organization"
ACADEMY_ID = f"{SITE_ORIGIN}/academy/#organization"
ALEXEY_PATH = "/people/alexeygrigorev.html"
ALEXEY_ID = f"{SITE_ORIGIN}{ALEXEY_PATH}"

CLUB_SAME_AS = (
    "https://x.com/DataTalksClub",
    "https://www.linkedin.com/company/datatalks-club/",
    "https://www.youtube.com/@DataTalksClub",
    "https://github.com/DataTalksClub",
    "https://www.meetup.com/berlin-datatalks-club/",
    f"{SITE_ORIGIN}/slack.html",
)
ALEXEY_SAME_AS = (
    "https://alexeygrigorev.com/",
    "https://www.linkedin.com/in/agrigorev",
    "https://github.com/alexeygrigorev",
    "https://twitter.com/Al_Grigor",
)


def club_organization() -> dict[str, Any]:
    return {
        "@context": "https://schema.org",
        "@type": "Organization",
        "@id": CLUB_ID,
        "name": "DataTalks.Club",
        "url": SITE_ORIGIN,
        "sameAs": list(CLUB_SAME_AS),
    }


def academy_organization() -> dict[str, Any]:
    """The Academy node: it has no ``sameAs`` of its own, only its parent."""

    return {
        "@context": "https://schema.org",
        "@type": "EducationalOrganization",
        "@id": ACADEMY_ID,
        "name": "DataTalks.Club Academy",
        "url": f"{SITE_ORIGIN}/academy/",
        "parentOrganization": {"@id": CLUB_ID},
    }


def json_script_text(node: dict[str, Any]) -> str:
    """``node`` as JSON that is safe inside a ``<script>`` element."""

    text = json.dumps(node, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
