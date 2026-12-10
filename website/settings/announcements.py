"""Typed bootstrap values. Destinations and bot credentials never enter database rows."""

import json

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
    """Dapier endpoint, token, agent and connection ids for event livestreams."""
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
    return (
        url,
        token,
        environment.get("EVENT_LIVESTREAM_DAPIER_AGENT", "dtc-website-livestream"),
        environment.get("EVENT_LIVESTREAM_YOUTUBE_CONNECTION", "youtube-dtc-livestream"),
        environment.get("EVENT_LIVESTREAM_ZOOM_CONNECTION", "zoom-api"),
    )
