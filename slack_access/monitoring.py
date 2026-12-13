"""Compare complete Slack roster snapshots with website approvals, without Slack writes."""

from django.db import transaction
from django.utils import timezone

from .models import Application, JoinObservation, Membership, MonitorState
from .roster import client_from_settings, verified_identities
from .services import _lock, observe_join
from .slack_api import SlackMember

_UPDATE_BATCH_SIZE = 500


class BaselineRequired(RuntimeError):
    """The monitor compares against the roster baseline; it never builds its own."""


def poll_joins(client=None) -> dict[str, int]:
    if not MonitorState.objects.filter(key="slack-joins", baseline_at__isnull=False).exists():
        # ``slack_roster_baseline --import`` is the single baseline (slack_access/roster.py).
        raise BaselineRequired("baseline_required")
    if client is None:
        client = client_from_settings()
    # A failed or incomplete fetch never advances monitoring state.
    members = client.members()
    counts = {"website_approved": 0, "outside_flow": 0, "unknown": 0}

    # Read lean projections and compute the diff outside the write transaction and
    # global graph lock so steady-state polls do not hydrate ~200k ORM objects or
    # hold primary locks while scanning.
    observations = {
        slack_user_id: (application_id, inviter_slack_id)
        for slack_user_id, application_id, inviter_slack_id in JoinObservation.objects.values_list(
            "slack_user_id", "application_id", "inviter_slack_id"
        )
    }
    memberships = {
        slack_user_id: (pk, user_id, present)
        for pk, slack_user_id, user_id, present in Membership.objects.values_list(
            "pk", "slack_user_id", "user_id", "present"
        )
    }

    identity_candidate_emails: list[str] = []
    bound_app_check_members: list[tuple[SlackMember, int]] = []
    has_candidate_without_app = False

    for member in members:
        if not member.email:
            continue
        existing = observations.get(member.slack_user_id)
        membership = memberships.get(member.slack_user_id)
        if (
            existing is None
            or (bool(member.inviter_slack_id) and not existing[1])
            or (membership is None or membership[1] is None)
        ):
            identity_candidate_emails.append(member.email)
            if existing is not None and existing[0] is None:
                has_candidate_without_app = True
        elif existing[0] is None and membership[1] is not None:
            bound_app_check_members.append((member, membership[1]))

    application_users: set[int] = set()
    if bound_app_check_members:
        application_users = set(Application.objects.values_list("user_id", flat=True))
        if application_users:
            for member, bound_user_id in bound_app_check_members:
                if bound_user_id in application_users:
                    identity_candidate_emails.append(member.email)

    unique_users: dict[str, int] = {}
    verified: set[str] = set()
    bound_user_ids: set[int] = set()
    if identity_candidate_emails:
        # Multiple verified claims, or one account claimed by two Slack members, stay unbound.
        unique_users, verified = verified_identities(identity_candidate_emails)
        bound_user_ids = {user_id for _, user_id, _ in memberships.values() if user_id is not None}
        if has_candidate_without_app and not bound_app_check_members and unique_users:
            application_users = set(Application.objects.values_list("user_id", flat=True))

    pending_observations: list[tuple[SlackMember, str]] = []
    for member in members:
        existing = observations.get(member.slack_user_id)
        membership = memberships.get(member.slack_user_id)
        email_key = member.email.casefold()
        identity = unique_users.get(email_key) if email_key else None
        already_bound_elsewhere = (
            identity is not None
            and identity in bound_user_ids
            and (membership is None or membership[1] != identity)
        )
        late_identity = (
            identity is not None
            and not already_bound_elsewhere
            and (membership is None or membership[1] is None)
        )
        application_binding = (
            identity is not None
            and not already_bound_elsewhere
            and identity in application_users
            and existing is not None
            and existing[0] is None
        )
        new_inviter = existing is not None and bool(member.inviter_slack_id) and not existing[1]
        if existing is not None and not (late_identity or application_binding or new_inviter):
            continue
        # Preserve observations and their classification on repeated roster polls.
        identity_email = member.email
        if (
            email_key
            and email_key in verified
            and (email_key not in unique_users or already_bound_elsewhere)
        ):
            # Do not let the per-member service pick the first of conflicting
            # verified claims that the complete snapshot already proved ambiguous.
            # Withhold identity evidence so the observation remains unknown.
            identity_email = ""
        pending_observations.append((member, identity_email))

    # This is an observed website membership flag, never provider moderation. A
    # failed fetch exits before this transaction and cannot mark anyone absent.
    current_ids = {member.slack_user_id for member in members}
    mark_present_pks: list[int] = []
    mark_absent_pks: list[int] = []
    presence_user_ids: list[int] = []
    for slack_user_id, (pk, user_id, present) in memberships.items():
        now_present = slack_user_id in current_ids
        if present != now_present:
            if now_present:
                mark_present_pks.append(pk)
            else:
                mark_absent_pks.append(pk)
            if user_id is not None:
                presence_user_ids.append(user_id)

    with transaction.atomic():
        state = MonitorState.objects.select_for_update().get(key="slack-joins")
        if pending_observations or mark_present_pks or mark_absent_pks:
            _lock()
            if pending_observations:
                pending_ids = [member.slack_user_id for member, _ in pending_observations]
                observed_now: set[str] = set()
                for start in range(0, len(pending_ids), _UPDATE_BATCH_SIZE):
                    observed_now.update(
                        JoinObservation.objects.filter(
                            slack_user_id__in=pending_ids[start : start + _UPDATE_BATCH_SIZE]
                        ).values_list("slack_user_id", flat=True)
                    )
                for member, identity_email in pending_observations:
                    was_missing = member.slack_user_id not in observed_now
                    observation = observe_join(
                        member.slack_user_id,
                        email=identity_email,
                        inviter_slack_id=member.inviter_slack_id,
                        joined_at=member.joined_at,
                    )
                    if was_missing:
                        counts[observation.classification] += 1
                        observed_now.add(member.slack_user_id)
            for present_value, pks in ((True, mark_present_pks), (False, mark_absent_pks)):
                for start in range(0, len(pks), _UPDATE_BATCH_SIZE):
                    Membership.objects.filter(
                        pk__in=pks[start : start + _UPDATE_BATCH_SIZE]
                    ).exclude(present=present_value).update(present=present_value)
            if presence_user_ids:
                # QuerySet ``update()`` sends no signal: bump the affected learners so
                # their next render sees the current Slack step.
                from courses.services.learner_state import bump_learner_state

                bump_learner_state(user_ids=presence_user_ids)
        state.last_success_at = timezone.now()
        state.save(update_fields=["last_success_at"])
    return counts
