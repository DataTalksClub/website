"""Turn a LinkedIn app share link (``https://lnkd.in/p/<token>``) into its post URL.

The LinkedIn Android app shares a post as ``https://lnkd.in/p/<token>``; the
short link answers one redirect to the canonical ``www.linkedin.com/posts/…``
URL. The evidence form accepts that shape by asking the short-link host once:

* only the exact shape is accepted, and the request URL is rebuilt from the
  fixed host and the validated token, so no user-supplied host, port, path or
  credential ever reaches the network;
* ``lnkd.in`` is resolved once, every address must be globally routable, and
  the TLS connection goes to that pinned address while the certificate and the
  ``lnkd.in`` hostname are still verified by the default context;
* one GET, response headers only, a short timeout, no proxy and no redirect
  following; the body is never read;
* the ``Location`` header is data only: it is never requested, it loses its
  query and fragment, and it must pass the canonical post rule
  (``services.clean_linkedin_url``).

Any failure raises ``ShortLinkError`` with copy that asks for the full post URL.
The raw input is never logged.
"""

import http.client
import ipaddress
import logging
import re
import socket
import ssl
from urllib.parse import urlsplit, urlunsplit

from . import services

logger = logging.getLogger(__name__)

HOST = "lnkd.in"
PORT = 443
TIMEOUT_SECONDS = 3.0
#: Connection attempts across the resolved addresses; still one request.
MAX_ADDRESSES = 2
_TOKEN = re.compile(r"[A-Za-z0-9]{4,32}")
_PATH = re.compile(r"/p/(?P<token>[A-Za-z0-9]{4,32})/?\Z")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})

FALLBACK = (
    "We couldn't open this LinkedIn share link. Open the post on LinkedIn, copy its "
    "full link (https://www.linkedin.com/posts/…) and paste it here."
)


class ShortLinkError(ValueError):
    """The share link could not be turned into a post URL; the message is applicant copy."""

    def __init__(self, reason):
        super().__init__(FALLBACK)
        self.reason = reason


def is_short_link(value):
    """Whether ``value`` names the share-link host (any scheme, path or port)."""

    try:
        host = urlsplit(value.strip()).hostname
    except ValueError:
        return False
    return (host or "").rstrip(".") == HOST


def short_link_token(value):
    """The validated token of an exact ``https://lnkd.in/p/<token>`` link.

    A query string or fragment (share tracking) is ignored. Anything else on the
    share-link host raises ``ShortLinkError`` without any network access.
    """

    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise ShortLinkError("shape") from None
    match = _PATH.fullmatch(parsed.path)
    if (
        len(value) > services.LINKEDIN_URL_MAX
        or parsed.scheme != "https"
        or parsed.hostname != HOST
        or parsed.username is not None
        or parsed.password is not None
        or port not in (None, PORT)
        or match is None
    ):
        raise ShortLinkError("shape")
    return match["token"]


#: IPv6 ranges that embed an IPv4 address (IPv4-compatible, NAT64); never pinned.
_EMBEDDING = (
    ipaddress.ip_network("::/96"),
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)


def _global(address):
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        elif any(ip in network for network in _EMBEDDING):
            return False
    return ip.is_global and not ip.is_multicast


def _addresses():
    """``lnkd.in`` socket addresses, IPv4 first; fail closed unless all are global."""

    try:
        infos = socket.getaddrinfo(HOST, PORT, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ShortLinkError("dns") from None
    if not infos:
        raise ShortLinkError("dns")
    if not all(_global(str(info[4][0])) for info in infos):
        raise ShortLinkError("private_address")
    infos.sort(key=lambda info: info[0] != socket.AF_INET)
    return [(info[0], info[4]) for info in infos[:MAX_ADDRESSES]]


class _PinnedConnection(http.client.HTTPSConnection):
    """HTTPS to ``lnkd.in`` over a socket already connected to a vetted address."""

    def __init__(self, sock, context):
        super().__init__(HOST, PORT, timeout=TIMEOUT_SECONDS, context=context)
        self._pinned = sock
        self._tls = context

    def connect(self):
        self.sock = self._tls.wrap_socket(self._pinned, server_hostname=HOST)


def _connect(addresses):
    for family, sockaddr in addresses:
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue
        sock.settimeout(TIMEOUT_SECONDS)
        try:
            sock.connect(sockaddr)
        except OSError:
            sock.close()
            continue
        return sock
    raise ShortLinkError("connect")


def _location(token):
    """The ``Location`` of the single GET for ``https://lnkd.in/p/<token>``."""

    if not _TOKEN.fullmatch(token):
        raise ShortLinkError("shape")
    sock = _connect(_addresses())
    connection = _PinnedConnection(sock, ssl.create_default_context())
    try:
        connection.request(
            "GET",
            f"/p/{token}",
            headers={"User-Agent": "DataTalksClub-website", "Accept-Encoding": "identity"},
        )
        response = connection.getresponse()
        status, location = response.status, response.getheader("Location")
    except (OSError, http.client.HTTPException, ValueError):
        raise ShortLinkError("request") from None
    finally:
        connection.close()
        sock.close()
    if status not in _REDIRECTS or not location:
        raise ShortLinkError("status")
    return location


def canonical_post(location):
    """The canonical post URL a ``Location`` names; it is never requested."""

    try:
        parsed = urlsplit(location.strip())
    except ValueError:
        raise ShortLinkError("target") from None
    bare = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    try:
        return services.clean_linkedin_url(bare, kind="post")
    except ValueError:
        raise ShortLinkError("target") from None


def resolve(value):
    """The canonical LinkedIn post URL behind a share link, or ``ShortLinkError``."""

    try:
        post_url = canonical_post(_location(short_link_token(value)))
    except ShortLinkError as error:
        logger.info("linkedin share link not resolved: %s", error.reason)
        raise
    logger.info("linkedin share link resolved")
    return post_url
