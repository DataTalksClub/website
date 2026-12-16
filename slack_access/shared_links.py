"""Per-request consent to show the community profile on a Slack vouch page.

The community profile (``LearnerProfile`` and the account's name) is the one
editable source (Account settings, the welcome form). A vouch page never reads
it directly: it shows only the values the applicant approved for that request,
stored as a consent record on the request (``Application.vouch_*`` and its
``SharedLink`` rows) when the applicant confirmed them. The record has no
editor: it is written from the profile by ``consent`` alone, so a later private
edit to the profile is not shared until the applicant confirms again
(``changed`` tells the request page the record is behind).

Legacy records keep what their applicant approved at the time: a request with
``vouch_profile_consented_at`` shows its approved values, and an older request
that only shared a LinkedIn profile keeps showing that one link.

Only public profile fields travel: the display name, the bio and the four
profile links. The address, company, country and every other profile field
never reach a vouch page.
"""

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
#: The profile values a vouch page may show, in form order.
APPROVED_FIELDS = (
    "display_name",
    "about_me",
    "linkedin_url",
    "github_url",
    "x_url",
    "personal_website_url",
)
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


def canonical_values(user: Any) -> dict[str, str]:
    """The community profile's shareable values, cleaned: name, bio and links.

    A link the profile stored before it was validated, or that fails its
    profile cleaner now, is left out rather than shown.
    """

    profile = request_details.profile_initial(user, include_github=True)
    values: dict[str, str] = {
        "display_name": (user.get_full_name() or "").strip()[:DISPLAY_NAME_MAX],
        "about_me": str(profile.get("about_me", "") or "").strip()[:BIO_MAX],
    }
    for field, cleaner in _CLEANERS.items():
        value = str(profile.get(field, "") or "").strip()
        try:
            values[field] = cleaner(value) if value else ""
        except ValueError:
            values[field] = ""
    return values


def profile_is_complete(user: Any) -> bool:
    """Whether the community profile has its bio: the site's own "profile step done" rule."""

    return bool(request_details.profile_initial(user)["about_me"].strip())


def approved_values(application: Application) -> dict[str, str]:
    """What the applicant approved for this request; empty without consent.

    A legacy consented record is what it is: the values approved when the
    applicant confirmed, which stay visible until a new confirmation.
    """

    if application.vouch_profile_consented_at is None:
        return {}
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


def changed(user: Any, application: Application) -> bool:
    """Whether the community profile differs from what the applicant approved.

    Only a consented request can be behind; the comparison covers every
    approved field, so any later edit (a new link, a changed bio) waits for a
    new confirmation before members see it.
    """

    approved = approved_values(application)
    if not approved:
        return False
    canonical = canonical_values(user)
    return any(approved[name] != canonical[name] for name in APPROVED_FIELDS)


def listed(application: Application) -> list[dict[str, str]]:
    """The approved links a vouch page shows, in form order.

    Without the profile consent only an older request's explicitly shared
    LinkedIn profile counts, never a link from the community profile.
    """

    if application.vouch_profile_consented_at is None:
        if application.shared_links_saved_at is None or not getattr(
            application, "_has_shared_links", True
        ):
            return []
        approved = {"linkedin_url": ""}
        urls = dict(
            _shared_rows(application)
            .filter(kind=SharedLink.Kind.LINKEDIN)
            .values_list("kind", "url")
        )
        approved["linkedin_url"] = urls.get(SharedLink.Kind.LINKEDIN, "")
    else:
        approved = approved_values(application)
    return [
        {"kind": kind, "label": kind.label, "url": url, "text": re.sub(r"^https?://", "", url)}
        for field, kind in _LINK_FIELDS.items()
        if (url := approved.get(field))
    ]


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


def creation_consent(user: Any) -> dict[str, Any]:
    """The full consent record for a request opened with the vouch page's consent.

    The first approval is a real approval: the community profile as it is at
    that moment, values included, so a sponsor sees the name and bio at once
    and no "share again" step follows. A request that already existed keeps
    its own record (``consent`` below writes it under the decision locks).
    """

    canonical = canonical_values(user)
    return _profile_fields(canonical["about_me"], canonical)


def consent(user: Any) -> None:
    """Record the applicant's consent: the community profile as it is now.

    The only writer of the request's consent record. Runs under the same
    decision locks as a vouch, for a request that still waits for one.
    """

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
        values = canonical_values(user)
        if services.combined_writes():
            # One data-modifying WITH: the request snapshot and its link
            # rewrite (services._write_consent_record). The consent never
            # edits the community profile, so no profile row is written.
            services._write_consent_record(application, values)
        else:
            Application.objects.filter(pk=application.pk).update(
                **_profile_fields(values["about_me"], values)
            )
            _write_links(application, values, replace_existing=True)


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
