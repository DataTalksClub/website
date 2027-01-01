"""Placement markers shared by the article parser and the signup pipeline."""

from urllib.parse import urlencode, urlsplit, urlunsplit

WEEKLY_PLACEMENT_TAGS = {
    "in-text": "weekly-sweep-in-text",
    "mid-page": "weekly-sweep-mid-page",
}


def placement_tag(value: object) -> str:
    return value if isinstance(value, str) and value in WEEKLY_PLACEMENT_TAGS.values() else ""


def placement_utm(placement: str) -> str:
    return urlencode(
        {
            "utm_source": "datatalks-club",
            "utm_medium": "onsite-block",
            "utm_campaign": "dead-invitation-sweep-2027-01",
            "utm_content": placement,
        }
    )


def attributed_page(page: str, tag: str) -> str:
    if not tag:
        return page
    placement = tag.removeprefix("weekly-sweep-")
    try:
        parts = urlsplit(page)
    except ValueError:
        return ""
    return urlunsplit(parts._replace(query=placement_utm(placement), fragment=""))
