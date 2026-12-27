"""Timezone helpers for account preferences and backend date rendering."""

from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache
from urllib.parse import unquote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

from django.utils import timezone

DEFAULT_TIMEZONE = "UTC"
DEFAULT_USER_DATETIME_FORMAT = "%-d %B %Y (%a), %H:%M"
#: The one form a deadline is written in on the site: "Tue 15 Dec 2026, 00:59".
SCHEDULE_DATETIME_FORMAT = "%a %-d %b %Y, %H:%M"
EMAIL_DEADLINE_DATETIME_FORMAT = "%A, %-d %B %Y, %H:%M"


@dataclass(frozen=True)
class TimezoneOption:
    value: str
    label: str
    offset_minutes: int


def is_valid_timezone(timezone_name: str) -> bool:
    """Return whether ``timezone_name`` is a valid IANA timezone."""
    if not timezone_name:
        return False
    try:
        normalized_timezone_name = str(timezone_name)
        ZoneInfo(normalized_timezone_name)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


# Browsers report ICU/CLDR zone IDs, and CLDR keeps the pre-rename spelling of
# a zone as its canonical ID (Chrome reports ``Asia/Calcutta`` in India,
# ``Europe/Kiev`` in Ukraine).  IANA keeps those names only as links in its
# ``backward`` file, which the Debian runtime image ships separately
# (``tzdata-legacy``) and does not install, so ``ZoneInfo`` rejects them in
# production.  Each alias maps to the current IANA name it links to (intake
# 3503a4c2).
LEGACY_TIMEZONE_ALIASES: dict[str, str] = {
    "Africa/Asmera": "Africa/Asmara",
    "Africa/Timbuktu": "Africa/Bamako",
    "America/Buenos_Aires": "America/Argentina/Buenos_Aires",
    "America/Catamarca": "America/Argentina/Catamarca",
    "America/Cordoba": "America/Argentina/Cordoba",
    "America/Fort_Wayne": "America/Indiana/Indianapolis",
    "America/Godthab": "America/Nuuk",
    "America/Indianapolis": "America/Indiana/Indianapolis",
    "America/Jujuy": "America/Argentina/Jujuy",
    "America/Knox_IN": "America/Indiana/Knox",
    "America/Louisville": "America/Kentucky/Louisville",
    "America/Mendoza": "America/Argentina/Mendoza",
    "America/Montreal": "America/Toronto",
    "America/Nipigon": "America/Toronto",
    "America/Pangnirtung": "America/Iqaluit",
    "America/Rainy_River": "America/Winnipeg",
    "America/Santa_Isabel": "America/Tijuana",
    "America/Thunder_Bay": "America/Toronto",
    "America/Yellowknife": "America/Edmonton",
    "Asia/Calcutta": "Asia/Kolkata",
    "Asia/Choibalsan": "Asia/Ulaanbaatar",
    "Asia/Chongqing": "Asia/Shanghai",
    "Asia/Chungking": "Asia/Shanghai",
    "Asia/Dacca": "Asia/Dhaka",
    "Asia/Harbin": "Asia/Shanghai",
    "Asia/Istanbul": "Europe/Istanbul",
    "Asia/Kashgar": "Asia/Urumqi",
    "Asia/Katmandu": "Asia/Kathmandu",
    "Asia/Macao": "Asia/Macau",
    "Asia/Rangoon": "Asia/Yangon",
    "Asia/Saigon": "Asia/Ho_Chi_Minh",
    "Asia/Tel_Aviv": "Asia/Jerusalem",
    "Asia/Thimbu": "Asia/Thimphu",
    "Asia/Ujung_Pandang": "Asia/Makassar",
    "Asia/Ulan_Bator": "Asia/Ulaanbaatar",
    "Atlantic/Faeroe": "Atlantic/Faroe",
    "Atlantic/Jan_Mayen": "Europe/Berlin",
    "Australia/ACT": "Australia/Sydney",
    "Australia/Canberra": "Australia/Sydney",
    "Australia/Currie": "Australia/Hobart",
    "Europe/Belfast": "Europe/London",
    "Europe/Kiev": "Europe/Kyiv",
    "Europe/Tiraspol": "Europe/Chisinau",
    "Europe/Uzhgorod": "Europe/Kyiv",
    "Europe/Zaporozhye": "Europe/Kyiv",
    "Pacific/Enderbury": "Pacific/Kanton",
    "Pacific/Johnston": "Pacific/Honolulu",
    "Pacific/Ponape": "Pacific/Pohnpei",
    "Pacific/Samoa": "Pacific/Pago_Pago",
    "Pacific/Truk": "Pacific/Chuuk",
    "Pacific/Yap": "Pacific/Chuuk",
    "US/Alaska": "America/Anchorage",
    "US/Arizona": "America/Phoenix",
    "US/Central": "America/Chicago",
    "US/Eastern": "America/New_York",
    "US/Hawaii": "Pacific/Honolulu",
    "US/Mountain": "America/Denver",
    "US/Pacific": "America/Los_Angeles",
}


