"""Consent and public profile snapshots for Slack vouch requests."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import URLValidator
from django.db import router, transaction
from django.db.models import OuterRef
from django.utils import timezone

from accounts.profile_links import clean_x_url

from . import request_details, services
from .models import Application, SharedLink

CONSENT_FIELD = "public_profile_consent"
URL_MAX = 200
BIO_MAX = 2000
DISPLAY_NAME_MAX = 150
_UNSAFE = re.compile(r"[\s\x00-\x1f\x7f\\]")
_GITHUB_USER = re.compile(r"/([A-Za-z0-9]+(?:-[A-Za-z0-9]+)*)/?")
_GITHUB_RESERVED = frozenset(
    {
        "about",
        "account",
        "apps",
        "codespaces",
        "collections",
        "contact",
        "customer-stories",
        "enterprise",
        "events",
        "explore",
        "features",
        "issues",
        "join",
        "login",
        "logout",
        "marketplace",
        "new",
        "notifications",
        "orgs",
        "organizations",
        "pricing",
        "pulls",
        "search",
        "security",
        "settings",
        "signup",
        "sponsors",
        "topics",
        "trending",
        "users",
    }
)
_LINK_FIELDS = {
    "linkedin_url": SharedLink.Kind.LINKEDIN,
    "github_url": SharedLink.Kind.GITHUB,
    "x_url": SharedLink.Kind.X,
    "personal_website_url": SharedLink.Kind.WEBSITE,
}


def _parsed_url(value: str):
    if _UNSAFE.search(value):
        raise ValueError
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError
    return parsed


def clean_linkedin_profile(value: str) -> str:
    try:
        if "://" not in value:
            value = f"https://{value}"
        parsed = _parsed_url(value)
        # Reject encoded path separators as well as a raw extra segment.
        name = unquote(parsed.path.removeprefix("/in/").removesuffix("/"))
        if "/" in name or "%" in name or name in {".", ".."} or _UNSAFE.search(name):
            raise ValueError
        allowed_ports = {"http": (None, 80), "https": (None, 443)}
        if parsed.scheme not in allowed_ports or parsed.port not in allowed_ports[parsed.scheme]:
            raise ValueError
        host = "www.linkedin.com" if parsed.hostname == "m.linkedin.com" else parsed.hostname
        normalized = urlunsplit(("https", host or "", parsed.path, "", ""))
        return services.clean_linkedin_url(normalized, kind="profile")
    except ValueError:
        raise ValueError(
            "Enter a valid LinkedIn profile URL, for example https://www.linkedin.com/in/your-name/."
        ) from None


def clean_x_profile(value: str) -> str:
    if value.startswith("@"):
        value = f"https://x.com/{value}"
    try:
        _parsed_url(value)
        return clean_x_url(value)
    except ValueError:
        raise ValueError("Enter a valid X profile URL or @handle.") from None


def clean_github_profile(value: str) -> str:
    try:
        parsed = _parsed_url(value)
        match = _GITHUB_USER.fullmatch(parsed.path)
        if (
            parsed.scheme == "https"
            and parsed.hostname in {"github.com", "www.github.com"}
            and parsed.port in (None, 443)
            and match is not None
            and len(match[1]) <= 39
            and match[1].lower() not in _GITHUB_RESERVED
        ):
            return f"https://github.com/{match[1]}"
    except ValueError:
        pass
    raise ValueError("Enter a valid GitHub profile URL, for example https://github.com/your-name.")


def clean_website(value: str) -> str:
    if "://" not in value:
        value = f"https://{value}"
    try:
        parsed = _parsed_url(value)
        result = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
        URLValidator(schemes=["http", "https"])(result)
        if len(result) <= URL_MAX:
            return result
    except (ValueError, ValidationError):
        pass
    raise ValueError("Enter a valid personal website URL.")


_CLEANERS = {
    "linkedin_url": clean_linkedin_profile,
    "github_url": clean_github_profile,
    "x_url": clean_x_profile,
    "personal_website_url": clean_website,
}


def awaiting(application: Application | None) -> bool:
    """Whether a verified member can still vouch for the application."""
    if application is None or application.sponsor_id is not None:
        return False
    if application.state == Application.State.PENDING:
        return application.joined_at is None
    return services.appealing(application)


def _shared_rows(application: Application):
    return SharedLink.objects.filter(application=application, kind__in=_LINK_FIELDS.values())


def shared_rows_for_outer_ref():
    """Subquery queryset for ``Exists(...)`` on an ``Application`` query."""
    return SharedLink.objects.filter(application_id=OuterRef("pk"), kind__in=_LINK_FIELDS.values())


def listed(application: Application) -> list[dict[str, str]]:
    if application.shared_links_saved_at is None or not getattr(
        application, "_has_shared_links", True
    ):
        return []
    rows = _shared_rows(application)
    if application.vouch_profile_consented_at is None:
        # Older requests could explicitly share a LinkedIn profile on its own.
        rows = rows.filter(kind=SharedLink.Kind.LINKEDIN)
    urls = dict(rows.values_list("kind", "url"))
    return [
        {"kind": kind, "label": kind.label, "url": url, "text": re.sub(r"^https?://", "", url)}
        for kind in _LINK_FIELDS.values()
        if (url := urls.get(kind))
    ]


def account_initial(user: Any) -> dict[str, str]:
    """Prefill the owner's editor so they can review what they want to share."""
    profile = request_details.profile_initial(user, include_github=True)
    values = {
        "display_name": user.get_full_name().strip()[:DISPLAY_NAME_MAX],
        "about_me": profile["about_me"],
    }
    for field, cleaner in _CLEANERS.items():
        if profile[field]:
            try:
                values[field] = cleaner(profile[field])
            except ValueError:
                continue
    return values


