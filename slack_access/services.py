"""Transactional application policy, independent of HTML and Slack transport."""

import re
import secrets
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from allauth.account.models import EmailAddress
from community_base.config.crypto import decrypt, encrypt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import DatabaseError, connection, transaction
from django.db.models import Exists, F, OuterRef, Q, Value
from django.db.models.signals import post_save, pre_save
from django.db.models.sql import UpdateQuery
from django.utils import timezone

from accounts.identity_resolution import IDENTITY_ELIGIBLE_STATES, identity_state_eligible
from accounts.identity_values import normalize_account_email
from accounts.studio_authorization import has_explicit_permission
from accounts_ext.models import IdentityState
from management_auth.models import APIPrincipal
from management_auth.services import principal_has_permission

from . import graph, join_codes, moderator_decisions
from .invitation_delivery import invite_digest, issue_invite
from .models import (
    Application,
    Decision,
    InviteDestination,
    JoinFlowAppeal,
    JoinObservation,
    LinkedInEvidence,
    Membership,
    MonitorState,
    RosterMember,
    Suspension,
)


# One lock serializes approval/sponsorship/ban/redemption decisions across web workers.
def _lock():
    # The row exists after the first decision ever made, so lock it in one
    # round trip; only an empty table pays for creating it (intake 1c6399a0).
    try:
        MonitorState.objects.select_for_update().get(key="graph")
    except MonitorState.DoesNotExist:
        MonitorState.objects.get_or_create(key="graph")
        MonitorState.objects.select_for_update().get(key="graph")


def combined_writes():
    """Whether several writes can be one data-modifying ``WITH`` statement.

    PostgreSQL (the deployed engine) runs them; SQLite (tests, local runs)
    keeps the ordinary ORM sequence, as ``request_details.submit`` does.
    """

    return transaction.get_connection().vendor == "postgresql"


def _save_with_decision(instance, update_fields, *, application, actor, action):
    """``instance.save(update_fields=...)`` plus its ``Decision`` row.

    On PostgreSQL the two writes are one statement (a data-modifying ``WITH``
    whose ``INSERT`` selects the application id from the ``UPDATE``), so an
    applicant's button POST spends three primary round trips -- the graph
    lock, the locked read and this write -- instead of four. Elsewhere
    (SQLite tests, local runs) it is the ordinary save and create. The ORM's
    ``pre_save``/``post_save`` signals are sent for both rows either way, so the
    cache invalidators that listen to every write still run.
    """

    if not combined_writes():
        instance.save(update_fields=update_fields)
        Decision.objects.create(application=application, actor=actor, action=action)
        return
    from .application_writes import _insert_from

    model = type(instance)
    alias = connection.alias
    quote = connection.ops.quote_name
    update_fields = frozenset(update_fields)
    pre_save.send(
        sender=model,
        instance=instance,
        raw=False,
        using=alias,
        update_fields=update_fields,
    )
    fields = [model._meta.get_field(name) for name in sorted(update_fields)]
    query = UpdateQuery(model)
    query.add_q(Q(pk=instance.pk))
    query.add_update_fields([(field, None, field.pre_save(instance, False)) for field in fields])
    update_sql, update_params = query.get_compiler(using=alias).as_sql()
    reference = (
        model._meta.pk.column
        if model is Application
        else model._meta.get_field("application").column
    )
    decision = Decision(application_id=application.pk, actor=actor, action=action)
    pre_save.send(sender=Decision, instance=decision, raw=False, using=alias, update_fields=None)
    insert_sql, insert_params = _insert_from(
        decision, source="updated", references={"application_id": "application_ref"}
    )
    sql = (
        f"WITH updated AS ({update_sql} RETURNING {quote(reference)} AS application_ref) "
        f"{insert_sql} RETURNING {quote(Decision._meta.pk.column)}"
    )
    with connection.cursor() as cursor:
        cursor.execute(sql, [*update_params, *insert_params])
        row = cursor.fetchone()
    if row is None:
        # The row is held under the graph lock, so this matches ``save()``'s
        # own refusal for a vanished row.
        raise DatabaseError("Save with update_fields did not affect any rows.")
    decision.pk = row[0]
    decision._state.adding = False
    decision._state.db = alias
    post_save.send(
        sender=model,
        instance=instance,
        created=False,
        update_fields=update_fields,
        raw=False,
        using=alias,
    )
    post_save.send(
        sender=Decision,
        instance=decision,
        created=True,
        update_fields=None,
        raw=False,
        using=alias,
    )


