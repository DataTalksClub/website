"""The public links an applicant chooses to show on their vouch page (intake 7e1fa8d3).

The vouch page named only a site account number and asked the member to "look
at their public profile" without a link. The applicant now adds the links
themselves, in the request's sharing section -- on the Slack join form
(``/slack?join=1``) or, for a request already waiting, in the "Links members
see on your vouch page" fold of the request page -- and reads right there that
members who open the vouch request can see them. Both keep the same vouch
link; nobody reapplies.

Only what the applicant chooses in that section becomes a ``SharedLink`` row.
The LinkedIn profile is the account's own canonical field: it is offered as a
box that starts unticked and names the link it would show, so a private
profile link is never copied merely because the applicant clicks "Request
access". A Slack profile and public posts are kept only when typed in. No
other account link is read onto the vouch page, and the LinkedIn evidence
post, its code, the invitation, staff notes and every other account detail
stay where they were.

Every URL is checked here, on the server, and nothing is ever fetched: the
LinkedIn rules are the request's own (``services.clean_linkedin_url``), a
Slack profile must be a ``<workspace>.slack.com/team/<member>`` address, and a
post must be an ``https`` address below the home page of a known social
network, kept without its query and fragment.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.utils import timezone

from . import linkedin_short_links, services
from .models import Application, SharedLink

#: The longest link a request shows (the request's own LinkedIn limit).
URL_MAX = services.LINKEDIN_URL_MAX
#: How many public posts one request shows.
MAX_POSTS = 3
#: The form's public post fields, in order.
POST_FIELDS = ("post_url", "post_url_2", "post_url_3")
#: The order the vouch page lists a request's links in.
KIND_ORDER = tuple(SharedLink.Kind.values)
#: A validated ``(kind, url)`` pair, as the sharing forms produce.
Entry = tuple[str, str]

SLACK_EXAMPLE = "https://datatalks-club.slack.com/team/U0123456789"
POST_EXAMPLE = "https://x.com/your_handle/status/1234567890"
POST_NETWORKS = "LinkedIn, X, Bluesky, Threads, Instagram, Facebook, Reddit or YouTube"

_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f]")


def _https(value: Any, label: str, example: str) -> tuple[str, str, str]:
    """``(host, path, query)`` of an ``https`` address with no credentials or port."""
    value = value.strip() if isinstance(value, str) else ""
    try:
        parsed = urlsplit(value)
        port = parsed.port
        host = (parsed.hostname or "").lower()
    except ValueError:
        raise ValueError(f"Enter a valid {label}, for example {example}") from None
    if (
        not value
        or len(value) > URL_MAX
        or _UNSAFE.search(value)
        or parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, 443)
    ):
        raise ValueError(f"Enter a valid {label}, for example {example}")
    return host, parsed.path, parsed.query


def clean_profile_url(value: Any) -> str:
    """A normalized ``https://…linkedin.com/in/<name>`` address, or ``ValueError``.

    The profile's own rule (``SlackProfileForm`` saves through it), applied
    strictly: unlike the profile form it does not pass a stored value as it is.
    """
    return services.clean_linkedin_url(
        value.strip() if isinstance(value, str) else "", kind="profile"
    )


_SLACK_HOST = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.slack\.com\Z")
#: A member ID (``U…``) or, from an older link, an ``@username``.
_SLACK_MEMBER = re.compile(r"/team/(U[A-Z0-9]{8,12}|@[A-Za-z0-9._-]{1,64})/?\Z")


def clean_slack_url(value: Any) -> str:
    """``https://<workspace>.slack.com/team/<member>``, or ``ValueError``."""
    host, path, _ = _https(value, "Slack profile URL", SLACK_EXAMPLE)
    member = _SLACK_MEMBER.fullmatch(path)
    if not _SLACK_HOST.fullmatch(host) or member is None:
        raise ValueError(f"Enter a valid Slack profile URL, for example {SLACK_EXAMPLE}")
    return f"https://{host}/team/{member.group(1)}"


#: The networks a public post can be on and the hosts that serve them. A link
#: is a post on its network by being below that host's home page; the path
#: shapes of every network are not catalogued here.
_POST_HOSTS: tuple[tuple[str, str], ...] = (
    ("X", r"(?:www\.|mobile\.)?(?:x|twitter)\.com\Z"),
    ("Bluesky", r"(?:www\.)?bsky\.app\Z"),
    ("Threads", r"(?:www\.)?threads\.(?:com|net)\Z"),
    ("Instagram", r"(?:www\.)?instagram\.com\Z"),
    ("Facebook", r"(?:www\.|m\.|web\.)?facebook\.com\Z"),
    ("Reddit", r"(?:www\.|old\.|new\.)?reddit\.com\Z|redd\.it\Z"),
    ("YouTube", r"(?:www\.|m\.)?youtube\.com\Z|youtu\.be\Z"),
)
_LINKEDIN_HOST = re.compile(r"(?:[a-z0-9-]+\.)*linkedin\.com\Z")
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}\Z")
_POST_LABEL = f"link to a public post on {POST_NETWORKS}"


