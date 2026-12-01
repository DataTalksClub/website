"""Destinations and durable delivery bookkeeping for one course announcement."""

import hashlib
import json
from typing import TypedDict
from urllib.parse import urlsplit

import requests
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from django.db import transaction

from course_management.relay_campaigns import RelayCampaignError
from courses.models import Announcement, AnnouncementAssignment, AnnouncementDelivery
from courses.services.launch_context import preview
from courses.services.launch_status import eligible_count
from courses.services.launch_transport import post_telegram, submit_email, transport_mode
from courses.services.launch_validation import LaunchError, serialize_rows, text


class Destinations(TypedDict):
    slack: str
    telegram_key: str
    telegram: str


def image_url(value):
    value = text(value, "image URL", limit=2000, blank=True).strip()
    if not value:
        return ""
    try:
        URLValidator(schemes=["https"])(value)
        parts = urlsplit(value)
        if parts.username or parts.password or parts.fragment:
            raise ValidationError("Invalid image URL")
    except (ValidationError, ValueError) as error:
        raise LaunchError(
            "Use a public HTTPS image URL without credentials or a fragment."
        ) from error
    return value


def destinations(row) -> Destinations:
    assignment = AnnouncementAssignment.objects.filter(course_id=row.cohort.course_id).first()
    slack = assignment.slack_channel_id if assignment else ""
    telegram_key = assignment.telegram_destination_key if assignment else ""
    telegram = settings.COURSE_TELEGRAM_DESTINATIONS.get(telegram_key, "") if telegram_key else ""
    return {"slack": slack, "telegram_key": telegram_key, "telegram": telegram}


def destination_fingerprint(targets):
    routing = {
        **targets,
        "mode": transport_mode(),
        "slack_api": settings.COURSE_SLACK_DAPIER_URL,
        "slack_connection": settings.COURSE_SLACK_DAPIER_CONNECTION,
    }
    return hashlib.sha256(json.dumps(routing, sort_keys=True).encode()).hexdigest()


def preview_destinations(row, targets):
    return {
        "email": {"cohort_id": str(row.cohort_id), "eligible_count": eligible_count(row)},
        "slack": targets["slack"] or None,
        "telegram": targets["telegram_key"] or None,
    }


def validate_destinations(row, targets, *, ready=False):
    if not targets["slack"]:
        raise LaunchError("Configure the course's DTC Slack channel before approval.")
    if targets["telegram_key"]:
        message = social_text(row)
        limit = 1024 if row.image_url else 4096
        if len(message.encode("utf-16-le")) // 2 > limit:
            raise LaunchError(f"Telegram copy must fit within {limit} characters.")
        if (
            ready
            and transport_mode() == "live"
            and not (targets["telegram"] and settings.COURSE_TELEGRAM_BOT_TOKEN)
        ):
            raise LaunchError("Configure the Telegram bot and destination before sending.")
    if ready and transport_mode() == "live" and not settings.COURSE_SLACK_DAPIER_TOKEN:
        raise LaunchError("Configure the Dapier Slack connection before sending.")


def social_text(row):
    content = preview(row)
    return f"{content['subject']}\n\n{content['body']}"


def dispatch_fanout(row, targets):
    callbacks = [
        ("email", lambda delivery: deliver_email(row)),
        ("slack", lambda delivery: deliver_slack(row, delivery, targets["slack"])),
    ]
    if targets["telegram_key"]:
        callbacks.append(
            ("telegram", lambda delivery: deliver_telegram(row, delivery, targets["telegram"]))
        )
    states = [deliver_once(row, channel, callback) for channel, callback in callbacks]
    if "ambiguous" in states or "blocked" in states:
        # Some channels may have accepted the copy. Freeze this announcement for inspection.
        return "ambiguous"
    return "submitted"


def deliver_once(row, channel, callback):
    with transaction.atomic():
        serialize_rows(Announcement.objects.filter(pk=row.pk))
        delivery, _ = AnnouncementDelivery.objects.get_or_create(
            announcement=row, recipient_key=channel
        )
        if delivery.state != "pending":
            return delivery.state
        delivery.state = "ambiguous"
        delivery.save(update_fields=["state"])
    try:
        if channel == "email" or transport_mode() == "live":
            delivery.state = callback(delivery)
        else:
            delivery.state = "simulated"
    except (RelayCampaignError, requests.RequestException, ValueError):
        return "ambiguous"
    delivery.save(update_fields=["state", "external_id"])
    return delivery.state


def deliver_email(row):
    submitted = submit_email(row)
    if transport_mode() == "simulation":
        return "simulated"
    return "submitted" if submitted else "no_audience"


def deliver_slack(row, delivery, channel):
    message = social_text(row)
    if row.image_url:
        message = f"{message}\n\n<{row.image_url}>"
    response = requests.post(
        f"{settings.COURSE_SLACK_DAPIER_URL}/api/agent/slack/post",
        headers={"Authorization": f"Bearer {settings.COURSE_SLACK_DAPIER_TOKEN}"},
        json={
            "connection_id": settings.COURSE_SLACK_DAPIER_CONNECTION,
            "channel": channel,
            "text": message,
            "unfurl_links": False,
            "unfurl_media": bool(row.image_url),
        },
        timeout=30,
        allow_redirects=False,
    )
    if response.status_code != 200:
        return "ambiguous"
    result = response.json()
    if not isinstance(result, dict):
        return "ambiguous"
    ts = result.get("ts")
    if (
        result.get("ok") is not True
        or result.get("channel") != channel
        or not isinstance(ts, str)
        or not ts
    ):
        return "ambiguous"
    delivery.external_id = ts
    return "submitted"


def deliver_telegram(row, delivery, chat_id):
    return post_telegram(
        settings.COURSE_TELEGRAM_BOT_TOKEN,
        chat_id,
        social_text(row),
        delivery,
        image_url=row.image_url,
    )
