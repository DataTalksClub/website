"""Issue the DataOps Academy-report credential; the token goes to a private file.

Creates (or reuses) the service principal ``service:dataops-academy-report``
holding ``courses.view_course`` (the permission the ``academy.report``
capability checks) and issues one credential scoped to ``academy.report`` only:
a read of page-view counters and signup counts, never an address.  The raw
token is written once to ``--token-file`` (created exclusively, mode 0600) and
nowhere else.  ``--revoke-previous`` rotates.  On production run it through
``deploy/oneoff.sh`` so the file lands in the job's persisted output dir::

    deploy/oneoff.sh run --name academy-report-credential -- \\
        python manage.py academy_report_dataops_credential \\
        --token-file /oneoff/out/token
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

IDENTITY = "service:dataops-academy-report"
NAME = "DataOps Academy report"
PERMISSIONS = (("courses", "view_course"),)
SCOPES = ("academy.report",)


class Command(BaseCommand):
    help = "Issue the DataOps Academy-report credential into a private token file."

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
                raise CommandError("The Academy-report principal is disabled; re-enable it first.")
            else:
                principal.permissions.add(*permissions)
            scopes = normalize_scopes(SCOPES, principal=principal)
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
                    name="DataOps Academy report",
                    prefix=token.prefix,
                    secret_digest=encode_secret(token.secret),
                    digest_algorithm="pbkdf2_sha256",
                    digest_version=1,
                    scopes=list(scopes),
                    expires_at=now + timedelta(days=days),
                )
                record_audit_event(
                    action="academy.report.credential_issued",
                    target_type="management.credential",
                    target_id=credential.pk,
                    target_label=IDENTITY,
                    outcome=AuditEvent.Outcome.SUCCEEDED,
                    context=AuditWriteContext(
                        actor_ref="management:academy-report-dataops-credential"
                    ),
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
