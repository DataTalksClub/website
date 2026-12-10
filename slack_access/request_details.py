"""The Slack request as a profile-completion step (intake 2955fb98, ac_revision 2).

The request asks only for the person's profile details -- a short bio, and
optional LinkedIn, X and personal website links -- prefilled from the same
DataTalks.Club profile that Account settings edits (``LearnerProfile``). The
reviewers' remaining context comes from what the account already gave us: the
verified account email (the account itself), the saved entrance answers, the
name and the company. Name, work and study are never asked again here.

The profile values are saved on the profile only after a valid submission by
a verified account, through the same profile row Account settings writes.
Visibility stays whatever the person chose (``display_public_profile`` on a
course enrollment); nothing here turns it on, posts to Slack, or copies the
request's private review data (the LinkedIn evidence post, its verification
code, staff notes, decisions) onto the profile.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.db import transaction

#: The profile fields the Slack step completes, in form order.
PROFILE_FIELDS = ("about_me", "linkedin_url", "x_url", "personal_website_url")


def _entrance_answers(user: Any) -> Any:
    """The saved entrance answers, through the onboarding member state when it is cached.

    ``onboarding.services.member_state`` reads them with the account in one
    query and keeps them on the user for the request, so a Slack submit does
    not read them again (statement budget, intake 3ce11420).
    """

    from onboarding.models import EntranceAnswers
    from onboarding.services import member_state

    if user is None or not getattr(user, "pk", None):
        return None
    cache = EntranceAnswers.user.field.remote_field
    if cache.is_cached(user):
        # Saved (or known absent) earlier in this request.
        return cache.get_cached_value(user)
    return member_state(user).answers


def profile_initial(user: Any, *, with_intro: bool = True) -> dict[str, str]:
    """The form's prefills: the profile's stored values; a saved intro fills an empty bio.

    ``with_intro=False`` (a submit) skips the entrance-answers read: a POST
    only needs the stored links, to accept an unchanged legacy value.
    """

    from courses.models.learner_profile import learner_profile_for

    profile = learner_profile_for(user) if user is not None else None
    initial = {name: str(getattr(profile, name, "") or "") for name in PROFILE_FIELDS}
    if with_intro and not initial["about_me"].strip():
        answers = _entrance_answers(user)
        if answers is not None:
            initial["about_me"] = answers.what.strip()
    return initial


def reviewer_context(user: Any) -> tuple[str, str]:
    """``(who, work)`` for the request from what the account already saved."""

    from courses.models.learner_profile import learner_profile_for

    answers = _entrance_answers(user)
    profile = learner_profile_for(user)
    full_name = (user.get_full_name() or "").strip() if hasattr(user, "get_full_name") else ""
    company = (getattr(profile, "company_name", "") or "").strip()
    who = (answers.who.strip() if answers else "") or full_name
    work = (answers.work_answer if answers else "") or company
    return who[:500], work[:500]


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
            for name in PROFILE_FIELDS
            if name in values and str(values[name] or "").strip()
        }
        profile = LearnerProfile.objects.create(user=user, **values)
        LearnerProfile.user.field.remote_field.set_cached_value(user, profile)
        return sorted(values)
    changed = []
    for name in PROFILE_FIELDS:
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
) -> Any:
    """Open (or resume) the Slack request and complete the profile, in one transaction.

    ``services.apply_in_transaction`` runs first, so the profile is written
    only for a verified, unbanned account that is not already in Slack; a
    refusal (``PermissionDenied``, ``ValueError``) writes nothing. Runs in
    the caller's transaction, or opens its own.
    """

    from . import services

    if not transaction.get_connection().in_atomic_block:
        with transaction.atomic():
            return submit(user, values, sponsor=sponsor, fill_only=fill_only)
    # Inside the caller's transaction (the onboarding engine's): no savepoint
    # pair. ``apply_in_transaction`` raises its refusals before any write, so
    # a refusal leaves that transaction usable.
    who, work = reviewer_context(user)
    application = services.apply_in_transaction(
        user,
        who=who,
        work=work,
        what=str(values.get("about_me") or ""),
        sponsor=sponsor,
    )
    save_profile(user, values, fill_only=fill_only)
    return application
