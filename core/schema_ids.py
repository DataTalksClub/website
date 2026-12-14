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
    "https://www.instagram.com/datatalksclub/",
    "https://www.tiktok.com/@datatalksclub",
    "https://bsky.app/profile/datatalksclub.bsky.social",
    "https://mastodon.social/@datatalksclub",
    "https://www.meetup.com/berlin-datatalks-club/",
    f"{SITE_ORIGIN}/slack.html",
)
ALEXEY_SAME_AS = (
    "https://alexeygrigorev.com/",
    "https://www.linkedin.com/in/agrigorev",
    "https://github.com/alexeygrigorev",
    "https://twitter.com/Al_Grigor",
    "https://aishippingblog.com/",
    "https://maven.com/alexey-grigorev/from-rag-to-agents",
    "https://www.kaggle.com/agrigorev",
    "https://scholar.google.com/citations?user=xT1V5UwAAAAJ",
)
ALEXEY_JOB_TITLE = "Founder of DataTalks.Club"
ALEXEY_DESCRIPTION = (
    "Alexey Grigorev is the founder of DataTalks.Club, the creator of the Zoomcamp "
    "series of free courses, and a co-founder of AI Shipping Labs. He has 16 years of "
    "experience in software engineering and more than 12 years in AI and machine learning, and "
    "he has built and deployed machine learning systems at startups and enterprises. He "
    "is a Kaggle Master and the author of several technical books, including Machine "
    "Learning Bookcamp."
)
ALEXEY_KNOWS_ABOUT = (
    "AI engineering",
    "Agentic engineering",
    "Coding agents",
    "LLM evaluation",
    "Retrieval-augmented generation",
    "AI agent guardrails",
    "AI automation for business",
    "MLOps",
    "Machine learning engineering",
    "Data engineering education",
    "Online community building",
    "Building in public",
)


def alexey_person_fields() -> dict[str, Any]:
    """What his Person node says beyond name, url and image.

    Only the founder's node carries these: every other profile is described by
    the facts its own profile holds, and the people page adds this to his alone.
    """

    return {
        "description": ALEXEY_DESCRIPTION,
        "jobTitle": ALEXEY_JOB_TITLE,
        "knowsAbout": list(ALEXEY_KNOWS_ABOUT),
        "sameAs": list(ALEXEY_SAME_AS),
    }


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