def initial(application: Application, user: Any) -> dict[str, str]:
    if application.vouch_profile_consented_at is None:
        values = account_initial(user)
        if links := listed(application):
            values["linkedin_url"] = links[0]["url"]
        return values
    if application.shared_links_saved_at is None or not getattr(
        application, "_has_shared_links", True
    ):
        urls: dict[str, str] = {}
    else:
        urls = dict(_shared_rows(application).values_list("kind", "url"))
    return {
        "display_name": application.vouch_display_name,
        "about_me": application.vouch_bio,
        **{field: urls.get(kind, "") for field, kind in _LINK_FIELDS.items()},
    }


def submitted_links(values: Mapping[str, Any]) -> list[tuple[SharedLink.Kind, str]]:
    links = []
    for field, kind in _LINK_FIELDS.items():
        value = values.get(field)
        if not isinstance(value, str) or not value:
            continue
        try:
            url = _CLEANERS[field](value)
        except ValueError:
            continue
        links.append((kind, url))
    return links


def _write_links(
    application: Application, values: Mapping[str, Any], *, replace_existing: bool
) -> int:
    links = [
        SharedLink(application=application, kind=kind, url=url)
        for kind, url in submitted_links(values)
    ]
    if replace_existing and getattr(application, "_has_shared_links", True):
        _shared_rows(application)._raw_delete(router.db_for_write(SharedLink))
    if links:
        SharedLink.objects.bulk_create(links)
    return len(links)


def _profile_fields(bio: str, values: Mapping[str, Any]) -> dict[str, Any]:
    display_name = values.get("display_name", "")
    now = timezone.now()
    return {
        "vouch_display_name": (
            display_name.strip()[:DISPLAY_NAME_MAX] if isinstance(display_name, str) else ""
        ),
        "vouch_bio": bio,
        "vouch_profile_consented_at": now,
        "shared_links_saved_at": now,
    }


def submitted_profile_fields(values: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the profile snapshot carried by a signed-in signup."""
    bio = values.get("about_me")
    if values.get(CONSENT_FIELD) is not True:
        return {}
    if not isinstance(bio, str) or not bio.strip() or len(bio) > BIO_MAX:
        return {}
    return _profile_fields(bio.strip(), values)


def save(user: Any, values: Mapping[str, Any]) -> int:
    """Save the owner's submitted profile and vouch snapshot under the decision locks."""
    bio = values.get("about_me")
    if values.get(CONSENT_FIELD) is not True or not isinstance(bio, str) or not bio.strip():
        raise PermissionDenied("Confirm which profile information members can see.")
    with transaction.atomic():
        services._lock()
        application = services._locked_application_with_standing(
            user, include_has_shared_links=True
        )
        if application is None or not awaiting(application):
            raise PermissionDenied("This request no longer shows a profile to members.")
        services._check_annotated_standing(
            user, application, allow_banned=application.state != Application.State.PENDING
        )
        # An empty slot in the sharing editor removes it from the request.
        # A previously private link can also have an empty slot here.
        request_details.save_profile(
            user, {field: value for field, value in values.items() if value}
        )
        Application.objects.filter(pk=application.pk).update(**_profile_fields(bio, values))
        return _write_links(application, values, replace_existing=True)


def save_submitted_profile(
    application: Application,
    values: Mapping[str, Any],
    profile_fields: Mapping[str, Any],
    *,
    created: bool,
) -> int:
    """Snapshot a signed-in start's consent under the caller's graph lock."""
    if not created:
        if application.vouch_profile_consented_at is not None or not awaiting(application):
            return 0
        Application.objects.filter(pk=application.pk).update(**profile_fields)
    return _write_links(application, values, replace_existing=not created)
