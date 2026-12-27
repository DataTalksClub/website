"""The Slack request as a profile-completion step (intake 2955fb98).

The request asks only for the person's profile details -- a short bio, and
optional LinkedIn, X and personal website links -- prefilled from the same
DataTalks.Club profile that Account settings edits (``LearnerProfile``). The
reviewers' remaining context comes from what the account already gives us: the
verified account email (the account itself), the name and the company. Name,
work and study are never asked again: not here, not by any other signup
(``onboarding`` asks the same profile step) and not by a join-flow appeal
(``submit_appeal``).

The profile values are saved on the profile only after a valid submission by
a verified account, through the same profile row Account settings writes.
Visibility stays whatever the person chose (``display_public_profile`` on a
course enrollment); nothing here turns it on, posts to Slack, or copies the
request's private review data (the LinkedIn evidence post, its verification
code, staff notes, decisions) onto the profile.

Staff review never reads the removed questionnaire columns (deleted; the data
migration copied the bio where the profile had none): ``review_profiles``
reads the bio, name, company and links from the account and its profile.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.db import transaction

#: The profile fields the Slack step completes, in form order.
PROFILE_FIELDS = ("about_me", "linkedin_url", "x_url", "personal_website_url")
SLACK_PROFILE_FIELDS = (*PROFILE_FIELDS, "github_url")


def profile_initial(user: Any, *, include_github: bool = False) -> dict[str, str]:
    """The form's prefills: the profile's stored values."""

    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user) if user is not None else None
    fields = SLACK_PROFILE_FIELDS if include_github else PROFILE_FIELDS
    return {name: str(getattr(profile, name, "") or "") for name in fields}


def save_profile(user: Any, values: Mapping[str, Any], *, fill_only: bool = False) -> list[str]:
    """Write the submitted profile fields; returns the names that changed.

    Only the fields present in ``values`` are considered, so an omitted field
    keeps its stored value. ``fill_only`` (a signed-out start for an address
    that already has an account: anyone can type an address) only fills
    fields the profile leaves empty and never replaces one.
    """

    from courses.models.learner_profile import LearnerProfile, learner_profile_for

    # Through the user's cached relation: a new account (or a signed-in user
    # whose session read joined the profile) costs no SELECT here.
    profile = learner_profile_for(user)
    if profile is None:
        # A first profile write: one INSERT with the values (no get_or_create
        # savepoint pair, then a second UPDATE).
        values = {
            name: str(values[name] or "").strip()
            for name in SLACK_PROFILE_FIELDS
            if name in values and str(values[name] or "").strip()
        }
        profile = LearnerProfile.objects.create(user=user, **values)
        LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
        return sorted(values)
    changed = []
    for name in SLACK_PROFILE_FIELDS:
        if name not in values:
            continue
        new = str(values[name] or "").strip()
        current = str(getattr(profile, name, "") or "")
        if fill_only and (current.strip() or not new):
            continue
        if new != current:
            setattr(profile, name, new)
            changed.append(name)
    if changed:
        profile.save(update_fields=changed)
    return changed


def submit(
    user: Any,
    values: Mapping[str, Any],
    *,
    sponsor: Any = None,
    fill_only: bool = False,
    vouch_answers: Mapping[str, Any] | None = None,
    new_only: bool = False,
) -> Any:
    """Open (or resume) the Slack request and complete the profile, in one transaction.

    ``services.apply_in_transaction`` runs first, so the profile is written
    only for a verified, unbanned account that is not already in Slack; a
    refusal (``PermissionDenied``, ``ValueError``) writes nothing. Runs in
    the caller's transaction, or opens its own.
    """

    from . import services, shared_links

    if not transaction.get_connection().in_atomic_block:
        with transaction.atomic():
            return submit(
                user,
                values,
                sponsor=sponsor,
                fill_only=fill_only,
                vouch_answers=vouch_answers,
                new_only=new_only,
            )
    # Inside the caller's transaction (the onboarding engine's): no savepoint
    # pair. ``apply_in_transaction`` raises its refusals before any write, so
    # a refusal leaves that transaction usable.
    if not isinstance(values.get("about_me"), str) or not values["about_me"].strip():
        raise ValueError("A short bio is required.")
    profile_fields = (
        shared_links.submitted_profile_fields(vouch_answers)
        if vouch_answers is not None and sponsor is None
        else {}
    )
    if (
        new_only
        and not fill_only
        and vouch_answers is not None
        and transaction.get_connection().vendor == "postgresql"
    ):
        from .application_writes import create_with_profile

        application = create_with_profile(user, values, sponsor, profile_fields, vouch_answers)
        if application is not None:
            return application
        if sponsor is not None:
            # A stale standby candidate may have stopped being an inviting
            # member. Treat an unusable invitation as an unsponsored request,
            # as the primary lookup would have before we took the graph lock.
            sponsor = services.invite_sponsor(sponsor.pk, user.pk)
            if sponsor is None:
                profile_fields = shared_links.submitted_profile_fields(vouch_answers)
    application, created = services.apply_in_transaction(
        user, sponsor=sponsor, vouch_profile_fields=profile_fields, new_only=new_only
    )
    save_profile(user, values, fill_only=fill_only)
    if vouch_answers is not None and profile_fields:
        shared_links.save_submitted_profile(
            application, vouch_answers, profile_fields, created=created
        )
    return application


def open_request(
    user: Any,
    *,
    sponsor: Any = None,
    consent: bool = False,
    new_only: bool = False,
    attribution: Mapping[str, str] | None = None,
) -> Any:
    """Open (or resume) the Slack request without a profile step.

    The dedicated join pages (``slack_access.join_methods``) open the request
    first and complete the profile where every member does; a method that
    needs no profile (a LinkedIn post, a course code) never asks for one.
    ``consent`` is the vouch page's sharing consent: the request's record is
    written from the community profile as it is at that moment, values
    included, so the first approval needs no second step.
    """

    from . import services, shared_links

    if not transaction.get_connection().in_atomic_block:
        with transaction.atomic():
            return open_request(
                user, sponsor=sponsor, consent=consent, new_only=new_only, attribution=attribution
            )
    profile_fields = shared_links.creation_consent(user) if consent else {}
    application, created = services.apply_in_transaction(
        user,
        sponsor=sponsor,
        vouch_profile_fields=profile_fields,
        new_only=new_only,
        attribution=attribution,
    )
    if consent and profile_fields:
        shared_links.save_submitted_profile(
            application, shared_links.canonical_values(user), profile_fields, created=created
        )
    return application


def submit_appeal(user: Any, values: Mapping[str, Any]) -> Any:
    """Start a join-flow appeal that has no request yet, from the same profile step.

    The appeal page shows the request's own form (``SlackProfileForm``) when a
    suspended person never applied. The request it opens carries no
    questionnaire; the profile details are saved the way ``submit`` saves them.
    """

    from . import appeals

    if not transaction.get_connection().in_atomic_block:
        with transaction.atomic():
            return submit_appeal(user, values)
    if not isinstance(values.get("about_me"), str) or not values["about_me"].strip():
        raise ValueError("A short bio is required.")
    appeal = appeals.start(user)
    save_profile(user, values)
    return appeal


#: The profile links a reviewer sees, with their labels.
LINK_LABELS = (
    ("linkedin_url", "LinkedIn"),
    ("github_url", "GitHub"),
    ("x_url", "X"),
    ("personal_website_url", "Website"),
)


def profile_links(user_ids: Any) -> dict[int, list[tuple[str, str]]]:
    """``{user id: [(label, URL), ...]}``: the stored profile links staff review shows.

    Only ``http(s)`` values become links. A value stored before the links were
    validated (``SlackProfileForm`` accepts an unchanged one as it is) is left
    out rather than rendered as a link.
    """

    return {user_id: info["links"] for user_id, info in review_profiles(user_ids).items()}


def review_profiles(user_ids: Any) -> dict[int, dict[str, Any]]:
    """``{user id: {"bio", "name", "company", "links"}}`` for staff review.

    The bio is the profile's own ``about_me``; the name and company come from
    the account and its profile. Two queries for the whole batch, whatever its
    size; unknown users read as empty strings and no links.
    """

    from django.contrib.auth import get_user_model

    from courses.models.learner_profile import LearnerProfile

    ids = [user_id for user_id in dict.fromkeys(user_ids) if user_id is not None]
    users = get_user_model().objects.filter(pk__in=ids).in_bulk()
    profiles = LearnerProfile.objects.filter(user_id__in=ids).in_bulk(field_name="user_id")
    info: dict[int, dict[str, Any]] = {}
    for user_id in ids:
        user = users.get(user_id)
        profile = profiles.get(user_id)
        full_name = ""
        if user is not None and hasattr(user, "get_full_name"):
            full_name = (user.get_full_name() or "").strip()
        bio = str(getattr(profile, "about_me", "") or "").strip()
        company = str(getattr(profile, "company_name", "") or "").strip()
        links = [
            (label, url)
            for name, label in LINK_LABELS
            if (url := str(getattr(profile, name, "") or "").strip()).startswith(
                ("http://", "https://")
            )
        ]
        info[user_id] = {"bio": bio, "name": full_name, "company": company, "links": links}
    return info