def _write_consent_record(application, values):
    """The consent record in one statement: the request snapshot and its links.

    On PostgreSQL the request's vouch snapshot update and the ``SharedLink``
    rewrite are one data-modifying ``WITH``: the DELETE and the INSERT share
    one snapshot, so a submitted pair that is already stored is neither
    deleted nor (re)inserted -- the unique constraint is not deferrable and
    would see the old row. The consent POST spends the graph lock, the locked
    read and this write -- three primary round trips, as
    ``BUTTON_PRIMARY_BUDGET`` records. Elsewhere (SQLite tests, local runs)
    ``consent`` keeps the ordinary ORM sequence. Historical link kinds the
    vouch page no longer presents stay, and no profile row is written: the
    consent never edits the community profile.
    """

    from . import shared_links
    from .models import SharedLink

    alias = connection.alias
    quote = connection.ops.quote_name
    update = UpdateQuery(Application)
    update.add_q(Q(pk=application.pk))
    update.add_update_values(shared_links._profile_fields(values["about_me"], values))
    app_sql, app_params = update.get_compiler(using=alias).as_sql()
    link_table = quote(SharedLink._meta.db_table)
    link_application = quote(SharedLink._meta.get_field("application").column)
    link_kind = quote(SharedLink._meta.get_field("kind").column)
    link_url = quote(SharedLink._meta.get_field("url").column)
    # Only the kinds the vouch page shows: older requests' historical kinds stay.
    kinds = [str(kind) for kind in shared_links._LINK_FIELDS.values()]
    links = shared_links.submitted_links(values)
    submitted_sql = link_sql = ""
    keep_sql = ""
    link_params: list[str] = []
    if links:
        rows = ", ".join(["(%s, %s)"] * len(links))
        # The DELETE and INSERT share one snapshot, so a submitted pair that is
        # already stored must be neither deleted nor (re)inserted: the unique
        # constraint is not deferrable and would see the old row.
        submitted_sql = f"submitted(kind, url) AS (VALUES {rows}), "
        keep_sql = (
            " AND NOT EXISTS (SELECT 1 FROM submitted s "
            f"WHERE s.kind = {link_table}.{link_kind} AND s.url = {link_table}.{link_url})"
        )
        link_sql = (
            f", linked AS (INSERT INTO {link_table} ({link_application}, {link_kind}, {link_url}) "
            "SELECT app.id, s.kind, s.url FROM app CROSS JOIN submitted s "
            f"ON CONFLICT ({link_application}, {link_kind}, {link_url}) DO NOTHING)"
        )
        link_params = [str(value) for link in links for value in link]
    sql = (
        "WITH "
        f"{submitted_sql}"
        f"app AS ({app_sql} RETURNING {quote(Application._meta.pk.column)} AS id), "
        f"removed AS (DELETE FROM {link_table} WHERE {link_application} = %s "
        f"AND {link_kind} IN ({', '.join(['%s'] * len(kinds))}){keep_sql}){link_sql} "
        f"SELECT {quote(Application._meta.pk.column)} FROM app"
    )
    params = [*link_params, *app_params, application.pk, *kinds]
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    if row is None:
        # The row is held under the graph lock, so a vanished row matches the
        # locked read's own None: the caller has already refused this POST.
        raise DatabaseError("Consent record write did not affect the request row.")


def _standing_fields(email):
    """The account checks shared by standing reads and guarded application writes."""
    return {
        "verified": (
            Exists(
                EmailAddress.objects.filter(user=OuterRef("pk"), email__iexact=email, verified=True)
            )
            if email is not None
            else Value(False)
        ),
        "banned_member": Exists(
            Membership.objects.filter(user=OuterRef("pk"), banned_at__isnull=False)
        ),
        "banned_application": Exists(
            Application.objects.filter(user=OuterRef("pk"), state=Application.State.BANNED)
        ),
        "bad_identity": Exists(
            IdentityState.objects.filter(user=OuterRef("pk")).exclude(
                identity_state__in=IDENTITY_ELIGIBLE_STATES
            )
        ),
    }


def _standing(user, *, include_trusted_membership=False):
    """One-statement verified/banned/identity/joined/application standing for ``user``.

    Folds identity eligibility into the verified/banned aggregate: reading it
    in Python (``identity_state_eligible``) costs a round trip whenever the
    user object does not carry the identity row, e.g. an applicant joined by
    the vouch/redeem services. A missing identity row reads as eligible (the
    legacy default), exactly like ``identity_state_of``; only a row outside
    the eligible states disqualifies. Same order and errors as the helpers
    below; the returned flags let callers reuse the joined-membership answer
    without another read. ``has_application`` lets the apply precheck take
    the idempotent repeat path without a second statement.
    """

    # Mirrors accounts.services.email_verification.is_account_email_verified.
    if getattr(user, "pk", None) is None:
        return {
            "active": False,
            "verified": False,
            "banned": False,
            "bad_identity": False,
            "present_member": False,
            "has_application": False,
            "trusted_member": False,
        }
    from .existing_member import trusted_memberships

    email = normalize_account_email(getattr(user, "email", None))
    row = (
        get_user_model()
        .objects.filter(pk=user.pk)
        .values(
            **_standing_fields(email),
            active=F("is_active"),
            current_email=F("email"),
            present_member=Exists(Membership.objects.filter(user=OuterRef("pk"), present=True)),
            has_application=Exists(Application.objects.filter(user=OuterRef("pk"))),
            trusted_member=Exists(trusted_memberships(OuterRef("pk")))
            if include_trusted_membership
            else Value(False),
        )
        .first()
    )
    return {
        "active": bool(row and row["active"]),
        "verified": bool(
            row and row["verified"] and normalize_account_email(row["current_email"]) == email
        ),
        "banned": bool(row and (row["banned_member"] or row["banned_application"])),
        "bad_identity": bool(row and row["bad_identity"]),
        "present_member": bool(row and row["present_member"]),
        "has_application": bool(row and row["has_application"]),
        "trusted_member": bool(row and row["trusted_member"]),
    }


def _verified(user):
    standing = _standing(user)
    if not standing["active"] or standing["bad_identity"] or not standing["verified"]:
        raise PermissionDenied("A verified active account is required.")


def lock_pending_reminder_recipient(user_id):
    """Keep the current verified address and identity stable until enqueue commits."""
    user = get_user_model().objects.select_for_update().filter(pk=user_id).first()
    if user is None or not user.is_active:
        return None
    identity = IdentityState.objects.select_for_update().filter(user_id=user_id).first()
    if identity is not None and identity.identity_state not in IDENTITY_ELIGIBLE_STATES:
        return None
    email = normalize_account_email(user.email)
    if (
        email
        and EmailAddress.objects.select_for_update()
        .filter(user_id=user_id, email__iexact=email, verified=True)
        .exists()
    ):
        return user, email
    return None


class UnverifiedAccountEmail(PermissionDenied):
    """The account's current email address has not been verified."""


class ActiveSlackMembershipRequired(PermissionDenied):
    """The account has no active, linked membership in the workspace."""


