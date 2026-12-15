"""Issue DataOps' livestream credential; the token goes to stdout once.

Creates (or reuses) the service principal ``service:dataops-event-livestream``
holding only the two event permissions the livestream capabilities check, and
issues one credential with ``events.livestream.read``, ``.write``, ``.retry``
plus the isolated rehearsal scopes (create/read/finish/cleanup). The raw token is
written to stdout and nowhere else (only its digest is stored); metadata goes
to stderr. Pipe stdout straight into the DataOps team store, for example::

    manage.py livestream_dataops_credential | dataops secrets set \\
        website-production.orin-dtc-livestream-token \\
        --field url=https://datatalks.club --field token

``--revoke-previous`` revokes the principal's other unrevoked credentials in
the same transaction, for rotation.
"""

from datetime import timedelta

from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core.audit import AuditWriteContext, record_audit_event
from core.models import AuditEvent
from management_auth.constants import MAX_CREDENTIAL_LIFETIME
from management_auth.models import APICredential, APIPrincipal
from management_auth.services import create_principal, normalize_scopes
from management_auth.tokens import encode_secret, generate_token

IDENTITY = "service:dataops-event-livestream"
NAME = "DataOps event livestream"
PERMISSIONS = (
    ("event_registrants", "view_event_admin"),
    ("event_registrants", "manage_events"),
)
SCOPES = (
    "events.livestream.read",
    "events.livestream.write",
    "events.livestream.retry",
    "events.livestream.rehearsals.create",
    "events.livestream.rehearsals.read",
    "events.livestream.rehearsals.finish",
    "events.livestream.rehearsals.cleanup",
)


class Command(BaseCommand):
    help = "Issue the DataOps livestream credential and print its token once."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=89, help="Lifetime in days (1-89).")
        parser.add_argument(
            "--revoke-previous",
            action="store_true",
            help="Revoke this principal's other unrevoked credentials (rotation).",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if not 1 <= days or timedelta(days=days) >= MAX_CREDENTIAL_LIFETIME:
            raise CommandError("--days must be between 1 and 89.")
        permissions = []
        for app_label, codename in PERMISSIONS:
            permission = Permission.objects.filter(
                content_type__app_label=app_label, codename=codename
            ).first()
            if permission is None:
                raise CommandError(f"Run migrations first: {app_label}.{codename} is missing.")
            permissions.append(permission)
        now = timezone.now()
        token = generate_token()
        with transaction.atomic():
            principal = APIPrincipal.objects.filter(
                kind=APIPrincipal.Kind.SERVICE, identity_snapshot=IDENTITY
            ).first()
            if principal is None:
                principal = create_principal(
                    kind=APIPrincipal.Kind.SERVICE,
                    name=NAME,
                    identity_snapshot=IDENTITY,
                    permissions=tuple(permissions),
                )
            elif not principal.is_active:
                raise CommandError("The DataOps livestream principal is disabled.")
            else:
                principal.permissions.add(*permissions)
            scopes = normalize_scopes(SCOPES, principal=principal)
            revoked = 0
            if options["revoke_previous"]:
                revoked = APICredential.objects.filter(
                    principal=principal, revoked_at__isnull=True
                ).update(revoked_at=now)
            credential = APICredential.objects.create(
                principal=principal,
                name="DataOps website-livestream",
                prefix=token.prefix,
                secret_digest=encode_secret(token.secret),
                digest_algorithm="pbkdf2_sha256",
                digest_version=1,
                scopes=list(scopes),
                expires_at=now + timedelta(days=days),
            )
            record_audit_event(
                action="events.livestream.credential_issued",
                target_type="management.credential",
                target_id=credential.pk,
                target_label=IDENTITY,
                outcome=AuditEvent.Outcome.SUCCEEDED,
                context=AuditWriteContext(actor_ref="management:livestream-dataops-credential"),
                metadata={
                    "revoked_previous": revoked,
                    "expires_at": credential.expires_at.isoformat(),
                },
            )
        self.stderr.write(
            f"principal_id={principal.pk} credential_id={credential.pk} "
            f"scopes={','.join(scopes)} expires_at={credential.expires_at.isoformat()} "
            f"revoked_previous={revoked}"
        )
        # The only place the raw token ever appears.
        self.stdout.write(token.raw, ending="")
