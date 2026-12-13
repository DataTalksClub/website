"""Compare complete Slack roster snapshots with website approvals, without Slack writes."""

from django.db import transaction
from django.utils import timezone

from .models import Application, JoinObservation, Membership, MonitorState
from .roster import client_from_settings, verified_identities
from .services import _lock, observe_join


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
    with transaction.atomic():
        state = MonitorState.objects.select_for_update().get(key="slack-joins")
        _lock()
        observations = {row.slack_user_id: row for row in JoinObservation.objects.all()}
        memberships = {row.slack_user_id: row for row in Membership.objects.all()}
        # Multiple verified claims, or one account claimed by two Slack members, stay unbound.
        unique_users, verified = verified_identities(
            member.email for member in members if member.email
        )
        application_users = set(Application.objects.values_list("user_id", flat=True))
        for member in members:
            existing = observations.get(member.slack_user_id)
            membership = memberships.get(member.slack_user_id)
            identity = unique_users.get(member.email.casefold())
            late_identity = identity is not None and (
                membership is None or membership.user_id is None
            )
            application_binding = (
                identity in application_users
                and existing is not None
                and existing.application_id is None
            )
            new_inviter = (
                existing is not None and member.inviter_slack_id and not existing.inviter_slack_id
            )
            if existing is not None and not (late_identity or application_binding or new_inviter):
                continue
            # Preserve observations and their classification on repeated roster polls.
            email_key = member.email.casefold()
            identity_email = member.email
            if email_key and email_key in verified and email_key not in unique_users:
                # Do not let the per-member service pick the first of conflicting
                # verified claims that the complete snapshot already proved ambiguous.
                # Withhold identity evidence so the observation remains unknown.
                identity_email = ""
            observation = observe_join(
                member.slack_user_id,
                email=identity_email,
                inviter_slack_id=member.inviter_slack_id,
                joined_at=member.joined_at,
            )
            if existing is None:
                counts[observation.classification] += 1
                observations[member.slack_user_id] = observation
        # This is an observed website membership flag, never provider moderation. A
        # failed fetch exits before this transaction and cannot mark anyone absent.
        current_ids = {member.slack_user_id for member in members}
        presence_changes = []
        for membership in memberships.values():
            present = membership.slack_user_id in current_ids
            if membership.present != present:
                membership.present = present
                presence_changes.append(membership)
        Membership.objects.bulk_update(presence_changes, ["present"], batch_size=500)
        if presence_changes:
            # A ``bulk_update`` sends no signal: bump the affected learners so
            # their next render sees the current Slack step.
            from courses.services.learner_state import bump_learner_state

            bump_learner_state(user_ids=[membership.user_id for membership in presence_changes])
        state.last_success_at = timezone.now()
        state.save(update_fields=["last_success_at"])
    return counts
