"""One Slack post in DTC #announcements when the prepared broadcast goes live.

The host still starts and ends the stream in Zoom and YouTube; this module
only watches.  From ten minutes before the scheduled start until the event
ends, each per-minute tick reads the exact prepared broadcast through
Dapier's ``check`` op.  The first time YouTube reports it ``live`` with an
active public feed, the row claims one announcement (committed before the
post) and delivers it through Dapier's ``slack`` connection, the Au-Tomator
bot.  Nothing here writes to YouTube or Zoom, and a broadcast that finished
unseen is never announced late.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.mail_context import site_url
from event_registrants.registrant_mail import event_page_url
from events.lifecycle import is_published

from . import dapier, slack
from .dapier import DapierError
from .models import EventLivestream
from .services import Mode, _looks_like_test, event_ref

#: The host may start the stream this early; the broadcast is live then too.
OBSERVE_EARLY = timedelta(minutes=10)
DEFAULT_DURATION = timedelta(hours=1)
#: Rows whose start is further back are never picked up again.
MAX_WINDOW = timedelta(hours=6)
MAX_ATTEMPTS = 3
#: Posts one tick may start; a later tick claims the rest.
MAX_POSTS_PER_TICK = 5
RETRY_EVERY = timedelta(minutes=1)

CLAIMED = frozenset({"sending", "ambiguous"})
TERMINAL = frozenset({"sent", "skipped", "expired", "failed"})
#: YouTube lifecycle words that mean the broadcast is over.
FINISHED = frozenset({"complete", "revoked"})

DEFAULT_TIMEZONE = "Europe/Berlin"
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_TAG = re.compile(r"<[^>]+>")
_MARKUP = re.compile(r"[*_`~#>|]+")
_SENTENCE = re.compile(r"(.+?[.!?])(?:\s|$)")
_SUMMARY_LIMIT = 200
#: Slack's ``chat.postMessage`` limit.
TEXT_LIMIT = 40000

_FIELDS = (
    "live_observed_at",
    "announcement_broadcast_id",
    "announcement_state",
    "announcement_claimed_at",
    "announcement_attempts",
    "announcement_next_attempt_at",
    "announcement_sent_at",
    "announcement_receipt",
    "announcement_error",
)

logger = logging.getLogger(__name__)


def enabled() -> bool:
    """Whether the live-start announcement runs here at all.

    It needs the production environment and a site whose own URL is the
    public one. Development is a production-shaped deployment that reports
    ``ENVIRONMENT=production`` too; today it is inert because it has no
    livestream Dapier connection, the boundary the T-60 preparation and the
    T-10 notice already rely on. Do not give it the live connection without
    checking its site URL, or switch this off there.
    """

    return (
        getattr(settings, "ENVIRONMENT", "") == "production"
        and bool(getattr(settings, "EVENT_LIVESTREAM_ANNOUNCE_ENABLED", False))
        and slack.configured()
        and site_url() == str(getattr(settings, "EVENT_LIVESTREAM_ANNOUNCE_SITE_URL", ""))
    )


def observe_until(event: Any) -> datetime:
    """The announcement window ends with the event; nothing is posted after it."""

    end = getattr(event, "end_datetime", None)
    return end or event.start_datetime + DEFAULT_DURATION


def watch_url_for(broadcast_id: str) -> str:
    return f"https://www.youtube.com/watch?v={broadcast_id}"


def eligibility(row: EventLivestream, event: Any) -> tuple[bool, str]:
    """Why this row may (``eligible``) or may not get a live-start announcement."""

    if row.mode != Mode.AUTO:
        return False, "mode"
    if row.privacy != EventLivestream.Privacy.PUBLIC:
        return False, "non-public"
    if not is_published(event):
        return False, "not-published"
    if not row.broadcast_id or row.prepared_for_start != event.start_datetime:
        return False, "not-prepared"
    if row.watch_url != watch_url_for(row.broadcast_id):
        return False, "foreign-link"
    if _looks_like_test(event):
        return False, "test-event"
    series = getattr(event, "event_series", None)
    try:
        if series is not None and bool(getattr(series, "is_hidden", False)):
            return False, "hidden-series"
    except Exception:
        return False, "hidden-series"
    return True, "eligible"


def is_live(observation: dict[str, Any]) -> bool:
    """YouTube's own live signal: the broadcast is live and the feed is active."""

    return (
        observation.get("life_cycle_status") == "live"
        and observation.get("stream_status") == "active"
        and observation.get("health_status") != "noData"
    )