def _verified_unbanned(user, *, include_trusted_membership=False):
    """``_verified`` then ``_unbanned`` in one database read.

    Each member POST paid three sequential primary round trips for these
    checks (verified email, banned membership, banned application); on the
    WireGuard link to the primary that is ~30 ms per request (intake
    1c6399a0). Same checks, same order, same errors as the two helpers.
    Returns the standing flags so callers (the vouch join check) reuse the
    joined-membership answer without another read.
    """

    standing = _standing(user, include_trusted_membership=include_trusted_membership)
    if not standing["active"] or standing["bad_identity"]:
        raise PermissionDenied("A verified active account is required.")
    if not standing["verified"]:
        raise UnverifiedAccountEmail("A verified active account is required.")
    if standing["banned"]:
        raise PermissionDenied("Slack access has been revoked.")
    return standing


def _unbanned(user):
    if Membership.objects.filter(user=user, banned_at__isnull=False).exists():
        raise PermissionDenied("Slack access has been revoked.")
    if Application.objects.filter(user=user, state=Application.State.BANNED).exists():
        raise PermissionDenied("Slack access has been revoked.")


DESTINATION_PERMISSION = "slack_access.manage_invite_destination"


class SlackReviewerDenied(PermissionDenied):
    """The actor failed a review permission or eligibility check."""


def reviewer(user, *, ban=False, permission=None):
    permission = permission or (
        "slack_access.ban_members" if ban else "slack_access.review_applications"
    )
    if isinstance(user, APIPrincipal):
        if (
            not user.is_active
            or not principal_has_permission(user, permission)
            or (
                user.kind == APIPrincipal.Kind.HUMAN
                and (user.user is None or not user.user.is_staff)
            )
        ):
            raise SlackReviewerDenied("Slack review permission is required.")
        return
    has_perm = (
        bool(getattr(user, "_has_explicit_perm", False))
        if getattr(user, "_explicit_perm_checked", None) == permission
        else has_explicit_permission(user, permission)
    )
    identity_ok = (
        True
        if getattr(user, "_identity_eligible_checked", False)
        else identity_state_eligible(user)
    )
    if not user.is_active or not user.is_staff or not identity_ok or not has_perm:
        raise SlackReviewerDenied("Slack review permission is required.")


def _actor_user(actor):
    return actor.user if isinstance(actor, APIPrincipal) else actor


def _suspended_in_slack(member_id):
    return RosterMember.objects.filter(
        membership_id=member_id, slack_state=RosterMember.SlackState.DEACTIVATED
    ).exists()


def appealing(application):
    """The request carries an open join-flow appeal (#670 W4b).

    Such a request is suspended (``banned``) but, unlike an abuse ban, takes the
    same evidence as a pending request: a member vouch or LinkedIn ownership
    evidence. An abuse ban on the same Slack member closes that route.
    """

    if (
        application is None
        or application.state != Application.State.BANNED
        or application.suspension != Suspension.JOIN_FLOW
    ):
        return False
    return (
        JoinFlowAppeal.objects.filter(application=application, state=JoinFlowAppeal.State.OPEN)
        .exclude(
            join__slack_user_id__in=Membership.objects.exclude(
                suspension=Suspension.JOIN_FLOW
            ).values("slack_user_id")
        )
        .exists()
    )


def _locked_application_with_standing(
    user,
    *,
    select_evidence=False,
    include_present_member=False,
    include_has_shared_links=False,
):
    """Lock the caller's ``Application`` with verified/banned standing folded in.

    One primary round trip instead of separate ``_verified_unbanned(user)`` +
    ``Application`` (+ ``LinkedInEvidence`` / ``InviteDestination``) queries.
    """
    email = normalize_account_email(getattr(user, "email", None))
    qs = Application.objects.filter(user=user)
    if select_evidence:
        qs = qs.select_for_update(of=("self",)).select_related("linkedin_evidence")
    else:
        qs = qs.select_for_update()
    annotations: dict[str, Any] = {
        "_email_ok": (
            Exists(
                EmailAddress.objects.filter(
                    user=OuterRef("user_id"), email__iexact=email, verified=True
                )
            )
            if email is not None
            else Value(False)
        ),
        "_banned_member": Exists(
            Membership.objects.filter(user=OuterRef("user_id"), banned_at__isnull=False)
        ),
        "_bad_identity": Exists(
            IdentityState.objects.filter(user=OuterRef("user_id")).exclude(
                identity_state__in=IDENTITY_ELIGIBLE_STATES
            )
        ),
    }
    if include_present_member:
        annotations["_present_member"] = Exists(
            Membership.objects.filter(user=OuterRef("user_id"), present=True)
        )
    if include_has_shared_links:
        from .shared_links import shared_rows_for_outer_ref

        annotations["_has_shared_links"] = Exists(shared_rows_for_outer_ref())
    return qs.annotate(**annotations).first()


def _check_annotated_standing(user, application, *, allow_banned=False):
    """Verify standing from annotations on ``application``, falling back for exact errors."""
    if (
        application is not None
        and user.is_active
        and application._email_ok
        and not application._bad_identity
        and (
            allow_banned
            or (not application._banned_member and application.state != Application.State.BANNED)
        )
    ):
        return
    if allow_banned:
        _verified(user)
    else:
        _verified_unbanned(user)


def _evidence_application(user):
    """The caller's pending request, or one under an open join-flow appeal."""

    application = _locked_application_with_standing(user, select_evidence=True)
    if appealing(application):
        _check_annotated_standing(user, application, allow_banned=True)
        return application
    _check_annotated_standing(user, application, allow_banned=False)
    if application is None or application.state != Application.State.PENDING:
        raise PermissionDenied("Only a pending request can use LinkedIn verification.")
    return application


