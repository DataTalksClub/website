"""One Slack post in DTC #announcements shortly before a prepared event starts.

The host still starts and ends the stream in Zoom and YouTube; this module
only announces.  From ``ANNOUNCE_LEAD`` before the scheduled start, each
per-minute tick reads the exact prepared broadcast through Dapier's ``check``
op (it must still be the row's own public broadcast and not be over), then
the row claims one announcement (committed before the post) and delivers it
through Dapier's ``slack`` connection, the Au-Tomator bot.  The post does not
wait for YouTube to report the broadcast live.  A row that could not be
claimed in time is still announced up to ``LATE_GRACE`` after the start and
expires after that.  Nothing here writes to YouTube or Zoom.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from core.mail_context import site_url
from events.lifecycle import is_published

from . import dapier, slack
from .dapier import DapierError
from .models import EventLivestream
from .services import Mode, _looks_like_test, event_ref

#: The post goes out this long before the scheduled start.
ANNOUNCE_LEAD = timedelta(minutes=5)
#: A row not claimed by the start is still announced this long after it.
LATE_GRACE = timedelta(minutes=5)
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

_FIELDS = (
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
    """Whether the pre-start announcement runs here at all.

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
    """A claimed post is resolved until the event ends; nothing is posted after it."""

    end = getattr(event, "end_datetime", None)
    return end or event.start_datetime + DEFAULT_DURATION


def watch_url_for(broadcast_id: str) -> str:
    return f"https://www.youtube.com/watch?v={broadcast_id}"


def eligibility(row: EventLivestream, event: Any) -> tuple[bool, str]:
    """Why this row may (``eligible``) or may not get a pre-start announcement."""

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


def exact_broadcast(row: EventLivestream, observation: dict[str, Any]) -> str:
    """``""`` when the observation is the row's own public broadcast, else why not."""

    watch = observation.get("watch_url")
    if not isinstance(watch, str) or watch != row.watch_url:
        return "other-broadcast"
    privacy = observation.get("privacy")
    if privacy != "public":
        return "not-public"
    return ""


def _escape(text: str) -> str:
    """Slack mrkdwn: an ampersand or an angle bracket in copy must not become markup."""

    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def headline(start: datetime, claimed_at: datetime) -> str:
    """How soon the event starts, counted from the claim so it never changes."""

    seconds = (start - claimed_at).total_seconds()
    if seconds <= 0:
        return "Starting now on our YouTube channel!"
    lead = int(ANNOUNCE_LEAD.total_seconds() // 60)
    minutes = min(lead, max(1, math.ceil(seconds / 60)))
    unit = "minute" if minutes == 1 else "minutes"
    return f"Starting in {minutes} {unit} on our YouTube channel!"


def announcement_text(event: Any, watch_url: str, claimed_at: datetime) -> str:
    """The pre-start post: headline, event title, the prepared watch link.

    The headline depends only on the claim time, so the first post, a retry
    and every read-back compare the same text.
    """

    return "\n\n".join(
        [
            headline(event.start_datetime, claimed_at),
            _escape(event.title),
            f"Link: {watch_url}",
        ]
    )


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
    """The one channel a pre-start post may ever go to."""

    return str(getattr(settings, "EVENT_LIVESTREAM_ANNOUNCE_CHANNEL", "C01BQC114P2"))


def _delivery(row: EventLivestream) -> dict[str, str]:
    """What a post sends and where a read-back starts: fixed at the claim."""

    claimed = row.announcement_claimed_at or timezone.now()
    return {
        "channel": channel(),
        "text": announcement_text(row.event, row.watch_url, claimed),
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


def _mark_sent(row: EventLivestream, channel: str, ts: str, now: datetime) -> None:
    row.announcement_state = "sent"
    row.announcement_receipt = f"{channel}:{ts}"[:64]
    row.announcement_sent_at = now
    row.announcement_error = ""
    row.announcement_next_attempt_at = None
    claimed = row.announcement_claimed_at or now
    logger.info(
        "livestream_announcement_sent",
        extra={
            "event_ref": event_ref(row.event),
            "attempts": row.announcement_attempts,
            "lag_seconds": int((now - claimed).total_seconds()),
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
    """Slack access is missing: the row stays unclaimed and ops hears once a day."""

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
        start = event.start_datetime
        if now < start - ANNOUNCE_LEAD:
            return
        if now > start + LATE_GRACE:
            # Too late to say "about to start": nothing is posted any more.
            _finish(row, now, "expired", "")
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
            # The broadcast is already over: there is nothing left to announce.
            _finish(row, now, "skipped", "broadcast_finished")
            return
        if budget[0] >= MAX_POSTS_PER_TICK:
            return
        # Access is checked before anything is claimed, so a missing grant or
        # a rotated Slack app never burns the row: it keeps trying until the grace ends.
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
    """Rows the tick must look at: claimed ones, and prepared ones about to start."""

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
                event__start_datetime__lte=now + ANNOUNCE_LEAD,
                event__start_datetime__gt=now - MAX_WINDOW,
            )
        )
        .exclude(broadcast_id="")
        .exclude(announcement_next_attempt_at__gt=now)
        .order_by("event__start_datetime", "pk")
    )


def reconcile_due(now: datetime | None = None) -> dict[str, int]:
    """Advance every due row under its own lock; each post follows its claim's commit."""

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
        # When an unclaimed row may be claimed: from the lead to the late grace.
        "window": [
            (event.start_datetime - ANNOUNCE_LEAD).isoformat(),
            (event.start_datetime + LATE_GRACE).isoformat(),
        ],
    }
