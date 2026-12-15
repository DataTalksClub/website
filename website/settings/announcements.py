"""Typed bootstrap values. Destinations and bot credentials never enter database rows."""

import json
import re

from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.validators import URLValidator

from core.bootstrap import parse_bool, parse_secret


def announcement_configuration(environment):
    enabled = parse_bool(
        "COURSE_ANNOUNCEMENTS_ENABLED",
        environment.get("COURSE_ANNOUNCEMENTS_ENABLED"),
        default=False,
    )
    raw_token = environment.get("COURSE_TELEGRAM_BOT_TOKEN", "")
    token = ""
    if raw_token:
        token = parse_secret("COURSE_TELEGRAM_BOT_TOKEN", raw_token, minimum_length=20)
    try:
        destinations = json.loads(environment.get("COURSE_TELEGRAM_DESTINATIONS", "{}"))
    except ValueError as error:
        raise ImproperlyConfigured("COURSE_TELEGRAM_DESTINATIONS must be a JSON object") from error
    if not isinstance(destinations, dict):
        raise ImproperlyConfigured("COURSE_TELEGRAM_DESTINATIONS must be a JSON object")
    for key, value in destinations.items():
        if not isinstance(key, str) or not isinstance(value, str) or not value:
            raise ImproperlyConfigured(
                "Telegram destination references must map to nonempty strings"
            )
    slack_url = environment.get("COURSE_SLACK_DAPIER_URL", "").rstrip("/")
    slack_token = environment.get("COURSE_SLACK_DAPIER_TOKEN", "")
    if slack_token or slack_url:
        try:
            URLValidator(schemes=["https"])(slack_url)
        except ValidationError as error:
            raise ImproperlyConfigured("COURSE_SLACK_DAPIER_URL must be an HTTPS URL") from error
        slack_token = parse_secret("COURSE_SLACK_DAPIER_TOKEN", slack_token, minimum_length=20)
    connection = environment.get("COURSE_SLACK_DAPIER_CONNECTION", "slack")
    return enabled, token, destinations, slack_url, slack_token, connection


def livestream_configuration(environment):
    """Dapier endpoint, token, agent and connection ids for event livestreams.

    Plus the reversible configuration for the DTC default and Academy playlist:

    * ``EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED`` (default True when Dapier is configured): when true,
      newly published eligible Zoom events auto-opt into ``auto`` livestream.
      Existing rows, in-person/custom, hidden-series, test-titled and
      already-started events are never touched.
    * ``EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID`` (default the live
      DataTalks.Club Academy playlist): empty disables playlist placement.
    * ``EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED`` (default True): kill
      switch for Academy playlist placement; False skips all playlist calls.
    """

    import re

    url = environment.get("EVENT_LIVESTREAM_DAPIER_URL", "").rstrip("/")
    token = environment.get("EVENT_LIVESTREAM_DAPIER_TOKEN", "")
    if token or url:
        try:
            URLValidator(schemes=["https"])(url)
        except ValidationError as error:
            raise ImproperlyConfigured(
                "EVENT_LIVESTREAM_DAPIER_URL must be an HTTPS URL"
            ) from error
        token = parse_secret("EVENT_LIVESTREAM_DAPIER_TOKEN", token, minimum_length=20)
    auto_default_enabled = parse_bool(
        "EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED",
        environment.get("EVENT_LIVESTREAM_AUTO_DEFAULT_ENABLED"),
        default=bool(url and token),
    )
    playlist_id = str(
        environment.get("EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID", "PLNKHbOi5Bd1c") or ""
    ).strip()
    if playlist_id and not re.fullmatch(r"[A-Za-z0-9_-]{10,64}", playlist_id):
        raise ImproperlyConfigured(
            "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ID must be a YouTube playlist id"
        )
    playlist_enabled = parse_bool(
        "EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED",
        environment.get("EVENT_LIVESTREAM_ACADEMY_PLAYLIST_ENABLED"),
        default=True,
    )
    return (
        url,
        token,
        environment.get("EVENT_LIVESTREAM_DAPIER_AGENT", "dtc-website-livestream"),
        environment.get("EVENT_LIVESTREAM_YOUTUBE_CONNECTION", "youtube-dtc-livestream"),
        environment.get("EVENT_LIVESTREAM_ZOOM_CONNECTION", "zoom-api"),
        auto_default_enabled,
        playlist_id,
        playlist_enabled,
    )


def livestream_announcement_configuration(environment):
    """The live-start announcement in DTC #announcements, delivered by Dapier's bot.

    It reuses the livestream Dapier URL, token and agent above and needs no
    secret of its own: the Slack bot token is minted per delivery and never
    stored.

    * ``EVENT_LIVESTREAM_ANNOUNCE_ENABLED`` (default True): kill switch; False
      observes no broadcast and posts nothing.
    * ``EVENT_LIVESTREAM_ANNOUNCE_CHANNEL`` (default DTC #announcements): the
      one channel a post may ever go to.
    * ``EVENT_LIVESTREAM_SLACK_CONNECTION`` (default ``slack``): the Dapier
      connection whose bot posts (the Au-Tomator app).
    * ``EVENT_LIVESTREAM_ANNOUNCE_SITE_URL`` (default ``https://datatalks.club``):
      the one site that may post. Development is a production-shaped deployment
      that also reports ``ENVIRONMENT=production``, so the public origin is
      what tells the real site from it.
    """

    channel = str(environment.get("EVENT_LIVESTREAM_ANNOUNCE_CHANNEL", "C01BQC114P2") or "").strip()
    if not re.fullmatch(r"C[A-Z0-9]{2,32}", channel):
        raise ImproperlyConfigured("EVENT_LIVESTREAM_ANNOUNCE_CHANNEL must be a Slack channel id")
    connection = str(environment.get("EVENT_LIVESTREAM_SLACK_CONNECTION", "slack") or "").strip()
    if not re.fullmatch(r"[a-z0-9_-]{1,128}", connection):
        raise ImproperlyConfigured("EVENT_LIVESTREAM_SLACK_CONNECTION must be a connection id")
    enabled = parse_bool(
        "EVENT_LIVESTREAM_ANNOUNCE_ENABLED",
        environment.get("EVENT_LIVESTREAM_ANNOUNCE_ENABLED"),
        default=True,
    )
    site = str(
        environment.get("EVENT_LIVESTREAM_ANNOUNCE_SITE_URL", "https://datatalks.club") or ""
    )
    try:
        URLValidator(schemes=["https"])(site)
    except ValidationError as error:
        raise ImproperlyConfigured(
            "EVENT_LIVESTREAM_ANNOUNCE_SITE_URL must be an HTTPS URL"
        ) from error
    return enabled, channel, connection, site.rstrip("/")