def active_member(user):
    """The caller's current membership, or the precise reason there is none.

    One statement on the success path: the verified/banned tail rides the
    membership lookup as annotations, exactly like ``current_member``. A
    missing or ineligible row falls back to ``_verified_unbanned`` so the
    error (unverified email, revoked access, no membership) and its order
    stay exactly as before.
    """

    member = (
        moderator_decisions.confirmed_memberships()
        .filter(user=user, suspension="")
        .annotate(
            _email_ok=Exists(
                EmailAddress.objects.filter(
                    user=OuterRef("user_id"),
                    email__iexact=normalize_account_email(getattr(user, "email", None)),
                    verified=True,
                )
            ),
            _bad_identity=Exists(
                IdentityState.objects.filter(user=OuterRef("user_id")).exclude(
                    identity_state__in=IDENTITY_ELIGIBLE_STATES
                )
            ),
            _banned_application=Exists(
                Application.objects.filter(user=OuterRef("user_id"), state=Application.State.BANNED)
            ),
        )
        .select_related("roster_account")
        .first()
    )
    if (
        member is not None
        and user.is_active
        and member._email_ok
        and not member._bad_identity
        and not member._banned_application
    ):
        return member
    _verified_unbanned(user)
    # Verified and unbanned, so the account simply has no current membership.
    raise ActiveSlackMembershipRequired("Verified Slack membership is required.")


class AlreadyInSlack(PermissionDenied):
    """The account is already a current member of the workspace (intake 2955fb98)."""


class ApplicationAlreadyExists(Exception):
    """A replay of the landing form lost the race to an existing application."""


@transaction.atomic
def apply(user, *, sponsor=None):
    """Create or resume the account's one application; it always starts pending.

    Nothing here approves: course enrollment, registrations, events, downloads,
    newsletter signup and partner codes all leave the request on the staff path.
    The applicant's bio and links live on their own profile (``request_details``),
    never on the request; staff review reads them from there.
    """
    application, _created = apply_in_transaction(user, sponsor=sponsor)
    return application


def apply_in_transaction(
    user, *, sponsor=None, vouch_profile_fields=None, new_only=False, attribution=None
):
    """Return the application and whether it was created, under the graph lock.

    A current Slack member is refused with ``AlreadyInSlack``. Policy errors
    occur before the application, decision and evidence writes. Database
    errors must abort the caller's transaction.

    The read-only prechecks (verified/banned standing, sponsor, idempotency,
    membership) run before the graph lock, so a refusal or a repeat submit
    returns without holding it. The lock then covers only the minimal
    authoritative checks and the writes. The fresh standing query sees a ban
    or join that committed while the lock was contended. The sponsor row is
    also locked before a new request can store it.
    """
    from .existing_member import current_member

    if not transaction.get_connection().in_atomic_block:
        raise transaction.TransactionManagementError("Slack application requires a transaction.")
    # Phase 1 (no lock): fail fast. Same checks, same order, same errors as
    # the authoritative pass below, so nothing observable changes.
    standing = _verified_unbanned(user)
    sponsor = _sponsor_or_refuse(sponsor, user, locked=False)
    if standing["has_application"]:
        existing = Application.objects.filter(user=user).first()
        if existing is not None:
            if new_only:
                raise ApplicationAlreadyExists
            return existing, False
    # A current member never enters the queue: no request, decision,
    # evidence, invite or email (read-only roster check, intake 2955fb98).
    # ``_standing`` already checked for any present Membership row; when
    # none exists, ``current_member`` is guaranteed to return ``None``.
    if standing["present_member"] and current_member(user) is not None:
        raise AlreadyInSlack("You are already in DataTalks.Club Slack.")
    # Phase 2 (under the lock): recheck what guards the writes, then write
    # atomically. Every Application is created here, so a plain
    # read-then-insert cannot race and needs no savepoint pair.
    _lock()
    # This statement starts after acquiring the lock, so it sees bans and
    # joins that committed while we waited. Existing requests still get
    # their own row lock before returning to a caller that may update them.
    standing = _verified_unbanned(user, include_trusted_membership=True)
    application = (
        Application.objects.select_for_update().filter(user=user).first()
        if standing["has_application"]
        else None
    )
    if application is None:
        if standing["trusted_member"]:
            raise AlreadyInSlack("You are already in DataTalks.Club Slack.")
        sponsor = _sponsor_or_refuse(sponsor, user, locked=True)
        application = Application.objects.create(
            user=user,
            sponsor=sponsor,
            vouch_key=uuid4() if sponsor is None else None,
            **(vouch_profile_fields or {}),
            **(attribution or {}),
        )
        Decision.objects.create(application=application, actor=user, action="apply")
        _evidence(application, new=True)
        return application, True
    if new_only:
        raise ApplicationAlreadyExists
    return application, False


def invite_sponsor(sponsor_id, user_id):
    """Resolve the member named by a signed invitation, if still usable."""
    return (
        Membership.objects.filter(pk=sponsor_id, present=True, banned_at__isnull=True)
        .exclude(user_id=user_id)
        .first()
    )


def _sponsor_rows(*, locked=False):
    rows = Membership.objects.select_for_update() if locked else Membership.objects
    return rows.annotate(
        _deactivated=Exists(
            RosterMember.objects.filter(
                membership_id=OuterRef("pk"),
                slack_state=RosterMember.SlackState.DEACTIVATED,
            )
        )
    )


def _sponsor_or_refuse(sponsor, user, *, locked):
    """The validated sponsor row, or ``None`` when no invitation carried one.

    ``locked`` re-reads the row under ``SELECT ... FOR UPDATE`` for the
    authoritative pass: a ban or deactivation could land between the
    lock-free precheck and the write, and the new request stores this row.
    A forged key (``Membership.DoesNotExist``) propagates, as before.
    """

    if sponsor is None:
        return None
    sponsor = _sponsor_rows(locked=locked).get(pk=sponsor.pk)
    if (
        sponsor.banned_at
        or not sponsor.present
        or sponsor.user_id == user.pk
        or sponsor._deactivated
    ):
        raise PermissionDenied("Invalid sponsor.")
    return sponsor


class VouchUnavailable(PermissionDenied):
    """The supplied link no longer accepts a vouch."""


def vouch(user, key):
    application = _record_vouch(user, key)
    if application is None:
        raise VouchUnavailable
    return application


