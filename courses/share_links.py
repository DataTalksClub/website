"""The one place the site builds a share-to-X link and a course share post.

Every "Share on X" button reads :func:`x_share_url`, so the intent endpoint,
the encoding and the length budget live here once.  The account is tagged as
``@DataTalksClub``: written as "DataTalks.Club" X links it as a domain instead
of tagging the account.
"""

from __future__ import annotations

import re
from datetime import date
from urllib.parse import quote, urlencode

X_POST_INTENT = "https://x.com/intent/post"
X_SHARE_LABEL = "Share on X"
X_ACCOUNT = "@DataTalksClub"
# X counts a post's length with every link shortened to a t.co address of
# this many characters, whatever the link's own length.
X_POST_LIMIT = 280
X_LINK_LENGTH = 23

_LINK = re.compile(r"https?://\S+")


def x_post_length(text: str, url: str = "") -> int:
    """The length X counts for ``text`` (plus a separate ``url``, if any)."""

    links = _LINK.findall(text) + ([url] if url else [])
    bare = _LINK.sub("", text)
    separator = 1 if url else 0
    return len(bare) + X_LINK_LENGTH * len(links) + separator


def x_share_url(text: str, url: str = "") -> str:
    """The X post-intent URL for ``text``, with ``url`` as its own parameter."""

    params = {"text": text}
    if url:
        params["url"] = url
    return f"{X_POST_INTENT}?{urlencode(params, quote_via=quote)}"


LINKEDIN_SHARE = "https://www.linkedin.com/sharing/share-offsite/"


def linkedin_share_url(url: str) -> str:
    """LinkedIn's share dialog for ``url``: it takes the link only and unfurls its card."""

    return f"{LINKEDIN_SHARE}?{urlencode({'url': url}, quote_via=quote)}"


def course_share_text(
    *, course_title: str, course_url: str, start_date: date | None, today: date
) -> str:
    """The post a learner shares about a course they joined.

    An edition that has not started names its start date; a running one says
    the learner is in it.  The course URL is inside the text so the card
    unfurls.  A title long enough to break X's limit is shortened, never the
    URL or the account tag.
    """

    def compose(title: str) -> str:
        if start_date is not None and start_date > today:
            starts = f"{start_date:%b} {start_date.day}"
            return (
                f"I just signed up for {title} by {X_ACCOUNT}: free, hands-on, "
                f"starts {starts}. Join me: {course_url}"
            )
        return f"I'm learning {title} with {X_ACCOUNT}, free and hands-on. Join me: {course_url}"

    text = compose(course_title)
    overflow = x_post_length(text) - X_POST_LIMIT
    if overflow > 0:
        keep = max(len(course_title) - overflow - 1, 1)
        text = compose(course_title[:keep].rstrip() + "…")
    return text