def exact_broadcast(row: EventLivestream, observation: dict[str, Any]) -> str:
    """``""`` when the observation is the row's own public broadcast, else why not."""

    watch = observation.get("watch_url")
    if not isinstance(watch, str) or watch != row.watch_url:
        return "other-broadcast"
    privacy = observation.get("privacy")
    if privacy != "public":
        return "not-public"
    return ""


def _parse_moment(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _escape(text: str) -> str:
    """Slack mrkdwn: an ampersand or an angle bracket in copy must not become markup."""

    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _plain(text: str) -> str:
    text = _LINK.sub(r"\1", str(text or ""))
    text = _TAG.sub(" ", text)
    text = _MARKUP.sub(" ", text)
    return " ".join(text.split())


def summary(text: str, *, limit: int = _SUMMARY_LIMIT) -> str:
    """The first sentence of a description, or its opening words; never markup."""

    text = _plain(text)
    if not text:
        return ""
    match = _SENTENCE.match(text)
    if match and len(match.group(1)) <= limit:
        return match.group(1)
    cut = text[:limit]
    if len(text) > limit and " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:")


def _zone(event: Any) -> ZoneInfo:
    try:
        return ZoneInfo(str(getattr(event, "timezone", "") or DEFAULT_TIMEZONE))
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo(DEFAULT_TIMEZONE)