@transaction.atomic
def _record_vouch(user, key):
    _lock()
    member = active_member(user)
    if key is None:
        return None
    try:
        application = (
            Application.objects.select_for_update().select_related("user").get(vouch_key=key)
        )
    except Application.DoesNotExist:
        return None
    if application.user_id == user.pk:
        raise PermissionDenied("This request cannot be vouched for.")
    is_appeal = appealing(application)
    if application.sponsor_id is not None or (
        not is_appeal
        and (application.state != Application.State.PENDING or application.joined_at is not None)
    ):
        return None
    application.sponsor = member
    Decision.objects.create(application=application, actor=user, action="vouch")
    if is_appeal:
        application.vouch_key = None
        application.save(update_fields=["sponsor", "vouch_key"])
        return application
    applicant_standing = _verified_unbanned(application.user)
    if application.joined_at or applicant_standing["present_member"]:
        raise PermissionDenied("This applicant has already joined Slack.")
    moderator_decisions.record_approval(application, user, source=Application.VOUCH_APPROVAL)
    issue_invite(application)
    return application


def review(user, application_id, *, approve, reason=""):
    with moderator_decisions.audit_staff_approval_denial():
        return review_in_transaction(user, application_id, approve=approve, reason=reason)


@transaction.atomic
def review_in_transaction(user, application_id, *, approve, reason="", impersonator_id=None):
    """Review a pending application or renewal inside the caller's denial audit."""

    _lock()
    reviewer(user)
    application = (
        Application.objects.select_for_update().select_related("user").get(pk=application_id)
    )
    _verified(application.user)
    if application.state != Application.State.PENDING:
        raise PermissionDenied("This application is no longer pending.")
    actor = _actor_user(user)
    if approve:
        _unbanned(application.user)
        return moderator_decisions.approve_or_confirm(
            application, actor, impersonator_id=impersonator_id
        )
    return moderator_decisions.decline(application, actor, reason=reason)


# --- LinkedIn ownership evidence -------------------------------------------
#
# The route for applicants who do not know a current member. The applicant gets
# a short one-time code bound to their request, publishes it in a public post
# from their own verified LinkedIn profile, and submits the post and profile
# URLs. A reviewer checks the evidence by hand. The code is public by design (it
# is posted on LinkedIn), so it is stored as is; uniqueness binds it to one
# request. It is random, not derived from the row id, so it does not reveal how
# many applications exist. Nothing here approves: staff approval still decides.

#: No 0/O, 1/I/L: the code is read off a screen and typed into a post.
_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_CODE_LENGTH = 6
_LINKEDIN_HOST = re.compile(r"(?:www\.|[a-z]{2}\.)?linkedin\.com\Z")
_PROFILE_PATH = re.compile(r"/in/[A-Za-z0-9%._~-]{3,100}/?\Z")
_POST_PATH = re.compile(
    r"(?:/posts/[A-Za-z0-9%._~-]{3,300}"
    r"|/feed/update/urn:li:(?:activity|share|ugcPost):[0-9]{6,30})/?\Z"
)
LINKEDIN_URL_MAX = 500


#: Collisions in 31**6 (about 887 million) codes are vanishingly rare; the unique
#: constraint on ``LinkedInEvidence.code`` is the backstop if retries run out.
_CODE_ATTEMPTS = 8


def _draw_code():
    return "DTC-" + "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


def _new_code():
    """A random code that no request holds yet; it reveals nothing about row counts.

    Callers hold the graph lock, so the existence check cannot race another mint.
    A stored code is never regenerated: a request keeps the code it was shown.
    """

    for _ in range(_CODE_ATTEMPTS):
        code = _draw_code()
        if not LinkedInEvidence.objects.filter(code=code).exists():
            return code
    return code


def _create_evidence(application):
    """Insert a fresh LinkedInEvidence row in one statement without a pre-SELECT.

    Uses ``INSERT ... ON CONFLICT (code) DO NOTHING RETURNING id`` (portable
    across PostgreSQL and SQLite) so the 1-in-2.8-million code collision check
    never costs a primary round trip or a savepoint inside the graph lock.
    """

    ops = connection.ops
    table = ops.quote_name(LinkedInEvidence._meta.db_table)
    now = timezone.now()
    adapted_now = ops.adapt_datetimefield_value(now)
    sql = (
        f"INSERT INTO {table} "
        "(application_id, code, profile_url, post_url, status, issue, "
        "submitted_at, reviewed_by_id, reviewed_at, created_at) "
        "VALUES (%s, %s, '', '', %s, '', NULL, NULL, NULL, %s) "
        "ON CONFLICT (code) DO NOTHING RETURNING id"
    )
    status = LinkedInEvidence.Status.AWAITING
    for _ in range(_CODE_ATTEMPTS):
        code = _draw_code()
        with connection.cursor() as cursor:
            cursor.execute(sql, [application.pk, code, status, adapted_now])
            row = cursor.fetchone()
        if row is not None:
            evidence = LinkedInEvidence(
                pk=row[0],
                application=application,
                code=code,
                profile_url="",
                post_url="",
                status=status,
                issue="",
                submitted_at=None,
                reviewed_by_id=None,
                reviewed_at=None,
                created_at=now,
            )
            evidence._state.adding = False
            evidence._state.db = connection.alias
            return evidence
    return LinkedInEvidence.objects.create(application=application, code=_new_code())


def _evidence(application, *, new=False):
    """The application's evidence row, created with its one-time code once."""

    if not new:
        if Application.linkedin_evidence.is_cached(application):
            try:
                return application.linkedin_evidence
            except LinkedInEvidence.DoesNotExist:
                return _create_evidence(application)
        evidence = (
            LinkedInEvidence.objects.select_for_update().filter(application=application).first()
        )
        if evidence is not None:
            return evidence
    return _create_evidence(application)


