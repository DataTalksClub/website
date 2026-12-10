"""Issue the Dapier join-callback service credential; the token goes to stdout once.

Creates (or reuses) the service principal ``service:dapier-slack-member-joins``
with only ``slack_access.ingest_member_joins`` and issues one credential with only
the ``slack.member_joins.ingest`` scope. The raw token is written to stdout and
nowhere else: not to a log, a file, the audit trail or the database (only its
digest is stored). Metadata goes to stderr. ``--revoke-previous`` revokes the
principal's other unrevoked credentials in the same transaction, for rotation.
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
from management_auth.services import (
    SLACK_MEMBER_JOINS_INGEST_SCOPE,
    create_principal,
    normalize_scopes,
)
from management_auth.tokens import encode_secret, generate_token

IDENTITY = "service:dapier-slack-member-joins"
NAME = "Dapier Slack member joins"


class Command(BaseCommand):
    help = "Issue the Dapier Slack join-callback credential and print its token once."

    def add_arguments(self, parser):
        parser.add_argument(
            "--days",
            type=int,
            default=89,
            help="Credential lifetime in days (1-89, default 89). Rotate before expiry.",
        )
        parser.add_argument(
            "--revoke-previous",
            action="store_true",
            help="Revoke this principal's other unrevoked credentials (rotation).",
        )

    def handle(self, *args, **options):
        days = options["days"]
        if not 1 <= days or timedelta(days=days) >= MAX_CREDENTIAL_LIFETIME:
            raise CommandError("--days must be between 1 and 89.")
        app_label, codename = "slack_access", "ingest_member_joins"
        permission = Permission.objects.filter(
            content_type__app_label=app_label, codename=codename
        ).first()
        if permission is None:
            raise CommandError("Run migrations first: the ingest permission is missing.")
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
                    permissions=(permission,),
                )
            elif not principal.is_active:
                raise CommandError("The callback principal is disabled; re-enable it first.")
            else:
                principal.permissions.add(permission)
            scopes = normalize_scopes((SLACK_MEMBER_JOINS_INGEST_SCOPE,), principal=principal)
            revoked = 0
            if options["revoke_previous"]:
                revoked = APICredential.objects.filter(
                    principal=principal, revoked_at__isnull=True
                ).update(revoked_at=now)
            credential = APICredential.objects.create(
                principal=principal,
                name="Dapier website-slack-member-joined",
                prefix=token.prefix,
                secret_digest=encode_secret(token.secret),
                digest_algorithm="pbkdf2_sha256",
                digest_version=1,
                scopes=list(scopes),
                expires_at=now + timedelta(days=days),
            )
            record_audit_event(
                action="slack.member_joins.credential_issued",
                target_type="management.credential",
                target_id=credential.pk,
                target_label=IDENTITY,
                outcome=AuditEvent.Outcome.SUCCEEDED,
                context=AuditWriteContext(actor_ref="management:slack-join-callback-credential"),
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
        self.stdout.write(token.raw)
