"""Join codes: the third Slack access route (after a member vouch and LinkedIn evidence).

A join code is a short secret the owner shares for a while, for example on a
stream or in a course session. It admits many people, grants access (a partner
code only attributes a signup) and is only typed, so the website keeps a
SHA-256 digest of its normalized form and never stores or logs the code.

A valid code approves the account's request on the spot (``join_code_approval``)
with no sponsor and no profile step, and issues the same account-bound,
single-use 24-hour DTC invite as every other approval. ``max_joins`` caps the
people a code admits. Capacity is counted in seats:

* **reserved** when the approval issues its invite (``reserve_seat``, under the
  graph lock, against the seats still free);
* **released** when that invitation can no longer lead to a Slack join. An
  *unused* invitation releases its seat 24 hours after issue, when it expires.
  A *consumed* one (the person was redirected to Slack) holds its seat until
  the join is confirmed or the request is definitively invalidated -- a ban, a
  renewal, a decline, or the reconciliation recording the person as already in
  Slack. The Slack membership it started may still be reported at any later
  time, so no clock decides this; an abandoned redemption is a seat a capped
  code keeps until staff look at it;
* **deducted** only when the Slack membership is a fact (``confirm_code_join``,
  idempotent, called by the join ingest and the reconciliation). A join
  confirmed after the seat went back is still counted: the person is in Slack.

Whether a ``reserved`` seat is still held is derived from its invitation
(``live_seat_q``), so the hold ends exactly with the invite's own validity
and needs no timer.
"""

import hashlib
import re
from datetime import datetime

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import DTC_INVITE_LIFETIME, Application, SlackJoinCode, SlackJoinCodeUse

#: Any letters and digits, compared without case, spaces, hyphens or
#: underscores, so "dtc live 26" and "DTC-LIVE-26" are the same code.
_CODE = re.compile(r"[A-Z0-9]{6,32}\Z")
_SEPARATORS = str.maketrans("", "", " -_")
#: Domain separation: a join code digest can never collide with an invite or
#: evidence code hashed the same way. The code itself is a low-entropy secret
#: shown publicly on a stream, so an unkeyed digest with a fixed prefix is
#: proportionate; the meaningful barriers are the window, the seat cap, the
#: verified account and the per-identity rate limit.
_DIGEST_PREFIX = b"slack-join-code:v1\0"
MAX_LABEL_LENGTH = 120

RESERVED = SlackJoinCodeUse.State.RESERVED
JOINED = SlackJoinCodeUse.State.JOINED
RELEASED = SlackJoinCodeUse.State.RELEASED