def speaker_names(event: Any) -> list[str]:
    """The event's speakers in page order; the ``host`` role is not a speaker."""

    names: list[str] = []
    links = (
        event.event_host_links.exclude(role="host")
        .select_related("host")
        .order_by("position", "id")
    )
    for link in links:
        name = str(getattr(link.host, "name", "") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def announcement_text(event: Any, watch_url: str) -> str:
    """The live-start post: the SOP template, then the prepared watch link.

    Follows ``sop.events.announce-event-in-slack-in-announcements`` and
    ``template.community.slack.announce-event-in-slack-in-announcements-template``:
    one block per line of the template with a blank line between blocks, the
    date and 24-hour time in the event's own zone.  A block whose placeholder
    has no value (no speaker, no description) is left out rather than sent
    unresolved.
    """

    local = event.start_datetime.astimezone(_zone(event))
    blocks = [f'Join us for the "{_escape(event.title)}" Event!']
    speakers = speaker_names(event)
    if speakers:
        blocks.append(f"Speaker: {_escape(' & '.join(speakers))}")
    blocks.append(f"Date: {_escape(f'{local:%A}, {local:%B} {local.day}, {local.year}')}")
    blocks.append(f"Time: {_escape(f'{local:%H:%M} {local:%Z}')}")
    focus = summary(event.description)
    html = getattr(event, "description_html", "")
    if not focus and html:
        focus = summary(html)
    if focus:
        blocks.append(f"This event focuses on {_escape(focus)}")
    blocks.append(f"Register here: {event_page_url(event)}")
    blocks.append(f"Watch live: {watch_url}")
    return "\n\n".join(blocks)[:TEXT_LIMIT]


# --- row state ------------------------------------------------------------


def _lock(pk: Any) -> EventLivestream | None:
    return (
        EventLivestream.objects.select_for_update(skip_locked=True)
        .select_related("event")
        .filter(pk=pk)
        .first()
    )


def _snapshot(row: EventLivestream) -> tuple[Any, ...]:
    return tuple(getattr(row, name) for name in _FIELDS)


def channel() -> str:
    """The one channel a live-start post may ever go to."""

    return str(getattr(settings, "EVENT_LIVESTREAM_ANNOUNCE_CHANNEL", "C01BQC114P2"))


def _delivery(row: EventLivestream) -> dict[str, str]:
    """What a post sends and where a read-back starts: fixed at the claim."""

    claimed = row.announcement_claimed_at or timezone.now()
    return {
        "channel": channel(),
        "text": announcement_text(row.event, row.watch_url),
        "oldest": str(claimed.timestamp() - 5),
    }


def _alert(row: EventLivestream, now: datetime) -> None:
    """Page the ops mailbox once per event and day; never raises."""

    try:
        from accounts.services.newsletter_sync_health import send_ops_alert

        send_ops_alert(
            "livestream_announcement_failed",
            {"failed": 1},
            period=f"announce-{row.event_id}-{now.strftime('%Y%m%d')}",
        )
    except Exception:  # an alert problem must never break the tick
        logger.exception("livestream_announcement_alert_failed")


def _finish(row: EventLivestream, now: datetime, state: str, reason: str) -> None:
    row.announcement_state = state
    row.announcement_error = reason[:64]
    row.announcement_next_attempt_at = None
    detail = {"event_ref": event_ref(row.event), "state": state, "reason": reason}
    if state == "failed":
        logger.error("livestream_announcement_failed", extra=detail)
        _alert(row, now)
    else:
        logger.info("livestream_announcement_closed", extra=detail)


def _claim(row: EventLivestream, now: datetime) -> None:
    row.announcement_state = "sending"
    row.announcement_broadcast_id = row.broadcast_id
    row.announcement_claimed_at = now
    row.announcement_attempts = 1  # No read-back, and so no retry, until this post had its minute.
    row.announcement_next_attempt_at = now + RETRY_EVERY
    row.announcement_error = ""


def _log_observed(row: EventLivestream, observation: dict[str, Any], now: datetime) -> None:
    """How long after YouTube's own start the tick first saw the broadcast live."""

    started = _parse_moment(observation.get("actual_start_time"))
    logger.info(
        "livestream_announcement_live_observed",
        extra={
            "event_ref": event_ref(row.event),
            "delay_seconds": int((now - started).total_seconds()) if started else None,
        },
    )


def _mark_sent(row: EventLivestream, channel: str, ts: str, now: datetime) -> None:
    row.announcement_state = "sent"
    row.announcement_receipt = f"{channel}:{ts}"[:64]
    row.announcement_sent_at = now
    row.announcement_error = ""
    row.announcement_next_attempt_at = None
    started = row.live_observed_at or row.announcement_claimed_at or now
    logger.info(
        "livestream_announcement_sent",
        extra={
            "event_ref": event_ref(row.event),
            "attempts": row.announcement_attempts,
            "lag_seconds": int((now - started).total_seconds()),
        },
    )


def _record_failure(row: EventLivestream, error: slack.SlackError, now: datetime) -> None:
    """A rejection ends the claim; an answer that never came is read back first."""

    row.announcement_error = error.code
    if error.permanent:
        _finish(row, now, "failed", error.code)
        return
    row.announcement_state = "ambiguous"
    wait = timedelta(seconds=error.retry_after) if error.retry_after else RETRY_EVERY
    row.announcement_next_attempt_at = now + wait


def _bot(token: str) -> slack.Bot:
    bot = slack.bot_identity(token)
    workspace = str(getattr(settings, "SLACK_WORKSPACE_ID", "") or "")
    if workspace and bot.team_id != workspace:
        raise slack.SlackError("unexpected_workspace")
    return bot


def post_claimed(pk: Any, now: datetime, token: str = "", bot: slack.Bot | None = None) -> str:
    """One posting attempt for a committed claim; returns the state it left.

    The first attempt reuses the token and identity the claim checked; a
    retry after a read-back mints its own.
    """

    with transaction.atomic():
        row = _lock(pk)
        if row is None or row.announcement_state not in CLAIMED:
            return row.announcement_state if row is not None else ""
        delivery = _delivery(row)
    try:
        if not bot:
            _bot(token or slack.bot_token())
        ts = slack.post(token, delivery["channel"], delivery["text"])
    except slack.SlackError as error:
        with transaction.atomic():
            current = _lock(pk)
            if current is not None and current.announcement_state in CLAIMED:
                _record_failure(current, error, now)
                current.save()
        return error.code
    with transaction.atomic():
        current = _lock(pk)
        if current is not None and current.announcement_state in CLAIMED:
            _mark_sent(current, delivery["channel"], ts, now)
            current.save()
    return "sent"


def _resolve(row: EventLivestream, now: datetime) -> None:
    """A claimed row without a receipt: read the channel before trying again."""

    if row.announcement_next_attempt_at and now < row.announcement_next_attempt_at:
        return
    delivery = _delivery(row)
    try:
        token = slack.bot_token()
        bot = _bot(token)
        verdict, ts = slack.find_receipt(
            token,
            delivery["channel"],
            delivery["text"],
            user_id=bot.user_id,
            oldest=delivery["oldest"],
        )
    except slack.SlackError as error:
        _record_failure(row, error, now)
        return
    if verdict == slack.FOUND:
        _mark_sent(row, delivery["channel"], ts, now)
        return
    if verdict == slack.UNKNOWN:
        # Incomplete evidence: look again next tick, post nothing.
        row.announcement_next_attempt_at = now + RETRY_EVERY
        return
    if row.announcement_attempts >= MAX_ATTEMPTS:
        # The last attempt had its read-back and left nothing behind.
        _finish(row, now, "failed", "receipt_unconfirmed")
        return
    # Nothing of ours since the claim, so another attempt cannot duplicate.
    row.announcement_attempts += 1
    row.announcement_next_attempt_at = now + RETRY_EVERY
    transaction.on_commit(lambda: post_claimed(row.pk, now, token, bot))


def _access_blocked(row: EventLivestream, now: datetime, error: slack.SlackError) -> None:
    """Slack access is missing: the row keeps watching and ops hears once a day."""

    row.announcement_error = f"access_{error.code}"[:64]
    row.announcement_next_attempt_at = now + RETRY_EVERY
    logger.warning(
        "livestream_announcement_access_missing",
        extra={"event_ref": event_ref(row.event), "code": error.code},
    )
    try:
        from accounts.services.newsletter_sync_health import send_ops_alert

        send_ops_alert(
            "livestream_announcement_access_missing",
            {"blocked": 1},
            period=f"announce-access-{now.strftime('%Y%m%d')}",
        )
    except Exception:  # an alert problem must never break the tick
        logger.exception("livestream_announcement_alert_failed")


def advance(row: EventLivestream, now: datetime, *, budget: list[int]) -> None:
    """Move one row's announcement as far as this tick allows; persist each step."""

    event = row.event
    if row.announcement_state in TERMINAL:
        return
    before = _snapshot(row)
    try:
        allowed, reason = eligibility(row, event)
        if not allowed:
            _finish(row, now, "failed" if row.announcement_state in CLAIMED else "skipped", reason)
            return
        if now >= observe_until(event):
            claimed = row.announcement_state in CLAIMED
            _finish(
                row, now, "failed" if claimed else "expired", "window_closed" if claimed else ""
            )
            return
        if row.announcement_state in CLAIMED:
            _resolve(row, now)
            return
        if row.announcement_next_attempt_at and now < row.announcement_next_attempt_at:
            return
        try:
            observation = dapier.call(
                "check", {"broadcast_id": row.broadcast_id, "stream_id": row.stream_id}
            )
        except DapierError as error:
            if error.retryable:
                row.announcement_next_attempt_at = now + RETRY_EVERY
                row.announcement_error = f"check_{error.code}"[:64]
            else:
                _finish(row, now, "skipped", error.code)
            return
        row.announcement_next_attempt_at = None
        row.announcement_error = ""
        reason = exact_broadcast(row, observation)
        if reason:
            _finish(row, now, "skipped", reason)
            return
        if observation.get("life_cycle_status") in FINISHED:
            # Never seen live: a late post would announce an event that is over.
            _finish(row, now, "skipped", "completed_unseen")
            return
        if not is_live(observation):
            return
        if not row.live_observed_at:
            # The row's own ``live_at`` is left alone: the T-10 notice
            # reconcile reads it as its stop signal.
            row.live_observed_at = now
            _log_observed(row, observation, now)
        if budget[0] >= MAX_POSTS_PER_TICK:
            return
        # Access is checked before anything is claimed, so a missing grant or
        # a rotated Slack app never burns the row: it keeps watching.
        try:
            token = slack.bot_token()
            bot = _bot(token)
        except slack.SlackError as error:
            if error.permanent:
                _access_blocked(row, now, error)
            else:
                row.announcement_error = error.code
                row.announcement_next_attempt_at = now + RETRY_EVERY
            return
        budget[0] += 1
        _claim(row, now)
        # The claim commits first; the post runs only once it is durable.
        transaction.on_commit(lambda: post_claimed(row.pk, now, token, bot))
    finally:
        if _snapshot(row) != before:
            row.save()


def due_rows(now: datetime, *, using: str | None = None):
    """Rows the tick must look at: claimed ones, and observable prepared ones."""

    rows = EventLivestream.objects.select_related("event")
    if using is not None:
        rows = rows.using(using)
    return (
        rows.filter(
            Q(announcement_state__in=CLAIMED)
            | Q(
                announcement_state="",
                mode=Mode.AUTO,
                privacy=EventLivestream.Privacy.PUBLIC,
                event__start_datetime__lte=now + OBSERVE_EARLY,
                event__start_datetime__gt=now - MAX_WINDOW,
            )
        )
        .exclude(broadcast_id="")
        .exclude(announcement_next_attempt_at__gt=now)
        .order_by("event__start_datetime", "pk")
    )


def reconcile_due(now: datetime | None = None) -> dict[str, int]:
    """Watch every due row under its own lock; each post follows its claim's commit."""

    now = now or timezone.now()
    if not enabled():
        return {"disabled": 1}
    from .services import _precheck_db

    pks = list(due_rows(now, using=_precheck_db()).values_list("pk", flat=True)[:100])
    budget = [0]
    counts = {"rows": 0, "claimed": 0}
    for pk in pks:
        with transaction.atomic():
            row = _lock(pk)
            if row is None:
                continue
            advance(row, now, budget=budget)
            counts["rows"] += 1
            # A new claim here includes the ones that already posted or parked
            # for read-back right after their commit, before the loop moved on.
            counts["claimed"] += row.announcement_state in CLAIMED
    if pks:
        logger.info("livestream_announcements_tick", extra=counts)
    return counts


def status(row: EventLivestream) -> dict[str, Any]:
    """The announcement part of a row, for the read-only inventory."""

    event = row.event
    allowed, reason = eligibility(row, event)
    return {
        "eligible": allowed,
        "reason": reason,
        "state": row.announcement_state or None,
        "broadcast_id": row.broadcast_id or None,
        "live_at": row.live_at.isoformat() if row.live_at else None,
        "observed_at": row.live_observed_at.isoformat() if row.live_observed_at else None,
        "claimed_at": row.announcement_claimed_at.isoformat()
        if row.announcement_claimed_at
        else None,
        "attempts": row.announcement_attempts,
        "next_attempt_at": (
            row.announcement_next_attempt_at.isoformat()
            if row.announcement_next_attempt_at
            else None
        ),
        "sent_at": row.announcement_sent_at.isoformat() if row.announcement_sent_at else None,
        "receipt": row.announcement_receipt or None,
        "error": row.announcement_error or None,
        "window": [event.start_datetime.isoformat(), observe_until(event).isoformat()],
    }
