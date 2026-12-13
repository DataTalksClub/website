import json
import logging
import re

from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.http import require_POST

from accounts.services.timezones import canonical_timezone_name, get_timezone_label
from course_management.observability import record_event
from course_management.observability.events import event_schema_version

INVALID_TIMEZONE_ERROR = "Invalid timezone"
logger = logging.getLogger(__name__)
_ZONE_NAME_SHAPE = re.compile(r"[A-Za-z0-9_+/-]{1,64}")


def _loggable_zone_name(value):
    """The rejected zone name for the log, or a placeholder for anything else."""
    if isinstance(value, str) and _ZONE_NAME_SHAPE.fullmatch(value.strip()):
        return value.strip()
    return "unshaped"


def _parse_timezone_request(request):
    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        return None, "Invalid JSON"
    if not isinstance(data, dict):
        return None, "Invalid JSON"
    return data, None


def _timezone_field_value(data):
    timezone_name = data.get("timezone")
    if timezone_name is None:
        return None, "timezone field is required"
    return timezone_name, None


def _validated_timezone_value(timezone_value):
    if not isinstance(timezone_value, str):
        return None, "timezone must be a string"

    timezone_name = timezone_value.strip()
    if not timezone_name:
        return timezone_name, None
    canonical_name = canonical_timezone_name(timezone_name)
    if not canonical_name:
        return None, INVALID_TIMEZONE_ERROR

    return canonical_name, None


def _validated_timezone_name(data):
    timezone_value, error = _timezone_field_value(data)
    if error:
        return None, error

    timezone_name, error = _validated_timezone_value(timezone_value)
    return timezone_name, error


def _timezone_preference_response(timezone_name):
    timezone_label = get_timezone_label(timezone_name)
    response = JsonResponse(
        {
            "status": "ok",
            "timezone": timezone_name,
            "label": timezone_label,
        }
    )
    return response


def _passive_rejection_for_data(data, error):
    if not data.get("passive") or error != INVALID_TIMEZONE_ERROR:
        return None
    # The browser reported a zone this server cannot load.  Its script posts
    # the detected zone without asking the learner, so a 400 only made it
    # retry on every page view; leave the name for the zone audit.
    logger.info(
        "timezone_passive_rejected",
        extra={"timezone_name": _loggable_zone_name(data.get("timezone"))},
    )
    return JsonResponse({"status": "ignored"})


def passive_rejection_response(request):
    """The ``ignored`` answer for a passive save of a zone this server rejects, else ``None``.

    Runs from ``PassiveTimezoneRejectionMiddleware`` before the session and
    the user are resolved, so the answer costs no database statement at all,
    on the standby or the primary, whatever the visitor's read-your-own-writes
    pin (intake 3503a4c2).  Nothing is read or stored for such a request, so it
    needs no account: the same body from a signed-out visitor changes nothing.
    """

    if request.method != "POST":
        return None
    data, error = _parse_timezone_request(request)
    if error or not data.get("passive"):
        return None
    _timezone_name, error = _validated_timezone_name(data)
    return _passive_rejection_for_data(data, error)


@login_required
@require_POST
def update_timezone_preference(request):
    data, error = _parse_timezone_request(request)
    if error:
        payload = {"error": error}
        response = JsonResponse(payload, status=400)
        return response

    timezone_name, error = _validated_timezone_name(data)
    ignored = _passive_rejection_for_data(data, error)
    if ignored is not None:
        return ignored
    passive_update = data.get("passive")
    if error:
        payload = {"error": error}
        response = JsonResponse(payload, status=400)
        return response

    user = request.user
    saved_timezone = user.preferred_timezone
    if passive_update and saved_timezone:
        return _timezone_preference_response(saved_timezone)
    if saved_timezone == timezone_name:
        return _timezone_preference_response(saved_timezone)

    reported_name = data.get("timezone", "").strip()
    if timezone_name and reported_name != timezone_name:
        logger.info(
            "timezone_legacy_alias_accepted",
            extra={"timezone_name": _loggable_zone_name(reported_name), "stored_as": timezone_name},
        )
    # Warm the observability schema setting before the first write so any
    # expired TTL cache refresh rides the local standby instead of adding
    # three primary round trips after ``user.save()``.
    event_schema_version()
    user.preferred_timezone = timezone_name
    user.save(update_fields=["preferred_timezone"])
    record_event(
        "account.timezone_updated",
        request=request,
        properties={
            "timezone_set": bool(user.preferred_timezone),
            "passive": bool(passive_update),
        },
    )
    return _timezone_preference_response(user.preferred_timezone)
