"""Access-log redaction for paths that carry a recipient token.

The deployed access format already excludes the query string, the client address
and every request header, because until now the only secrets in a request lived
there.  Relay's recipient links break that assumption: the open, click and
unsubscribe links it renders into mail carry an opaque per-recipient token in
the *path*, and the path is the one part of the request the access log keeps.

A token identifies one person and is enough on its own to read their unsubscribe
page or to unsubscribe them, so it must not be written to an access log that is
shipped, retained and searchable.  This logger keeps the route -- which is what
the log is for -- and replaces the token segment with a fixed marker.

Beyond those known token routes, any path can carry personal data (an email
address or a name typed into a URL), so the logger never writes the concrete
path at all (t4291u): the path atoms print the route template that
``core.access_log_context`` labelled the request with (``/courses/<slug:slug>/``,
``unmatched``, ``/static/*``, or ``-`` for a request answered before Django).

This module is imported by gunicorn's arbiter before Django is configured, so it
imports nothing from Django and reads no settings.
"""

from __future__ import annotations

import re

from gunicorn.glogging import Logger  # type: ignore[import-untyped]

REDACTED_SEGMENT = "[token]"
SESSION_COOKIE_PREFIX = "sessionid="
# Gunicorn atoms that carry the concrete request path (``U``, the request line
# ``r``) or the path and query (``{raw_uri}e`` and friends).
PATH_ENVIRON_ATOMS = ("{path_info}e", "{raw_uri}e", "{request_uri}e", "{script_name}e")
# Includes the recipient links in community_base/mail/urls.py and the site's
# own emailed links. Written as literal route shapes rather
# than a generic "redact the last segment of every path" rule, so a path is
# redacted because someone decided it should be, not by accident.
#
# Matched anywhere in an atom rather than against a whole value, so the request
# line and the path atom are both covered even though the deployed format uses
# only the path.
TOKEN_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"/onboarding/confirm/[A-Za-z0-9._~%-]+"),
        f"/onboarding/confirm/{REDACTED_SEGMENT}",
    ),
    (
        re.compile(r"/community/slack/redeem/[A-Za-z0-9._~%-]+"),
        f"/community/slack/redeem/{REDACTED_SEGMENT}",
    ),
    (
        re.compile(r"/community/slack/vouch/[A-Za-z0-9._~%-]+"),
        f"/community/slack/vouch/{REDACTED_SEGMENT}",
    ),
    (
        re.compile(r"(/surveys/[A-Za-z0-9_-]+/certificate/)[A-Za-z0-9._~%:-]+"),
        rf"\g<1>{REDACTED_SEGMENT}",
    ),
    (re.compile(r"/t/o/[A-Za-z0-9._~%-]+\.gif"), f"/t/o/{REDACTED_SEGMENT}.gif"),
    (re.compile(r"/t/c/[A-Za-z0-9._~%-]+"), f"/t/c/{REDACTED_SEGMENT}"),
    (re.compile(r"/unsubscribe/[A-Za-z0-9._~%-]+"), f"/unsubscribe/{REDACTED_SEGMENT}"),
)


def redact_token_path(value: str) -> str:
    """Replace the token segment of a recipient link, leaving the route intact."""

    if not isinstance(value, str) or not value:
        return value
    for pattern, replacement in TOKEN_PATH_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def is_token_bearing_path(path: object) -> bool:
    return isinstance(path, str) and any(pattern.search(path) for pattern, _ in TOKEN_PATH_PATTERNS)


class RecipientTokenSafeLogger(Logger):
    """Gunicorn access logger that never writes a recipient token.

    High-frequency readiness and liveness probes are omitted from the access
    log so they do not crowd user requests out of the bounded retention window.

    Gunicorn builds an atom for every request header, response header and WSGI
    environment variable, so the path appears under several keys, not only the
    one the deployed format uses.  Redacting every string atom of a recipient
    request keeps a future format change from reintroducing the leak, and the
    single cheap path test keeps that work off the other 99% of requests.
    """

    def access(self, resp, req, environ, request_time):  # type: ignore[no-untyped-def]
        if environ.get("PATH_INFO") in {"/health/live", "/health/ready"}:
            return
        super().access(resp, req, environ, request_time)

    @staticmethod
    def _label_unrouted(values: dict, environ: dict) -> None:  # type: ignore[type-arg]
        """Route/authenticated labels for requests answered before Django.

        WhiteNoise serves ``/static/`` ahead of the middleware stack, so no
        route or user was resolved.  Label those requests here; the session
        cookie's presence (never its value) stands in for authentication.
        """

        path = environ.get("PATH_INFO") or ""
        if path.startswith("/internal/") and not values.get("{dtc.route}e", "").startswith(
            "/internal/"
        ):
            values["{dtc.route}e"] = "/internal/*"
        elif "{dtc.route}e" not in values:
            values["{dtc.route}e"] = "/static/*" if path.startswith("/static/") else "-"
        if "{dtc.authenticated}e" not in values:
            cookies = environ.get("HTTP_COOKIE") or ""
            has_session = any(
                part.strip().startswith(SESSION_COOKIE_PREFIX) for part in cookies.split(";")
            )
            values["{dtc.authenticated}e"] = "true" if has_session else "false"

    @staticmethod
    def _replace_path(values: dict) -> None:  # type: ignore[type-arg]
        """Write the route label wherever gunicorn would write the concrete path."""

        route = values["{dtc.route}e"]
        values["U"] = route
        if "r" in values:
            values["r"] = f"{values.get('m', '-')} {route} {values.get('H', '-')}"
        for key in PATH_ENVIRON_ATOMS:
            if key in values:
                values[key] = route

    def atoms(self, resp, req, environ, request_time):  # type: ignore[no-untyped-def]
        values = super().atoms(resp, req, environ, request_time)
        self._label_unrouted(values, environ)
        self._replace_path(values)
        if not is_token_bearing_path(environ.get("PATH_INFO")):
            return values
        return {
            key: redact_token_path(value) if isinstance(value, str) else value
            for key, value in values.items()
        }