def clean_linkedin_url(value, *, kind):
    """A normalized ``https://…linkedin.com`` URL for a profile or a post.

    ``kind`` is ``"profile"`` (``/in/<name>``) or ``"post"`` (``/posts/…`` or
    ``/feed/update/urn:li:…``). Query strings and fragments (tracking
    parameters) are dropped. Raises ``ValueError`` with an applicant-facing
    message.
    """

    label = "LinkedIn profile URL" if kind == "profile" else "LinkedIn post URL"
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Enter your {label}.")
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError(f"Enter a valid {label}.") from None
    host = (parsed.hostname or "").lower()
    pattern = _PROFILE_PATH if kind == "profile" else _POST_PATH
    if (
        len(value) > LINKEDIN_URL_MAX
        or parsed.scheme != "https"
        or not _LINKEDIN_HOST.fullmatch(host)
        or parsed.username
        or parsed.password
        or port not in (None, 443)
        or not pattern.fullmatch(parsed.path)
    ):
        example = (
            "https://www.linkedin.com/in/your-name/"
            if kind == "profile"
            else "https://www.linkedin.com/posts/… or https://www.linkedin.com/feed/update/…"
        )
        raise ValueError(f"Enter a valid {label}, for example {example}")
    return f"https://{host}{parsed.path}"


@transaction.atomic
def linkedin_code(user):
    """Give the caller's pending request its one-time code (for older requests)."""

    _lock()
    return _evidence(_evidence_application(user))


@transaction.atomic
def submit_linkedin(user, *, post_url, profile_url=""):
    """Record the applicant's LinkedIn evidence for review; a resubmission replaces it.

    The published post URL is required; the claimed profile URL is optional,
    since the reviewer reaches the author's profile from the post (#670 SOP).
    """

    profile_url = (
        clean_linkedin_url(profile_url, kind="profile")
        if isinstance(profile_url, str) and profile_url.strip()
        else ""
    )
    post_url = clean_linkedin_url(post_url, kind="post")
    _lock()
    application = _evidence_application(user)
    evidence = _evidence(application)
    if evidence.status == LinkedInEvidence.Status.VERIFIED:
        raise PermissionDenied("Your LinkedIn evidence is already verified.")
    if (
        evidence.status == LinkedInEvidence.Status.SUBMITTED
        and evidence.profile_url == profile_url
        and evidence.post_url == post_url
    ):
        return evidence  # A repeated submission appends nothing.
    evidence.profile_url = profile_url
    evidence.post_url = post_url
    evidence.status = LinkedInEvidence.Status.SUBMITTED
    evidence.issue = ""
    evidence.submitted_at = timezone.now()
    evidence.reviewed_by = None
    evidence.reviewed_at = None
    _save_with_decision(
        evidence,
        [
            "profile_url",
            "post_url",
            "status",
            "issue",
            "submitted_at",
            "reviewed_by",
            "reviewed_at",
        ],
        application=application,
        actor=user,
        action="linkedin_submit",
    )
    return evidence


LINKEDIN_OUTCOMES = ("verify", "mismatch")
LINKEDIN_REVIEWABLE_STATUSES = (
    LinkedInEvidence.Status.SUBMITTED,
    LinkedInEvidence.Status.MISMATCHED,
)
#: The daily-review SOP (#670): open the post, then its author's profile.
#: Verifying needs every item to pass; the same keys in Studio and the admin API.
LINKEDIN_CHECKLIST = (
    "post_public",
    "author_is_claimed_profile",
    "profile_identity_verified",
    "post_matches_template_and_code",
)


@transaction.atomic
def review_linkedin(user, application_id, *, outcome, issue="", confirmed=False):
    """Record a verdict on submitted or mismatched LinkedIn evidence.

    ``verify`` needs every ``LINKEDIN_CHECKLIST`` item confirmed: the post is
    public; its author is the applicant (it matches the claimed profile if one was
    given, otherwise the reviewer checks the post author's own profile); that
    profile displays LinkedIn identity verification; the post matches the approved
    template with the request code on the final line. ``mismatch``
    keeps the request in review with a reason category the applicant sees,
    and the applicant can resubmit.
    """

    _lock()
    reviewer(user)
    application = (
        Application.objects.select_for_update().select_related("user").get(pk=application_id)
    )
    evidence = LinkedInEvidence.objects.select_for_update().filter(application=application).first()
    return _review_linkedin_locked(
        user, application, evidence, outcome=outcome, issue=issue, confirmed=confirmed
    )


def _review_linkedin_locked(user, application, evidence, *, outcome, issue, confirmed):
    if application.state != Application.State.PENDING and not appealing(application):
        raise PermissionDenied("This application is no longer pending.")
    if evidence is None or evidence.status not in LINKEDIN_REVIEWABLE_STATUSES:
        raise PermissionDenied("No LinkedIn evidence is awaiting review.")
    send_correction = False
    if outcome == "verify":
        if confirmed is not True:
            raise ValueError("Confirm every checklist item before verifying.")
        evidence.status = LinkedInEvidence.Status.VERIFIED
        evidence.issue = ""
    elif outcome == "mismatch":
        if issue not in LinkedInEvidence.Issue.values:
            raise ValueError("Choose what is wrong with the evidence.")
        send_correction = application.state == Application.State.PENDING and (
            evidence.status != LinkedInEvidence.Status.MISMATCHED or evidence.issue != issue
        )
        evidence.status = LinkedInEvidence.Status.MISMATCHED
        evidence.issue = issue
    else:
        raise ValueError("Choose verify or mismatch.")
    if send_correction:
        _verified(application.user)
    return moderator_decisions.save_linkedin_review(
        application, evidence, _actor_user(user), outcome=outcome, send_correction=send_correction
    )


# --- The site-owned DTC invite -------------------------------------------------
#
# One account-bound, single-use invite per approval, valid for
# ``DTC_INVITE_LIFETIME`` (24 hours) from issue. The same invite is reachable
# from the emailed link (which carries the opaque token) and from the signed-in
# request page (which needs no token: the session is the binding). Only the
# SHA-256 digest is stored. This is unrelated to the upstream Slack destination,
# whose lifecycle is managed in Slack and whose value lives in ``InviteDestination``.


def _own_application_for_update(user, *, include_present_member=False):
    application = _locked_application_with_standing(
        user,
        include_present_member=include_present_member,
    )
    _check_annotated_standing(user, application, allow_banned=False)
    if application is None:
        raise PermissionDenied("No Slack application exists.")
    return application


