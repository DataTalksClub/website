from typing import Any

from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, connections, router
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from course_management.observability import record_event
from course_management.observability.events import event_schema_version
from courses.models.learner_profile import LearnerProfile, learner_profile_for

LOCAL_ACCOUNT_TOGGLE_FIELDS = {
    "dark_mode",
}

#: Pre-write session and user reads on toggle POSTs tolerate the standby's
#: few-millisecond lag; the single-statement primary UPDATE/INSERT owns the
#: mutation, and a browser's own recent write carries the LSN pin cookie.
STANDBY_SAFE_UNTIL_WRITE_ROUTE_NAMES = frozenset(
    {
        "toggle_dark_mode",
        "update_account_toggle",
    }
)


def parse_truthy_post_flag(value: str | None) -> bool:
    return (value or "").lower() in {"1", "true", "yes", "on"}


def _sync_cached_profile_field(user: Any, field: str, value: bool) -> None:
    remote_field = LearnerProfile.user.field.remote_field
    if remote_field.is_cached(user):
        cached = learner_profile_for(user)
        if cached is not None:
            setattr(cached, field, value)


def _flip_dark_mode_atomic(user: Any) -> bool:
    """Flip ``LearnerProfile.dark_mode`` in one primary statement; create on 0 rows."""

    using = router.db_for_write(LearnerProfile)
    connection = connections[using]
    ops = connection.ops
    table = ops.quote_name(LearnerProfile._meta.db_table)
    dark_col = ops.quote_name("dark_mode")
    user_col = ops.quote_name("user_id")
    sql = (
        f"UPDATE {table} SET {dark_col} = NOT {dark_col} WHERE {user_col} = %s RETURNING {dark_col}"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, [user.pk])
        row = cursor.fetchone()
    if row is not None:
        enabled = bool(row[0])
        _sync_cached_profile_field(user, "dark_mode", enabled)
        return enabled

    # Missing profile row: default dark_mode is False, so toggling enables it.
    try:
        profile = LearnerProfile.objects.using(using).create(user=user, dark_mode=True)
    except IntegrityError:
        with connection.cursor() as cursor:
            cursor.execute(sql, [user.pk])
            raced = cursor.fetchone()
        enabled = bool(raced[0]) if raced is not None else True
        _sync_cached_profile_field(user, "dark_mode", enabled)
        return enabled
    LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
    return True


def _set_account_toggle_field(user: Any, field: str, enabled: bool) -> None:
    """Write one validated toggle column on ``LearnerProfile`` in one primary UPDATE."""

    using = router.db_for_write(LearnerProfile)
    updated = LearnerProfile.objects.using(using).filter(user_id=user.pk).update(**{field: enabled})
    if updated:
        _sync_cached_profile_field(user, field, enabled)
        return
    try:
        profile = LearnerProfile.objects.using(using).create(user=user, **{field: enabled})
    except IntegrityError:
        LearnerProfile.objects.using(using).filter(user_id=user.pk).update(**{field: enabled})
        _sync_cached_profile_field(user, field, enabled)
        return
    LearnerProfile.user.field.remote_field.set_cached_value(user, profile)


@login_required
@require_POST
def toggle_dark_mode(request):
    event_schema_version()
    enabled = _flip_dark_mode_atomic(request.user)
    record_event(
        "account.toggle_updated",
        request=request,
        properties={
            "field": "dark_mode",
            "enabled": enabled,
        },
    )
    return JsonResponse({"dark_mode": enabled})


@login_required
@require_POST
def update_account_toggle(request):
    field = request.POST.get("field", "")
    value = request.POST.get("value", "")

    if field not in LOCAL_ACCOUNT_TOGGLE_FIELDS:
        return JsonResponse(
            {"error": "Unsupported account setting."},
            status=400,
        )

    enabled = parse_truthy_post_flag(value)
    event_schema_version()
    _set_account_toggle_field(request.user, field, enabled)
    record_event(
        "account.toggle_updated",
        request=request,
        properties={
            "field": field,
            "enabled": enabled,
        },
    )

    payload: dict[str, Any] = {
        "field": field,
        "value": enabled,
    }
    if field == "dark_mode":
        payload["dark_mode"] = enabled
    return JsonResponse(payload)