def canonical_timezone_name(timezone_name: object) -> str:
    """Return a zone name this server can load for ``timezone_name``, or ``""``.

    A legacy alias becomes the current IANA name it links to, whether or not
    this host ships the link, so every environment stores the same name and
    the settings dropdown (current names only) shows it selected.  Any other
    name ``ZoneInfo`` accepts is returned unchanged.
    """
    if not isinstance(timezone_name, str):
        return ""
    alias_target = LEGACY_TIMEZONE_ALIASES.get(timezone_name)
    if alias_target and is_valid_timezone(alias_target):
        return alias_target
    if is_valid_timezone(timezone_name):
        return timezone_name
    return ""


def user_timezone_name(user, browser_timezone: str = "") -> str:
    """Return saved timezone, then browser-cookie timezone, then UTC."""
    timezone_name = getattr(user, "preferred_timezone", "") or ""
    if is_valid_timezone(timezone_name):
        return timezone_name
    browser_timezone = canonical_timezone_name(browser_timezone)
    if browser_timezone:
        return browser_timezone
    return DEFAULT_TIMEZONE


def browser_timezone_name(viewer) -> str:
    """Return the decoded browser-cookie timezone when it is valid."""
    cookies = getattr(viewer, "COOKIES", None)
    if cookies is None:
        return ""

    browser_timezone_cookie = cookies.get("browser_timezone", "")
    browser_timezone = unquote(browser_timezone_cookie)
    return canonical_timezone_name(browser_timezone)