def _approved_application(user):
    application = _own_application_for_update(user)
    if application.state != Application.State.APPROVED:
        raise PermissionDenied("This invitation is unavailable or already used.")
    return application


@transaction.atomic
def request_manual_renewal(user):
    _lock()
    application = _own_application_for_update(user, include_present_member=True)
    if application.awaiting_manual_renewal:
        return application
    if not application.can_request_manual_renewal:
        raise PermissionDenied("Only an expired, unused vouch invitation can enter manual review.")
    if application.joined_at or application._present_member:
        raise PermissionDenied("This applicant has already joined Slack.")
    application.state = Application.State.PENDING
    application.redirect_digest = ""
    _save_with_decision(
        application,
        ["state", "redirect_digest"],
        application=application,
        actor=user,
        action="request_vouch_renewal",
    )
    return application


@transaction.atomic
def reissue(user):
    """Replace an expired, unused invite while the approval still stands.

    The old token stops working. An invite that is still active is kept, so a
    repeated submission is harmless. A used invite is never reset here. No
    email is sent: the approval email is one per approval; the new invite is
    on the request page.
    """

    _lock()
    application = _approved_application(user)
    if application.approval_source in {Application.VOUCH_APPROVAL, Application.VOUCH_RENEWAL}:
        raise PermissionDenied("This invitation cannot be reissued from the request page.")
    if application.approval_source == Application.JOIN_CODE:
        # A join code's invitations are time-boxed and capped (join_codes): the
        # applicant re-enters the code on its page, which rechecks both, so a
        # lapsed seat or a revoked code cannot be refreshed from here.
        raise PermissionDenied("Enter your join code again to get a new invitation.")
    status = application.invite_status()
    if status == "used":
        raise PermissionDenied("This invitation was already used.")
    if status == "expired":
        # ``mint_invite``'s fields, saved with the decision in one statement.
        application.redirect_digest = invite_digest(secrets.token_urlsafe(32))
        application.redirect_issued_at = timezone.now()
        _save_with_decision(
            application,
            ["redirect_digest", "redirect_issued_at"],
            application=application,
            actor=user,
            action="reissue",
        )
    return application


@transaction.atomic
def request_invite_review(user):
    """Ask a reviewer to follow up on a consumed invite that did not join.

    The application stays APPROVED with its digest, consumption, sponsor and
    code reservation untouched: this only records an idempotent audit
    ``Decision`` under the graph lock. Eligible only for an unbanned, verified
    owner whose application is approved, not joined, not present in the
    current roster, and whose invite was actually consumed.
    """

    _lock()
    application = _own_application_for_update(user, include_present_member=True)
    if application.state != Application.State.APPROVED:
        raise PermissionDenied("Only an approved application can request an invite review.")
    if application.joined_at or application._present_member:
        raise PermissionDenied("This applicant has already joined Slack.")
    if not application.redirect_consumed_at:
        raise PermissionDenied("Only a used invitation can be reviewed.")
    if application.invite_review_requested:
        return application
    Decision.objects.create(
        application=application,
        actor=user,
        action="request_invite_review",
    )
    return application


def _consume(application, user, *, digest=None):
    """Record that the bound account asked for its Slack invitation.

    Nothing here leads to Slack. A shared Slack invite link admits anyone who
    holds it, and a redirect shows it to the browser, so it can be copied and
    passed on: it cannot bind a join to the approved application (owner rule,
    25 December 2026). The only Slack invitation tied to one person is the one
    Slack emails to one address, and on the Free plan only a workspace admin
    can send it, by hand. So the confirmed click of the signed-in, approved
    account opens one request for exactly that: an operator invites the
    account's email address in Slack (``invite_recovery`` lists the open
    requests), and the join report closes it when that address joins.

    ``redirect_consumed_at`` is the time of the first confirmation. A repeat
    click writes nothing while the request is open.
    """

    if (
        not application.redirect_digest
        or (digest is not None and not secrets.compare_digest(digest, application.redirect_digest))
        or application.invite_status() != "active"
    ):
        raise PermissionDenied("This invitation is unavailable, expired or already used.")
    # A first confirmation cannot have a request yet, so it skips that read.
    first = application.redirect_consumed_at is None
    if first:
        application.redirect_consumed_at = timezone.now()
        _save_with_decision(
            application,
            ["redirect_consumed_at"],
            application=application,
            actor=user,
            action="redeem",
        )
    if first or not application.invite_review_requested:
        Decision.objects.create(application=application, actor=user, action="request_invite_review")
    return application


@transaction.atomic
def redeem(user, token):
    """Confirm the emailed invite: approval, ban, identity and expiry rechecked."""

    _lock()
    return _consume(_approved_application(user), user, digest=invite_digest(token))


@transaction.atomic
def redeem_current(user):
    """Confirm the same invite from the signed-in request page."""

    _lock()
    return _consume(_approved_application(user), user)


# --- The upstream Slack destination -------------------------------------------


def _valid_destination(value):
    try:
        parsed = urlsplit(value)
        return (
            isinstance(value, str)
            and len(value) <= 2000
            and parsed.scheme == "https"
            and parsed.hostname == "join.slack.com"
            and parsed.path.startswith("/t/")
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
            and parsed.port in (None, 443)
        )
    except (TypeError, ValueError):
        return False


def _resolve_destination(ciphertext):
    if ciphertext is not None:
        try:
            value = decrypt(ciphertext)
        except ImproperlyConfigured:
            value = ""
    else:
        value = getattr(settings, "SLACK_INVITE_URL", "")
    if not _valid_destination(value):
        raise ValueError("Slack invitation is not configured. Please contact the community team.")
    return value


def destination():
    """The upstream Slack invite, resolved only at the server boundary.

    The protected Studio value wins; the ``SLACK_INVITE_URL`` environment value
    applies only when no Studio value was ever set. An unreadable or invalid
    value fails closed.
    """

    stored = InviteDestination.objects.filter(key="slack-invite").first()
    return _resolve_destination(stored.ciphertext if stored is not None else None)