def network(url: str) -> str:
    """The social network a post link is on (``""`` for any other address)."""
    host = (urlsplit(url).hostname or "").lower()
    if _LINKEDIN_HOST.fullmatch(host) or host == linkedin_short_links.HOST:
        return "LinkedIn"
    return next((name for name, pattern in _POST_HOSTS if re.fullmatch(pattern, host)), "")


def _post_error() -> ValueError:
    return ValueError(f"Enter a valid {_POST_LABEL}, for example {POST_EXAMPLE}")


def clean_post_url(value: Any) -> str:
    """A normalized link to a public post on a known network, or ``ValueError``.

    A LinkedIn app share link (``https://lnkd.in/p/<token>``, the LinkedIn
    mobile app's) is kept exactly as that shape and never resolved here.
    """
    host, path, query = _https(value, _POST_LABEL, POST_EXAMPLE)
    if host == linkedin_short_links.HOST:
        try:
            token = linkedin_short_links.short_link_token(value.strip())
        except linkedin_short_links.ShortLinkError:
            raise _post_error() from None
        return f"https://{host}/p/{token}"
    if _LINKEDIN_HOST.fullmatch(host):
        # The request's own LinkedIn rule: a /posts/… or /feed/update/urn:li:… address.
        try:
            return services.clean_linkedin_url(value.strip(), kind="post")
        except ValueError:
            raise _post_error() from None
    name = network(f"https://{host}")
    path = path.rstrip("/")
    if not name or path == "":
        raise _post_error()
    if name == "YouTube" and path == "/watch":
        # A watch page is addressed by its ``v`` parameter; a link without a
        # single video ID (a playlist, a timestamp) does not open a post.
        video = parse_qs(query).get("v", [""])[0]
        if not _VIDEO_ID.fullmatch(video):
            raise _post_error()
        return f"https://www.youtube.com/watch?v={video}"
    if name == "Facebook" and query and path.count("/") == 1:
        # A Facebook page one path segment deep (``/story.php?story_fbid=…``) is
        # addressed by its query string: kept without it, it would open something else.
        raise _post_error()
    # The query and fragment (share tracking, and anything a token) are dropped.
    return f"https://{host}{path}"


def display(url: str) -> str:
    """A link as the page prints it: without the scheme a reader takes for granted."""
    return re.sub(r"^https?://", "", url)


def label(kind: str, url: str) -> str:
    """What a link is called on the page; a post names its network."""
    if kind == SharedLink.Kind.POST and (name := network(url)):
        return f"Post on {name}"
    return SharedLink.Kind(kind).label


def awaiting(application: Application | None) -> bool:
    """Whether the request still waits for a member's vouch.

    The state in which its links matter: a request waiting for its first
    voucher, or one under an open join-flow appeal that has no voucher yet.
    Once a member has vouched, the request is the community team's to review
    and the links are shown to nobody (the team reads the profile).
    """
    if application is None or application.sponsor_id is not None:
        return False
    if application.state == Application.State.PENDING:
        return True
    return services.appealing(application)


def listed(application: Application) -> list[dict[str, str]]:
    """A request's links in the order the page lists them."""
    rows = sorted(
        SharedLink.objects.filter(application=application),
        key=lambda row: (KIND_ORDER.index(row.kind), row.pk),
    )
    return [
        {
            "kind": row.kind,
            "label": label(row.kind, row.url),
            "url": row.url,
            "text": display(row.url),
        }
        for row in rows
    ]


def initial(application: Application | None, profile_link: str = "") -> dict[str, Any]:
    """The request page form's prefills: a saved list, as it was saved.

    A request that never saved its links (one made before the section existed)
    opens on nothing shared. The profile's LinkedIn is not a prefill: like every
    other choice, it is offered unticked until the applicant chooses it.
    """
    values: dict[str, Any] = {
        "share_linkedin": False,
        "linkedin_url": "",
        "slack_profile_url": "",
        **dict.fromkeys(POST_FIELDS, ""),
    }
    if application is None:
        return values
    free_posts = list(POST_FIELDS)
    rows = (
        SharedLink.objects.filter(application=application).order_by("pk").values_list("kind", "url")
    )
    for kind, url in rows:
        if kind == SharedLink.Kind.POST:
            # In the first free field, so a removed post moves the rest up.
            values[free_posts.pop(0) if free_posts else POST_FIELDS[-1]] = url
        elif kind == SharedLink.Kind.LINKEDIN and profile_link:
            # The box is the section's LinkedIn control while the profile has a
            # link to offer; it names the profile's current one (the snapshot
            # kept here is what members see until the list is saved again).
            values["share_linkedin"] = True
        elif kind in (SharedLink.Kind.LINKEDIN, SharedLink.Kind.SLACK):
            # With no profile link to offer, a LinkedIn kept earlier is the typed link.
            field = "linkedin_url" if kind == SharedLink.Kind.LINKEDIN else "slack_profile_url"
            values[field] = url
    return values