def build_timezone_options() -> list[TimezoneOption]:
    """Return IANA timezones labeled with current GMT offset, west to east.

    The per-zone offset math costs tens of milliseconds for the full IANA
    list, and the result only changes when some zone's offset changes — at a
    DST transition.  Building is cached per UTC hour, so a steady request
    rate never repeats the math and a DST flip is reflected within the hour
    it happens in (the label is cosmetic; the stored value stays the IANA
    name and is validated separately).
    """

    now_utc = timezone.now().astimezone(UTC)
    return list(_build_timezone_options_for_hour(int(now_utc.timestamp() // 3600)))


@lru_cache(maxsize=2)
def _build_timezone_options_for_hour(hour_bucket: int) -> tuple[TimezoneOption, ...]:
    del hour_bucket
    now_utc = timezone.now().astimezone(UTC)
    options = []
    timezone_names = available_timezones()
    for timezone_name in timezone_names:
        tz = ZoneInfo(timezone_name)
        offset = now_utc.astimezone(tz).utcoffset()
        if offset is None:
            continue
        offset_minutes = int(offset.total_seconds() // 60)
        offset_label = _format_offset(offset_minutes)
        option = TimezoneOption(
            value=timezone_name,
            label=f"{offset_label} {timezone_name}",
            offset_minutes=offset_minutes,
        )
        options.append(option)
    return tuple(sorted(options, key=timezone_option_sort_key))


def timezone_option_sort_key(option: TimezoneOption):
    return option.offset_minutes, option.value


def get_timezone_label(timezone_name: str) -> str:
    """Return the current offset label for a timezone, or an empty string."""
    if not is_valid_timezone(timezone_name):
        return ""
    now_utc = timezone.now().astimezone(UTC)
    timezone_info = ZoneInfo(timezone_name)
    localized_now = now_utc.astimezone(timezone_info)
    offset = localized_now.utcoffset()
    if offset is None:
        return timezone_name
    offset_minutes = int(offset.total_seconds() // 60)
    offset_label = _format_offset(offset_minutes)
    return f"{offset_label} {timezone_name}"


def format_user_datetime(
    value: datetime,
    viewer=None,
    *,
    fmt: str | None = None,
) -> str:
    """Format ``value`` in the saved timezone, browser cookie, or UTC."""
    if not isinstance(value, datetime):
        return ""

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)

    user = getattr(viewer, "user", viewer)
    is_anonymous_request = getattr(user, "is_authenticated", None) is False
    browser_timezone = "" if is_anonymous_request else browser_timezone_name(viewer)
    timezone_name = user_timezone_name(user, browser_timezone)
    timezone_info = ZoneInfo(timezone_name)
    localized = value.astimezone(timezone_info)
    if fmt:
        date_format = fmt
    else:
        date_format = DEFAULT_USER_DATETIME_FORMAT
    formatted_value = localized.strftime(date_format)
    return formatted_value


def format_user_timezone(value: datetime, viewer=None) -> str:
    """The viewer's timezone at ``value``, e.g. "GMT+01:00 Europe/Berlin".

    The offset is the one in force at that instant (not today's), so a
    deadline after a DST change names the offset it is actually shown in.
    """
    if not isinstance(value, datetime):
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    user = getattr(viewer, "user", viewer)
    is_anonymous_request = getattr(user, "is_authenticated", None) is False
    browser_timezone = "" if is_anonymous_request else browser_timezone_name(viewer)
    timezone_name = user_timezone_name(user, browser_timezone)
    offset = value.astimezone(ZoneInfo(timezone_name)).utcoffset()
    if offset is None:
        return timezone_name
    return f"{_format_offset(int(offset.total_seconds() // 60))} {timezone_name}"


def format_user_deadline(
    value: datetime, viewer=None, *, fmt: str = SCHEDULE_DATETIME_FORMAT
) -> str:
    """Render a deadline with the viewer's UTC offset at that instant."""
    stamp = format_user_datetime(value, viewer, fmt=fmt)
    if not stamp:
        return ""
    offset = format_user_timezone(value, viewer).split()[0]
    return f"{stamp} {offset}"


def format_deadline_for_user(value: datetime, user=None) -> dict:
    """Render a deadline instant using the user's saved timezone."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)

    timezone_name = user_timezone_name(user)
    timezone_info = ZoneInfo(timezone_name)
    local = value.astimezone(timezone_info)
    deadline_weekday = local.strftime("%A")
    deadline_date = local.strftime("%-d %B %Y")
    deadline_time = local.strftime("%H:%M")
    deadline_iso = value.isoformat()
    offset = local.utcoffset()
    timezone_label = (
        _format_offset(int(offset.total_seconds() // 60))
        if offset is not None and timezone_name != "UTC"
        else timezone_name
    )
    return {
        "deadline_iso": deadline_iso,
        "deadline_weekday": deadline_weekday,
        "deadline_date": deadline_date,
        "deadline_time": deadline_time,
        "deadline_timezone": timezone_name,
        "deadline_summary": (
            f"{deadline_weekday}, {deadline_date}, {deadline_time} {timezone_label}"
        ),
    }


def _format_offset(offset_minutes: int) -> str:
    if offset_minutes >= 0:
        sign = "+"
    else:
        sign = "-"
    absolute_minutes = abs(offset_minutes)
    hours, minutes = divmod(absolute_minutes, 60)
    return f"GMT{sign}{hours:02d}:{minutes:02d}"
