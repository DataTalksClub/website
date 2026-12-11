"""Issue the Moderator's read-only invitation-lineage credential; the token goes to a private file.

Creates (or reuses) the service principal ``service:slack-moderation-lineage`` and issues
one credential carrying only the ``slack.branches.preview`` scope: a read of one member's
invitation branch and lineage. It cannot suspend a branch or record a Slack status, and it
is not the ``service:development-automation`` identity. Holding that read scope needs the
Slack moderation permission on the principal; the credential's own scope list is what limits
it to the read.

The raw token is written once to ``--token-file`` (created exclusively, mode 0600) and
nowhere else: not stdout, not a log, not the audit trail, not the database (only its digest
is stored). Metadata goes to stderr. ``--revoke-previous`` revokes the principal's other
unrevoked credentials in the same transaction, for rotation.
"""

import os
from datetime import timedelta
from pathlib import Path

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

IDENTITY = "service:slack-moderation-lineage"
NAME = "Slack Moderator lineage read"
SCOPE = "slack.branches.preview"


class Command(BaseCommand):
    help = "Issue the Slack Moderator read-only lineage credential into a private token file."

    def add_arguments(self, parser):
        parser.add_argument(
            "--token-file",
            required=True,
            help="New file (must not exist, mode 0600) that receives the raw token.",
        )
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
        path = Path(options["token_file"])
        if not path.parent.is_dir() or path.exists():
            raise CommandError("--token-file must be a new file in an existing directory.")
        permission = Permission.objects.filter(
            content_type__app_label="slack_access", codename="ban_members"
        ).first()
        if permission is None:
            raise CommandError("Run migrations first: the Slack moderation permission is missing.")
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
                raise CommandError("The lineage principal is disabled; re-enable it first.")
            else:
                principal.permissions.add(permission)
            scopes = normalize_scopes((SCOPE,), principal=principal)
            # Write the secret before committing: a failed write rolls the credential back.
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except OSError as error:
                raise CommandError(f"Cannot create the token file: {error.strerror}.") from None
            try:
                with os.fdopen(descriptor, "w") as handle:
                    handle.write(token.raw)
                    handle.flush()
                    os.fsync(handle.fileno())
                revoked = 0
                if options["revoke_previous"]:
                    revoked = APICredential.objects.filter(
                        principal=principal, revoked_at__isnull=True
                    ).update(revoked_at=now)
                credential = APICredential.objects.create(
                    principal=principal,
                    name="Slack Moderator lineage read",
                    prefix=token.prefix,
                    secret_digest=encode_secret(token.secret),
                    digest_algorithm="pbkdf2_sha256",
                    digest_version=1,
                    scopes=list(scopes),
                    expires_at=now + timedelta(days=days),
                )
                record_audit_event(
                    action="slack.moderation_lineage.credential_issued",
                    target_type="management.credential",
                    target_id=credential.pk,
                    target_label=IDENTITY,
                    outcome=AuditEvent.Outcome.SUCCEEDED,
                    context=AuditWriteContext(actor_ref="management:slack-moderation-lineage"),
                    metadata={
                        "revoked_previous": revoked,
                        "expires_at": credential.expires_at.isoformat(),
                    },
                )
            except BaseException:
                path.unlink(missing_ok=True)
                raise
        self.stderr.write(
            f"principal_id={principal.pk} credential_id={credential.pk} "
            f"scopes={','.join(scopes)} expires_at={credential.expires_at.isoformat()} "
            f"revoked_previous={revoked} token_file={path}"
        )
