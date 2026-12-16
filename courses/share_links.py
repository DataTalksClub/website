"""The one place the site builds a share-to-X link and a course share post.

Every "Share on X" button reads :func:`x_share_url`, so the intent endpoint,
the encoding and the length budget live here once.  Every course share post
is built by :func:`course_share_text`, so the learner voice, the start date
and the length fit live here once: the checklist's "Tell people you're in"
step and the invite panel's X button share one draft.  The account is tagged
as ``@DataTalksClub``: written as "DataTalks.Club" X links it as a domain
instead of tagging the account.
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
    """The X post-intent URL for ``text``, with ``url`` as its own parameter.

    The link rides in the ``url`` parameter, never inside ``text``: the
    native share sheet takes the same split (``text`` + ``url`` fields), so
    the link appears exactly once either way.
    """

    params = {"text": text}
    if url:
        params["url"] = url
    return f"{X_POST_INTENT}?{urlencode(params, quote_via=quote)}"


LINKEDIN_SHARE = "https://www.linkedin.com/sharing/share-offsite/"


def linkedin_share_url(url: str) -> str:
    """LinkedIn's share dialog for ``url``: it takes the link only and unfurls its card."""

    return f"{LINKEDIN_SHARE}?{urlencode({'url': url}, quote_via=quote)}"


COURSE_SHARE_TOPICS: dict[str, str] = {
    "production-ai-agents-generative-media": (
        "building AI agents that run image, video and audio models on serverless GPUs"
    ),
    "de-zoomcamp": "building pipelines that move data from sources to a warehouse",
    "ml-zoomcamp": (
        "building, evaluating and deploying machine learning models, "
        "from regression to deep learning"
    ),
    "mlops-zoomcamp": "deploying, monitoring and maintaining ML models in production",
    "llm-zoomcamp": "building, evaluating and monitoring production LLM applications",
    "ai-dev-tools-zoomcamp": (
        "building, testing and deploying a full-stack application with AI coding agents"
    ),
    "sma-zoomcamp": ("collecting stock market data with Python and backtesting trading strategies"),
}


def course_share_topics(course_slug: str) -> str:
    """The curated topic clause for a course family slug, or "" when unknown.

    Clauses are verified one-line facts from each course's live page, kept
    only for courses we can state truthfully; an unknown course shares the
    plain free-and-hands-on sentence instead of a made-up topic.
    """

    return COURSE_SHARE_TOPICS.get(course_slug, "")


def course_share_text(
    *, course_title: str, start_date: date | None, today: date, topics: str = ""
) -> str:
    """The post a learner shares about a course they joined, in learner voice.

    The text carries no link: the share target gets the URL separately (the
    X intent's ``url`` parameter, the native share sheet's ``url`` field), so
    the link appears exactly once whatever button the reader uses.  An
    edition that has not started names its start date; a running one says
    the learner is in it.  A curated ``topics`` clause names what the course
    actually teaches; an unknown course falls back to the plain
    free-and-hands-on sentence.  When the draft will not fit X's limit the
    sentences are dropped shortest-first; only a near-model-limit title is
    then cut, at a word boundary -- never the date, the account tag or the
    closing line, and never an ellipsis.
    """

    if start_date is not None and start_date > today:
        starts = f"{start_date:%b} {start_date.day}"
    else:
        starts = ""

    def sentence(title: str, form: int) -> str:
        if starts:
            opener = f"I just signed up for {title} by {X_ACCOUNT}"
            if form == 0 and topics:
                body = f"It's a free, hands-on course on {topics}, starting {starts}."
            elif form <= 1:
                body = f"It's a free, hands-on course starting {starts}."
            else:
                return f"{opener}, starting {starts}.\n\nJoin me:"
            return f"{opener}. {body}\n\nJoin me:"
        opener = f"I'm joining {title} with {X_ACCOUNT}"
        if form == 0 and topics:
            return f"{opener}. It's a free, hands-on course on {topics}.\n\nJoin me:"
        if form <= 1:
            return f"{opener}. It's a free, hands-on course.\n\nJoin me:"
        return f"{opener}.\n\nJoin me:"

    # The link rides in the url parameter, so the text's own budget is the
    # post limit less one counted link and the separator before it.
    limit = X_POST_LIMIT - X_LINK_LENGTH - 1
    first_form = 0 if topics else 1
    text = sentence(course_title, first_form)
    for form in (first_form + 1, 2):
        if x_post_length(text) <= limit:
            break
        text = sentence(course_title, form)
    if x_post_length(text) > limit:
        # Only a near-model-limit title can still overflow.  Count the fixed
        # overhead of the closing form once and shorten the title to fill
        # the rest, cutting at a word boundary rather than mid-word.
        budget = x_post_length(sentence("", 2)) + X_LINK_LENGTH + 1
        keep = max(X_POST_LIMIT - budget, 1)
        cut = course_title[:keep]
        text = sentence(cut.rsplit(" ", 1)[0] if " " in cut else cut, 2)
    return text
