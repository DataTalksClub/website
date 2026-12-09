"""Transactional application policy, independent of HTML and Slack transport."""

import hashlib
import secrets
from datetime import UTC
from urllib.parse import urlsplit

from allauth.account.models import EmailAddress
from community_base.config.crypto import decrypt, encrypt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.urls import reverse
from django.utils import timezone

from accounts.identity_resolution import identity_state_eligible
from accounts.identity_values import normalize_account_email
from accounts.services.email_verification import is_account_email_verified
from accounts.studio_authorization import has_explicit_permission
from management_auth.models import APIPrincipal
from management_auth.services import principal_has_permission

from .models import (
    Application,
    Decision,
    InviteDestination,
    JoinObservation,
    Membership,
    MonitorState,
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


def _verified(user):
    if (
        not user.is_active
        or not identity_state_eligible(user)
        or not is_account_email_verified(user, user.email)
    ):
        raise PermissionDenied("A verified active account is required.")


def _verified_unbanned(user):
    """``_verified`` then ``_unbanned`` in one database read.

    Each member POST paid three sequential primary round trips for these
    checks (verified email, banned membership, banned application); on the
    WireGuard link to the primary that is ~30 ms per request (intake
    1c6399a0). Same checks, same order, same errors as the two helpers.
    """

    if not user.is_active or not identity_state_eligible(user):
        raise PermissionDenied("A verified active account is required.")
    # Mirrors accounts.services.email_verification.is_account_email_verified.
    email = normalize_account_email(user.email) if getattr(user, "pk", None) else None
    if email is None:
        raise PermissionDenied("A verified active account is required.")
    standing = (
        get_user_model()
        .objects.filter(pk=user.pk)
        .values(
            verified=Exists(
                EmailAddress.objects.filter(user=OuterRef("pk"), email__iexact=email, verified=True)
            ),
            banned_member=Exists(
                Membership.objects.filter(user=OuterRef("pk"), banned_at__isnull=False)
            ),
            banned_application=Exists(
                Application.objects.filter(user=OuterRef("pk"), state=Application.State.BANNED)
            ),
        )
        .first()
    )
    if not standing or not standing["verified"]:
        raise PermissionDenied("A verified active account is required.")
    if standing["banned_member"] or standing["banned_application"]:
        raise PermissionDenied("Slack access has been revoked.")


def _unbanned(user):
    if Membership.objects.filter(user=user, banned_at__isnull=False).exists():
        raise PermissionDenied("Slack access has been revoked.")
    if Application.objects.filter(user=user, state=Application.State.BANNED).exists():
        raise PermissionDenied("Slack access has been revoked.")


DESTINATION_PERMISSION = "slack_access.manage_invite_destination"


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
            raise PermissionDenied("Slack review permission is required.")
        return
    if (
        not user.is_active
        or not user.is_staff
        or not identity_state_eligible(user)
        or not has_explicit_permission(user, permission)
    ):
        raise PermissionDenied("Slack review permission is required.")


def _actor_user(actor):
    return actor.user if isinstance(actor, APIPrincipal) else actor


def active_member(user):
    _verified_unbanned(user)
    member = Membership.objects.filter(user=user, banned_at__isnull=True, present=True).first()
    if member is None:
        raise PermissionDenied("Verified Slack membership is required.")
    return member


def _approve(application, actor):
    _unbanned(application.user)
    if application.state != Application.State.PENDING:
        raise PermissionDenied("This application is no longer pending.")
    if application.sponsor_id and (
        application.sponsor.banned_at or not application.sponsor.present
    ):
        raise PermissionDenied("Sponsor access has been revoked.")
    application.state = Application.State.APPROVED
    application.approval_source = "staff"
    application.approved_by = _actor_user(actor)
    application.approved_at = timezone.now()
    application.save()
    Decision.objects.create(
        application=application, actor=_actor_user(actor), action="approve_staff"
    )
    return application


@transaction.atomic
def apply(user, *, who, work, what, sponsor=None):
    """Create or resume the account's one application; it always starts pending.

    Nothing here approves: course enrollment, registrations, events, downloads,
    newsletter signup and partner codes all leave the request on the staff path.
    """

    _lock()
    _verified_unbanned(user)
    if any(not isinstance(v, str) or not v.strip() for v in (who, work, what)):
        raise ValueError("All questionnaire answers are required.")
    if len(who) > 500 or len(work) > 500 or len(what) > 2000:
        raise ValueError("Questionnaire answer too long.")
    if sponsor is not None:
        sponsor = Membership.objects.select_for_update().get(pk=sponsor.pk)
        if sponsor.banned_at or not sponsor.present or sponsor.user_id == user.pk:
            raise PermissionDenied("Invalid sponsor.")
    # Every Application is created here, under the graph lock, so a plain
    # read-then-insert cannot race and needs no savepoint pair.
    application = Application.objects.filter(user=user).first()
    if application is None:
        application = Application.objects.create(
            user=user,
            who=who.strip(),
            work=work.strip(),
            what=what.strip(),
            sponsor=sponsor,
        )
        Decision.objects.create(application=application, actor=user, action="apply")
    return application


@transaction.atomic
def vouch(user, key):
    _lock()
    member = active_member(user)
    application = Application.objects.select_for_update().get(vouch_key=key)
    if application.user_id == user.pk or application.state != Application.State.PENDING:
        raise PermissionDenied("This request cannot be vouched for.")
    if application.sponsor_id and application.sponsor_id != member.pk:
        raise PermissionDenied("An accountable sponsor is already recorded.")
    if application.sponsor_id == member.pk:
        return application
    application.sponsor = member
    application.save(update_fields=["sponsor"])
    Decision.objects.create(application=application, actor=user, action="vouch")
    return application


@transaction.atomic
def review(user, application_id, *, approve):
    """Staff decision. Approval mints the DTC invite and emails it once.

    The application leaves ``pending`` exactly once, so a replayed or repeated
    approval is refused before a second invite or email can be produced.
    """

    _lock()
    reviewer(user)
    application = (
        Application.objects.select_for_update().select_related("user").get(pk=application_id)
    )
    _verified(application.user)
    if approve:
        if not application.sponsor_id:
            raise PermissionDenied("A member invitation or vouch is required.")
        _approve(application, user)
        _email_invite(application, _mint(application))
        return application
    if application.state != Application.State.PENDING:
        raise PermissionDenied("This application is no longer pending.")
    application.state = Application.State.REJECTED
    application.redirect_digest = ""
    application.save()
    Decision.objects.create(application=application, actor=_actor_user(user), action="reject")
    return application


# --- The site-owned DTC invite -------------------------------------------------
#
# One account-bound, single-use invite per approval, valid for
# ``DTC_INVITE_LIFETIME`` (24 hours) from issue. The same invite is reachable
# from the emailed link (which carries the opaque token) and from the signed-in
# request page (which needs no token: the session is the binding). Only the
# SHA-256 digest is stored. This is unrelated to the upstream Slack destination,
# whose lifecycle is managed in Slack and whose value lives in ``InviteDestination``.


def _digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _mint(application):
    token = secrets.token_urlsafe(32)
    application.redirect_digest = _digest(token)
    application.redirect_issued_at = timezone.now()
    application.save(update_fields=["redirect_digest", "redirect_issued_at"])
    return token


def _email_invite(application, token):
    """Record the one approval email; the raw token exists only in this message."""

    from course_management.package_mail import (
        PURPOSE_SLACK_ACCESS,
        mail_idempotency_key,
        send_package_mail,
    )

    site = str(settings.COMMUNITY_BASE["SITE_URL"]).rstrip("/")
    expires_at = application.invite_expires_at.astimezone(UTC)
    send_package_mail(
        purpose=PURPOSE_SLACK_ACCESS,
        to=application.user.email,
        context={
            "invite_url": f"{site}{reverse('slack-access:redeem', args=[token])}",
            "request_url": f"{site}{reverse('slack-access:application')}",
            "expires_at": f"{expires_at.day} {expires_at:%B %Y, %H:%M} UTC",
        },
        idempotency_key=mail_idempotency_key(
            PURPOSE_SLACK_ACCESS, "approval", str(application.public_id)
        ),
        category="account",
        user=application.user,
    )


def _approved_application(user):
    """The caller's own approved application, rechecking identity and bans."""

    _verified_unbanned(user)
    application = Application.objects.select_for_update().filter(user=user).first()
    if application is None:
        raise PermissionDenied("No Slack application exists.")
    if application.state != Application.State.APPROVED:
        raise PermissionDenied("This invitation is unavailable or already used.")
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
    status = application.invite_status()
    if status == "used":
        raise PermissionDenied("This invitation was already used.")
    if status == "expired":
        _mint(application)
        Decision.objects.create(application=application, actor=user, action="reissue")
    return application


def _consume(application, user, *, digest=None):
    if (
        application.redirect_consumed_at
        or not application.redirect_digest
        or (digest is not None and not secrets.compare_digest(digest, application.redirect_digest))
        or application.invite_status() != "active"
    ):
        raise PermissionDenied("This invitation is unavailable, expired or already used.")
    target = destination()  # Fail closed, without consuming, when unconfigured.
    application.redirect_consumed_at = timezone.now()
    application.redirect_digest = ""
    application.save(update_fields=["redirect_consumed_at", "redirect_digest"])
    Decision.objects.create(application=application, actor=user, action="redeem")
    return target


@transaction.atomic
def redeem(user, token):
    """Consume the emailed invite: approval, ban, identity and expiry rechecked."""

    _lock()
    application = _approved_application(user)
    return _consume(application, user, digest=_digest(token))


@transaction.atomic
def redeem_current(user):
    """Consume the same invite from the signed-in request page."""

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


def destination():
    """The upstream Slack invite, resolved only at the server boundary.

    The protected Studio value wins; the ``SLACK_INVITE_URL`` environment value
    applies only when no Studio value was ever set. An unreadable or invalid
    value fails closed.
    """

    stored = InviteDestination.objects.filter(key="slack-invite").first()
    if stored is not None:
        try:
            value = decrypt(stored.ciphertext)
        except ImproperlyConfigured:
            value = ""
    else:
        value = getattr(settings, "SLACK_INVITE_URL", "")
    if not _valid_destination(value):
        raise ValueError("Slack invitation is not configured. Please contact the community team.")
    return value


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
    root = Membership.objects.get(pk=member_id)
    affected = {root.pk}
    frontier = affected
    while frontier:
        # The application edge already records responsibility before a later roster poll
        # binds the invitee's Membership. Traverse both durable edges in both directions.
        parents = set(
            Membership.objects.filter(pk__in=frontier)
            .exclude(sponsor_id=None)
            .values_list("sponsor_id", flat=True)
        )
        users = Membership.objects.filter(pk__in=frontier).values_list("user_id", flat=True)
        parents.update(
            Application.objects.filter(user_id__in=users)
            .exclude(sponsor_id=None)
            .values_list("sponsor_id", flat=True)
        )
        children = set(
            Membership.objects.filter(sponsor_id__in=frontier).values_list("pk", flat=True)
        )
        application_users = Application.objects.filter(sponsor_id__in=frontier).values_list(
            "user_id", flat=True
        )
        children.update(
            Membership.objects.filter(user_id__in=application_users).values_list("pk", flat=True)
        )
        frontier = (parents | children) - affected
        affected.update(frontier)
    return affected


@transaction.atomic
def ban(user, member_id):
    """Explicit site moderation: ban accountable ancestors and all their descendants.

    This does not call Slack. Monitoring never invokes this service.
    """
    _lock()
    reviewer(user, ban=True)
    affected = ban_scope(member_id)
    now = timezone.now()
    Membership.objects.filter(pk__in=affected, banned_at__isnull=True).update(banned_at=now)
    users = Membership.objects.filter(pk__in=affected).values_list("user_id", flat=True)
    applications = Application.objects.filter(user_id__in=users) | Application.objects.filter(
        sponsor_id__in=affected
    )
    for application in applications.distinct():
        application.state = Application.State.BANNED
        application.redirect_digest = ""
        application.save(update_fields=["state", "redirect_digest"])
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
    if application:
        application.joined_at = application.joined_at or joined_at or timezone.now()
        application.redirect_digest = ""
        if application.state == Application.State.APPROVED:
            application.state = Application.State.JOINED
        application.save(update_fields=["joined_at", "redirect_digest", "state"])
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