def destination_status():
    """What an operator may see: configured or not, and who rotated it when."""

    stored = (
        InviteDestination.objects.filter(key="slack-invite").select_related("rotated_by").first()
    )
    if stored is None:
        return {
            "source": "environment"
            if _valid_destination(getattr(settings, "SLACK_INVITE_URL", ""))
            else "missing",
            "rotated_at": None,
            "rotated_by_id": None,
        }
    try:
        readable = _valid_destination(decrypt(stored.ciphertext))
    except ImproperlyConfigured:
        readable = False
    return {
        "source": "studio" if readable else "unreadable",
        "rotated_at": stored.rotated_at,
        "rotated_by_id": stored.rotated_by_id,
    }


@transaction.atomic
def rotate_destination(actor, value):
    """Store a new upstream invite, encrypted. The value is never returned."""

    if not isinstance(value, str) or not _valid_destination(value.strip()):
        raise ValueError("Enter an https://join.slack.com/t/... invitation link.")
    stored, _ = InviteDestination.objects.select_for_update().get_or_create(
        key="slack-invite",
        defaults={"ciphertext": "", "rotated_at": timezone.now()},
    )
    stored.ciphertext = encrypt(value.strip())
    stored.rotated_at = timezone.now()
    stored.rotated_by = _actor_user(actor)
    stored.save()
    return stored


def ban_scope(member_id):
    """The incident's branch: direct voucher (or the incident) and every descendant."""
    return graph.branch(Membership.objects.get(pk=member_id)).membership_ids


@transaction.atomic
def ban(user, member_id):
    """Explicit site moderation of one incident's branch (see ``graph.branch``).

    This does not call Slack. Monitoring never invokes this service.
    """
    _lock()
    reviewer(user, ban=True)
    affected = ban_scope(member_id)
    now = timezone.now()
    Membership.objects.filter(pk__in=affected, banned_at__isnull=True).update(banned_at=now)
    # A moderation ban supersedes a join-flow suspension: its appeal route closes.
    Membership.objects.filter(pk__in=affected).update(suspension=Suspension.ABUSE)
    # The queryset ``update()`` calls send no signal (the application saves
    # below do): bump the banned learners explicitly.
    from courses.services.learner_state import bump_learner_state

    bump_learner_state(
        user_ids=Membership.objects.filter(pk__in=affected).values_list("user_id", flat=True)
    )
    for application in graph.branch_applications(affected).distinct():
        application.state = Application.State.BANNED
        application.suspension = Suspension.ABUSE
        application.redirect_digest = ""
        application.vouch_key = None
        application.save(update_fields=["state", "suspension", "redirect_digest", "vouch_key"])
        Decision.objects.create(
            application=application, actor=_actor_user(user), action="ban_cascade"
        )
    return len(affected)


@transaction.atomic
def observe_join(slack_user_id, email="", inviter_slack_id="", joined_at=None, historical=False):
    _lock()
    existing = JoinObservation.objects.filter(slack_user_id=slack_user_id).first()
    if existing:
        if inviter_slack_id and not existing.inviter_slack_id:
            existing.inviter_slack_id = inviter_slack_id
            existing.save(update_fields=["inviter_slack_id"])
    # Email ambiguity never grants membership or invalidates another account's link.
    addresses = (
        list(
            EmailAddress.objects.filter(email__iexact=email, verified=True).select_related("user")[
                :2
            ]
        )
        if email
        else []
    )
    person = addresses[0].user if len(addresses) == 1 else None
    ambiguous = len(addresses) > 1
    if (
        person
        and Membership.objects.filter(user=person).exclude(slack_user_id=slack_user_id).exists()
    ):
        person = None
        ambiguous = True
    application = Application.objects.filter(user=person).first() if person else None
    classification = "historical" if historical else ("outside_flow" if email else "unknown")
    if not historical and ambiguous:
        classification = "unknown"
    if not historical and application and application.state == Application.State.APPROVED:
        if joined_at is not None:
            classification = (
                "website_approved" if application.approved_at <= joined_at else "outside_flow"
            )
        else:
            # Polling alone cannot prove whether approval preceded the actual Slack join.
            classification = "unknown"
    member, _ = Membership.objects.get_or_create(slack_user_id=slack_user_id)
    if person and not Membership.objects.filter(user=person).exclude(pk=member.pk).exists():
        member.user = person
        if (
            application
            and application.state in {Application.State.APPROVED, Application.State.JOINED}
            and member.sponsor_id is None
        ):
            member.sponsor = application.sponsor
        member.save()
        graph.record_confirmed_vouch(member, application)
    if application:
        application.joined_at = application.joined_at or joined_at or timezone.now()
        application.redirect_digest = ""
        if application.vouch_key is not None and not appealing(application):
            application.vouch_key = None
        if application.state == Application.State.APPROVED:
            application.state = Application.State.JOINED
        application.save(update_fields=["joined_at", "redirect_digest", "state", "vouch_key"])
    if (
        not historical
        and application is not None
        and application.join_code_id is not None
        and application.state == Application.State.JOINED
    ):
        # A genuine join finalizes the application's join-code seat in this
        # same transaction: the deduction commits and rolls back with the
        # join, and a redelivered event cannot deduct twice (``joins``
        # returns the stored row before ``observe_join`` runs). Requests
        # approved on another route carry no code and skip this; so do a
        # historical baseline import, an ambiguous identity (``application``
        # is ``None``) and an unapproved request (state is not ``joined``).
        join_codes.confirm_code_join(application=application)
    if existing:
        if application and existing.application_id is None:
            existing.application = application
            existing.save(update_fields=["application"])
        return existing
    return JoinObservation.objects.create(
        slack_user_id=slack_user_id,
        inviter_slack_id=inviter_slack_id,
        classification=classification,
        application=application,
        joined_at=joined_at,
    )