class JoinCodeUnavailable(ValueError):
    """The code cannot be used; ``reason`` names why (never the code itself)."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


#: Applicant-facing wording per reason; a reason never reveals more than this.
MESSAGES = {
    "unknown": "That code isn't valid. Check it and try again.",
    "not_started": "This code isn't active yet. Try again during the event.",
    "expired": "This code has expired.",
    "revoked": "This code is no longer available.",
    "full": "This code has reached its limit of joins.",
}


def message(reason):
    return MESSAGES.get(reason, MESSAGES["unknown"])


def normalize_join_code(value):
    """The comparable form of a typed code, or ``""`` when it cannot be one."""
    if not isinstance(value, str):
        return ""
    code = value.translate(_SEPARATORS).upper()
    return code if _CODE.fullmatch(code) else ""


def join_code_digest(code):
    normalized = normalize_join_code(code)
    if not normalized:
        raise ValueError("A join code has 6 to 32 letters and digits.")
    return hashlib.sha256(_DIGEST_PREFIX + normalized.encode()).hexdigest()


def create_join_code(*, label, code, starts_at, expires_at, created_by, max_joins=None):
    """Store one join code; only its digest is kept. Raises ``ValueError`` for bad input.

    ``label`` describes the occasion (never repeat the code in it). Times are
    timezone-aware. ``max_joins`` is ``None`` (unlimited) or a positive
    integer. A code that exists already, even disabled or expired, cannot be
    created again: nothing resurrects an old code by retyping it.
    """
    label = _clean_label(label)
    digest = join_code_digest(code)
    _check_window(starts_at, expires_at)
    _check_max_joins(max_joins)
    if SlackJoinCode.objects.filter(digest=digest).exists():
        raise ValueError("This code already exists. Choose another one.")
    return SlackJoinCode.objects.create(
        label=label,
        digest=digest,
        starts_at=starts_at,
        expires_at=expires_at,
        max_joins=max_joins,
        created_by=created_by,
    )


def _clean_label(label):
    if not isinstance(label, str) or not label.strip():
        raise ValueError("Give the code a label.")
    label = label.strip()
    if len(label) > MAX_LABEL_LENGTH:
        raise ValueError(f"Use at most {MAX_LABEL_LENGTH} characters for the label.")
    return label


def _check_window(starts_at, expires_at):
    for value in (starts_at, expires_at):
        if not isinstance(value, datetime) or timezone.is_naive(value):
            raise ValueError("Start and end times must be timezone-aware.")
    if expires_at <= starts_at:
        raise ValueError("The end time must be after the start time.")


def _check_max_joins(max_joins):
    if max_joins is None:
        return
    if isinstance(max_joins, bool) or not isinstance(max_joins, int) or max_joins < 1:
        raise ValueError("The join limit must be a positive whole number, or empty for unlimited.")


def usable_join_code(code, *, now=None):
    """The enabled code inside its window, or ``JoinCodeUnavailable`` with the reason."""
    row = SlackJoinCode.objects.filter(digest=join_code_digest(code)).first()
    if row is None:
        raise JoinCodeUnavailable("unknown")
    require_usable(row, now=now)
    return row


def require_usable(code, *, now=None):
    if not code.enabled:
        raise JoinCodeUnavailable("revoked")
    current = now or timezone.now()
    if current < code.starts_at:
        raise JoinCodeUnavailable("not_started")
    if current >= code.expires_at:
        raise JoinCodeUnavailable("expired")


def live_seat_q(now, *, prefix="", code_ref):
    """``Q`` for seats still held: their invitation can still lead to a Slack join.

    ``prefix`` is the path from the queried model to a use (``"uses__"`` from a
    code) and ``code_ref`` the expression naming that code on the queried model
    (``F("code_id")`` on a use, ``F("pk")`` on a code). A seat is held by a
    request still approved *through this code* whose invitation is either
    unused and inside its own 24-hour validity, or already consumed: the Slack
    join a redemption started may be reported at any later time, so a consumed
    invitation is never released by a clock, only by the confirmed join, a
    ban, a renewal, a decline or the reconciliation ending the approval.
    """
    application = f"{prefix}application__"
    unused = Q(
        **{
            f"{application}redirect_consumed_at__isnull": True,
            f"{application}redirect_issued_at__gt": now - DTC_INVITE_LIFETIME,
        }
    ) & ~Q(**{f"{application}redirect_digest": ""})
    consumed = Q(**{f"{application}redirect_consumed_at__isnull": False})
    return (
        Q(**{f"{prefix}state": RESERVED})
        & Q(**{f"{application}state": Application.State.APPROVED})
        & Q(**{f"{application}approval_source": Application.JOIN_CODE})
        & Q(**{f"{application}join_code_id": code_ref})
        & (unused | consumed)
    )


def lapsed_uses(code, *, now=None):
    """``reserved`` seats of ``code`` that are no longer held."""
    current = now or timezone.now()
    live = SlackJoinCodeUse.objects.filter(code=code).filter(
        live_seat_q(current, code_ref=F("code_id"))
    )
    return SlackJoinCodeUse.objects.filter(code=code, state=RESERVED).exclude(
        pk__in=live.values("pk")
    )


def release_lapsed(code, *, now=None):
    """Book the lapsed seats of ``code`` as released; returns how many.

    A released seat is not lost: ``confirm_code_join`` still counts a Slack
    membership confirmed for it later, however late the report arrives.
    """
    return lapsed_uses(code, now=now).update(state=RELEASED, released_at=now or timezone.now())


def reserve_seat(code, application, *, now=None):
    """Hold one seat of ``code`` for ``application``.

    ``JoinCodeUnavailable("full")`` when no seat is free. The caller holds the
    graph lock and writes the approval and its invite in the same transaction,
    so a refused seat leaves nothing behind and two requests for the last seat
    resolve one after the other. The code is re-read under its own row lock and
    ``now`` is taken *after* that lock: every liveness and capacity decision is
    made against the state and the time the lock sees, so a release another
    request committed while this one waited is never counted stale.
    """
    code = SlackJoinCode.objects.select_for_update().get(pk=code.pk)
    current = now or timezone.now()
    require_usable(code, now=current)
    release_lapsed(code, now=current)
    own = SlackJoinCodeUse.objects.filter(code=code, application=application).first()
    if own is not None and own.state == JOINED:
        # A confirmed join is final: it is never turned back into a reservation,
        # and it is decided before capacity, so a full code cannot mask it.
        raise PermissionDenied("This account already joined Slack through this code.")
    uses = SlackJoinCodeUse.objects.filter(code=code)
    held = (
        uses.filter(live_seat_q(current, code_ref=F("code_id")))
        .exclude(application=application)
        .count()
    )
    taken = held + uses.filter(state=JOINED).count()
    if code.max_joins is not None and taken >= code.max_joins:
        raise JoinCodeUnavailable("full")
    _upsert_seat(code, application, current)
    return code


def _upsert_seat(code, application, current):
    """Create the application's seat, or bring a released one back as reserved.

    A ``joined`` seat never reaches here: ``reserve_seat`` refuses it first.
    """
    use = SlackJoinCodeUse.objects.filter(code=code, application=application).first()
    if use is None:
        SlackJoinCodeUse.objects.create(code=code, application=application, reserved_at=current)
        return
    use.state = RESERVED
    use.reserved_at = current
    use.released_at = None
    use.save(update_fields=["state", "reserved_at", "released_at"])


@transaction.atomic
def confirm_code_join(*, application):
    """Count ``application``'s confirmed Slack membership against its join code. Idempotent.

    Call once the membership is a fact (the join callback or the reconciliation
    recorded it). The request's seat becomes a join, which is the only moment a
    code is deducted; a seat already released (its invite had lapsed before the
    report arrived) is counted all the same, since the person is in Slack. A
    repeat call, or a request no join code approved, changes nothing and
    returns ``None``; otherwise the use row.
    """
    from . import services

    services._lock()
    if application.join_code_id is None:
        return None
    use = (
        SlackJoinCodeUse.objects.select_for_update()
        .filter(code_id=application.join_code_id, application=application)
        .exclude(state=JOINED)
        .first()
    )
    if use is None:
        return None
    use.state = JOINED
    use.joined_at = timezone.now()
    use.released_at = None
    use.save(update_fields=["state", "joined_at", "released_at"])
    return use


def with_counts():
    """``SlackJoinCode`` rows with ``joined_count``/``reserved_count`` annotated for a list page.

    A thin alias of ``SlackJoinCodeQuerySet.with_counts``, whose annotation is
    the one implementation (``models.py``).
    """
    return SlackJoinCode.objects.with_counts()
