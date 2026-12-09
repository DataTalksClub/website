"""Directed invitation edges and the branch a confirmed incident puts in scope.

An edge points from the accountable voucher Membership to the invitee Membership.
It is written when a vouched applicant's membership is confirmed, or from
historical evidence; it is never inferred for baseline members or approvals without
a voucher, never reparented, and never deleted when either side is suspended.

The branch of an incident is the incident's direct voucher (when an edge is known,
otherwise the incident itself) plus every downstream invitee at any depth. It never
walks further up than the direct voucher and never into unrelated branches.
"""

from dataclasses import dataclass

from .models import Application, InvitationEdge, Membership

_CHUNK = 500


@dataclass(frozen=True)
class BranchMember:
    membership_id: int
    depth: int
    invited_by_id: int | None
    edge_source: str | None


@dataclass(frozen=True)
class Branch:
    incident_id: int
    root_id: int
    root_relation: str  # "direct_voucher" | "incident"
    members: tuple[BranchMember, ...]

    @property
    def membership_ids(self) -> set[int]:
        return {member.membership_id for member in self.members}


def record_edge(voucher_id, invitee, *, source, application=None):
    """Create the invitee's inbound edge once; an existing edge is never reparented."""
    if not voucher_id or voucher_id == invitee.pk:
        return None
    edge, _ = InvitationEdge.objects.get_or_create(
        invitee=invitee,
        defaults={"voucher_id": voucher_id, "source": source, "application": application},
    )
    return edge


def record_confirmed_vouch(member, application):
    """A vouched application whose Slack membership is now confirmed gains its edge."""
    if (
        application is None
        or application.sponsor_id is None
        or application.state not in {Application.State.APPROVED, Application.State.JOINED}
    ):
        return None
    return record_edge(
        application.sponsor_id,
        member,
        source=InvitationEdge.Source.VOUCH,
        application=application,
    )


def backfill_recorded_sponsors() -> int:
    """Turn earlier confirmed website sponsors (``Membership.sponsor``) into vouch edges."""
    existing = set(InvitationEdge.objects.values_list("invitee_id", flat=True))
    edges = [
        InvitationEdge(
            voucher_id=sponsor_id,
            invitee_id=member_id,
            source=InvitationEdge.Source.VOUCH,
        )
        for member_id, sponsor_id in Membership.objects.exclude(sponsor_id=None).values_list(
            "pk", "sponsor_id"
        )
        if member_id not in existing and member_id != sponsor_id
    ]
    InvitationEdge.objects.bulk_create(edges, batch_size=500)
    return len(edges)


def branch(incident: Membership) -> Branch:
    inbound = (
        InvitationEdge.objects.filter(invitee_id=incident.pk)
        .values_list("voucher_id", flat=True)
        .first()
    )
    root_id = inbound if inbound is not None else incident.pk
    members = {root_id: BranchMember(root_id, 0, None, None)}
    frontier = [root_id]
    depth = 0
    while frontier:
        depth += 1
        following = []
        for start in range(0, len(frontier), _CHUNK):
            rows = (
                InvitationEdge.objects.filter(voucher_id__in=frontier[start : start + _CHUNK])
                .order_by("invitee_id")
                .values_list("voucher_id", "invitee_id", "source")
            )
            for voucher_id, invitee_id, source in rows:
                # Deduplicate: a cycle or a re-reached member keeps its first position.
                if invitee_id in members:
                    continue
                members[invitee_id] = BranchMember(invitee_id, depth, voucher_id, source)
                following.append(invitee_id)
        frontier = following
    return Branch(
        incident_id=incident.pk,
        root_id=root_id,
        root_relation="direct_voucher" if inbound is not None else "incident",
        members=tuple(members.values()),
    )


def branch_applications(scope: set[int]):
    """Applications revoked with a branch: its members' own, and pending vouches
    by branch members for applicants whose membership is not yet confirmed."""
    users = Membership.objects.filter(pk__in=scope).filter(user__isnull=False).values("user_id")
    unconfirmed = Application.objects.filter(sponsor_id__in=scope).exclude(
        user_id__in=Membership.objects.filter(user__isnull=False).values("user_id")
    )
    return Application.objects.filter(user_id__in=users) | unconfirmed