def kept_linkedin(application: Application | None) -> str:
    """The LinkedIn link the request shows now (``""`` for none)."""
    if application is None:
        return ""
    return (
        SharedLink.objects.filter(application=application, kind=SharedLink.Kind.LINKEDIN)
        .values_list("url", flat=True)
        .first()
        or ""
    )


def count(application: Application | None) -> int:
    """How many links a request shows (0 for none, or for no request)."""
    if application is None:
        return 0
    return SharedLink.objects.filter(application=application).count()


def replace(application: Application, entries: Iterable[Entry]) -> int:
    """Make ``entries`` the request's whole list of links; returns how many it holds.

    The list is rewritten as a whole, so a post keeps the order it was
    entered in. The caller holds the request's row and the graph lock
    (``save``, ``save_answers``).
    """
    SharedLink.objects.filter(application=application).delete()
    rows = [
        SharedLink(application=application, kind=kind, url=url)
        for kind, url in dict.fromkeys(entries)
    ]
    SharedLink.objects.bulk_create(rows)
    Application.objects.filter(pk=application.pk).update(shared_links_saved_at=timezone.now())
    return len(rows)


def save(user: Any, form: Any) -> int:
    """Store what the request page's links form holds for the caller's own request.

    Under the same two locks, in the same order, as every decision on a
    request (``services.vouch`` and the rest): the graph lock, then the
    request's row. A vouch that lands between the form's render and its save
    is therefore read here, under the row, and closes the section.
    """
    with transaction.atomic():
        services._lock()
        application = Application.objects.select_for_update().filter(user=user).first()
        if application is None or not awaiting(application):
            raise PermissionDenied("This request no longer shows links to members.")
        if application.state == Application.State.PENDING:
            services._verified_unbanned(user)
        else:
            # A suspended person's request is ``banned`` by state; the rest still holds.
            services._verified(user)
        return replace(application, form.vouch_links)


def answers(form: Any) -> dict[str, Any]:
    """What the onboarding intent keeps of a validated join form's sharing section.

    ``{}`` when the applicant chose nothing, so a blank section is not stored.
    """
    if not form.vouch_links:
        return {}
    kept: dict[str, Any] = {"linkedin": "", "slack": "", "posts": []}
    for kind, url in form.vouch_links:
        if kind == SharedLink.Kind.POST:
            kept["posts"].append(url)
        else:
            kept["linkedin" if kind == SharedLink.Kind.LINKEDIN else "slack"] = url
    return kept


def entries(links: Mapping[str, Any]) -> list[Entry]:
    """A kept sharing section's ``(kind, url)`` pairs, every link checked again.

    A link that no longer passes a rule is left out rather than guessed at.
    """
    kept: list[Entry] = []

    def keep(kind: str, value: Any, cleaner: Any) -> None:
        if not isinstance(value, str) or not value:
            return
        try:
            url = cleaner(value)
        except ValueError:
            return
        if (kind, url) not in kept:
            kept.append((kind, url))

    keep(SharedLink.Kind.LINKEDIN, links.get("linkedin"), clean_profile_url)
    keep(SharedLink.Kind.SLACK, links.get("slack"), clean_slack_url)
    posts = links.get("posts")
    for value in posts[:MAX_POSTS] if isinstance(posts, list) else ():
        keep(SharedLink.Kind.POST, value, clean_post_url)
    return kept


def save_answers(application: Application, stored: Any, *, signed_in: bool) -> int:
    """Store the links a completed Slack intent carries on the request it opened.

    The intent kept the form's answers from the day they were submitted; each
    link is checked again here (``entries``). Only a signed-in start's answers
    carry links: anyone can type an address into a signed-out one. The request
    is read under the graph lock and its own row, the locks
    ``request_details.submit`` took just before in this same transaction, and
    a request that already saved its links from the request page keeps them.
    """
    links = stored.get("vouch_links") if signed_in and isinstance(stored, Mapping) else None
    kept = entries(links) if isinstance(links, Mapping) else []
    if not kept:
        # Nothing chosen (a signed-out start, no section, or a blank one): no
        # lock and no write, the request simply shows no links.
        return 0
    with transaction.atomic():
        services._lock()
        application = Application.objects.select_for_update().get(pk=application.pk)
        if application.shared_links_saved_at is not None:
            return count(application)
        return replace(application, kept)
