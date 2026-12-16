"""The Slack code-first join's signup step: the community profile, asked on the signup form.

``/community/slack/join/code/`` sends a visitor without an account to the
site's signup with ``next`` back to the join-code page and the validated
code riding this browser's session (``slack_access.join_code_pending``).
This module decides when a signup is *that* signup -- the explicit ``next``
to the join-code page **and** a valid pending intent carried by the session
-- and, for one, collects the community profile alongside the account
credentials: the same ``LearnerProfile`` fields the shared profile editor
(``/accounts/welcome/``) owns, validated the way the profile's own forms
validate them, and written to the same row before the confirmation email
goes out.

The gate is closed on every other signup: no ``next`` to the join-code page,
or no valid pending intent in the session (the code was never submitted, or
its session carry is gone), and the form stays exactly what it was -- no
extra fields, nothing written to the profile at signup time.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.urls import reverse

#: The community-profile fields the code-first signup asks, in form order.
#: The community name and the short bio are required -- exactly the pair the
#: site's own profile step requires (``shared_links.profile_is_complete``
#: reads the bio, the welcome editor keeps the name required).  The public
#: profile links are not asked on this path; the shared profile editor keeps
#: them.
PROFILE_FIELD_NAMES = (
    "certificate_name",
    "about_me",
)


def is_code_join_signup(request) -> bool:
    """Whether this request signs up from the join-code page with a live code intent.

    Both halves are required: the explicit ``next`` naming the join-code
    page (``slack-access:join-code``, compared as a path the way
    ``accounts.views.welcome`` compares the vouch return) and a valid
    pending intent in this browser's session, read through the one reader
    that owns that contract (``slack_access.join_code_pending.carried``).
    A hand-made ``?next=`` without the intent -- or an intent from another
    flow's session -- collects nothing.
    """

    if request is None:
        return False
    next_url = request.POST.get("next") or request.GET.get("next") or ""
    try:
        target = urlsplit(next_url).path
    except ValueError:
        # A malformed next (bad IPv6 literal, control characters) closes the
        # gate; the signup itself is unaffected.
        return False
    if target != reverse("slack-access:join-code"):
        return False
    from slack_access.join_code_pending import carried

    return carried(request) is not None


def signup_profile_values(cleaned_data: dict) -> dict[str, str]:
    """The submitted profile values, cleaned the way the profile's own forms clean.

    Whitespace trimmed and the name collapsed the way signup already
    collapses the certificate name.
    """

    values: dict[str, str] = {}
    for name in PROFILE_FIELD_NAMES:
        value = str(cleaned_data.get(name) or "").strip()
        if name == "certificate_name":
            value = " ".join(value.split())
        values[name] = value
    return values


def save_signup_profile(user, cleaned_data: dict) -> None:
    """Write the asked fields to the account's one profile row, at signup time.

    The row is the shared ``LearnerProfile`` -- the one Account settings and
    ``/accounts/welcome/`` write, never a separate signup profile.  A fresh
    account has none yet, so the values ride the row's single ``INSERT``
    (the request-details write's idiom); an existing row keeps what it
    holds, taking only what it lacks (the survey name may already have
    claimed the certificate name in the same signup).
    """

    from courses.models.learner_profile import LearnerProfile, learner_profile_for
    from courses.services.learner_profile_gate import mark_profile_confirmed

    values = signup_profile_values(cleaned_data)
    profile = learner_profile_for(user)
    if profile is None:
        profile = LearnerProfile(user=user, **values)
        mark_profile_confirmed(profile)
        profile.save()
        LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
        return
    update_fields: list[str] = []
    for name, value in values.items():
        if value and not str(getattr(profile, name) or "").strip():
            setattr(profile, name, value)
            update_fields.append(name)
    if not update_fields:
        return
    mark_profile_confirmed(profile)
    update_fields.append("profile_confirmed_at")
    profile.save(update_fields=update_fields)
