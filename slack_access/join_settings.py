"""The ``slack_join_enforcement`` operational setting: observe (default) or enforce.

It is not a secret, so it lives in the core operational-setting registry and its
compare-and-swap writer, which records an audit event for every change.

The enforcement start is the first switch to ``enforce`` after the last
``observe``: only joins whose Slack ``event_time`` is at or after it can be
enforced. Saving ``enforce`` again keeps the original start, so a late-delivered
join made after it is still enforced; switching to ``observe`` clears it and the
next switch to ``enforce`` sets a new start. The start is kept in the
``MonitorState`` row ``join-enforcement`` (``baseline_at``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from core.audit import AuditWriteContext
from core.configuration import (
    InvalidOperationalSetting,
    OperationalSettingDefinition,
    register_operational_setting,
    set_operational_setting,
    validate_operational_setting_value,
)
from core.idempotency import JsonValue
from core.models import OperationalSetting

from . import enforcement, services
from .models import MonitorState

KEY = "slack_join_enforcement"
START_KEY = "join-enforcement"
OBSERVE = "observe"
ENFORCE = "enforce"
MODES = (OBSERVE, ENFORCE)


def _mode(value: JsonValue) -> JsonValue:
    if not isinstance(value, str) or value.strip().casefold() not in MODES:
        raise InvalidOperationalSetting("value must be observe or enforce")
    return value.strip().casefold()


DEFINITION = register_operational_setting(
    OperationalSettingDefinition(
        key=KEY,
        group="slack.joins",
        label="Slack join checks",
        description=(
            "observe records the intended action for each reported Slack join and takes "
            "none; enforce hands confirmed outside-flow joins made after the switch to "
            "enforcement."
        ),
        value_type=OperationalSetting.ValueType.STRING,
        default=OBSERVE,
        validation={"choices": list(MODES)},
        docs_reference="_docs/specs/slack-invite-approval.md",
        lifecycle="active",
        cache_policy="uncached",
        sensitivity="operational",
        validator=_mode,
    )
)


@dataclass(frozen=True)
class JoinMode:
    mode: str
    #: When enforcement started; ``None`` in observe mode.
    enforced_since: datetime | None
    revision: int


def current_mode() -> JoinMode:
    """The stored mode, failing safe to observe when the row is unreadable."""

    row = OperationalSetting.objects.filter(key=KEY).first()
    if row is None:
        return JoinMode(OBSERVE, None, 0)
    try:
        mode = validate_operational_setting_value(KEY, row.value)
    except InvalidOperationalSetting:
        return JoinMode(OBSERVE, None, row.revision)
    if row.value_type != DEFINITION.value_type or mode != ENFORCE:
        return JoinMode(OBSERVE, None, row.revision)
    start = MonitorState.objects.filter(key=START_KEY).values_list("baseline_at", flat=True).first()
    # A row written outside ``set_mode`` has no recorded start: use its write time.
    return JoinMode(ENFORCE, start or row.updated_at, row.revision)


def set_mode(mode: str, *, expected_revision: int, source: str, context: AuditWriteContext):
    """Compare-and-swap the mode; raises ``RevisionConflict`` when it moved."""

    if mode == ENFORCE and not enforcement.connected():
        raise enforcement.EnforcementNotConnected(enforcement.NOT_CONNECTED_MESSAGE)
    with transaction.atomic():
        services._lock()  # Serializes with join ingestion and other Slack decisions.
        state, _ = MonitorState.objects.get_or_create(key=START_KEY)
        previous = current_mode()
        _write(mode, expected_revision=expected_revision, source=source, context=context)
        if mode != ENFORCE:
            state.baseline_at = None
        elif previous.mode == ENFORCE and previous.enforced_since is not None:
            state.baseline_at = previous.enforced_since  # Re-save keeps the start.
        else:
            state.baseline_at = timezone.now()
        state.save(update_fields=["baseline_at"])
    return current_mode()


def _write(mode: str, *, expected_revision: int, source: str, context: AuditWriteContext):
    set_operational_setting(
        key=KEY,
        value=mode,
        source=source,
        expected_revision=expected_revision,
        context=context,
    )
