"""Store, release and expire a privacy case's recipient copy."""

import re
from base64 import urlsafe_b64decode
from datetime import datetime, timedelta
from hashlib import sha256
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.db import models, transaction
from django.db.models import F
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from accounts.models import ErasureDownload, ErasureDownloadEvent

FILENAME = "your-data.json"
MAX_EXPORT_BYTES = 20 * 1024 * 1024
MAX_CHUNK_BYTES = 1024 * 1024
NONCE_BYTES = 12
ENVELOPE_OVERHEAD = NONCE_BYTES + 16
HEX_DIGEST = re.compile(r"[0-9a-f]{64}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class DeliveryError(Exception):
    pass


@sensitive_variables("chunk")
def store_chunk(
    case_id: UUID,
    token_digest: str,
    expires_at: datetime,
    chunk: bytes,
    *,
    offset: int,
    sealed_size: int,
    file_digest: str,
) -> ErasureDownload:
    now = timezone.now()
    if not now < expires_at <= now + timedelta(days=7):
        raise DeliveryError("invalid_expiry")
    if (
        not ENVELOPE_OVERHEAD < sealed_size <= MAX_EXPORT_BYTES + ENVELOPE_OVERHEAD
        or not 1 <= len(chunk) <= MAX_CHUNK_BYTES
        or not 0 <= offset < offset + len(chunk) <= sealed_size
    ):
        raise DeliveryError("invalid_chunk")
    file_size = sealed_size - ENVELOPE_OVERHEAD
    with transaction.atomic():
        ErasureDownload.objects.only("case_id").get_or_create(
            case_id=case_id,
            defaults={
                "token_digest": token_digest,
                "expires_at": expires_at,
                "sealed_file": b"",
                "file_size": file_size,
                "file_digest": file_digest,
            },
        )
        cases = ErasureDownload.objects.filter(
            case_id=case_id,
            token_digest=token_digest,
            expires_at=expires_at,
            deleted_at__isnull=True,
            file_digest=file_digest,
            file_size=file_size,
        )
        # A guarded write serializes each case on SQLite as well as Postgres.
        if not cases.filter(expires_at__gt=timezone.now()).update(expires_at=F("expires_at")):
            raise DeliveryError("case_file_conflict")
        case = cases.get()
        current = bytes(case.sealed_file or b"")
        if offset < len(current) and current[offset : offset + len(chunk)] == chunk:
            return case
        if offset != len(current):
            raise DeliveryError("case_file_conflict")
        case.sealed_file = current + chunk
        if len(case.sealed_file) == sealed_size:
            if sha256(case.sealed_file).hexdigest() != file_digest:
                raise DeliveryError("case_file_conflict")
            case.uploaded_at = now
        case.save(update_fields=["sealed_file", "uploaded_at"])
        return case


def expire_files(cases: models.QuerySet[ErasureDownload]) -> int:
    """Clear the bytes and credential together, keeping the opaque audit record."""
    now = timezone.now()
    return cases.filter(expires_at__lte=now, deleted_at__isnull=True).update(
        sealed_file=None, token_digest=None, file_digest="", file_size=0, deleted_at=now
    )


def case_status(case_id: UUID, *, expire: bool) -> dict | None:
    with transaction.atomic():
        cases = ErasureDownload.objects.filter(case_id=case_id)
        if expire:
            expire_files(cases)
        case = cases.defer("sealed_file").first()
        if case is None:
            return None
        return {
            "expires_at": case.expires_at,
            "deleted_at": case.deleted_at,
            "restore_requested_at": case.restore_requested_at,
            "downloads": list(
                case.downloads.order_by("id").values_list("downloaded_at", flat=True)
            ),
        }


@sensitive_variables("token", "key", "file_data")
def recipient_action(token: str, action: str) -> dict | None:
    if not TOKEN.fullmatch(token):
        return None
    with transaction.atomic():
        now = timezone.now()
        cases = ErasureDownload.objects.filter(
            token_digest=sha256(token.encode("ascii")).hexdigest(),
            deleted_at__isnull=True,
            uploaded_at__isnull=False,
            expires_at__gt=now,
        )
        if action == "download" and not cases.update(expires_at=F("expires_at")):
            return None
        if action == "restore":
            cases.update(restore_requested_at=Coalesce("restore_requested_at", models.Value(now)))
        if action != "download":
            cases = cases.defer("sealed_file")
        case = cases.first()
        now = timezone.now()
        if case is None or case.expires_at <= now:
            return None
        if action == "download":
            if case.sealed_file is None:
                return None
            envelope = bytes(case.sealed_file)
            key = urlsafe_b64decode(token + "=")
            try:
                file_data = AESGCM(key).decrypt(
                    envelope[:NONCE_BYTES],
                    envelope[NONCE_BYTES:],
                    str(case.case_id).encode("ascii"),
                )
            except InvalidTag:
                return None
            ErasureDownloadEvent.objects.create(case=case, downloaded_at=now)
            return {"file_data": file_data}
        return {
            "name": FILENAME,
            "size": case.file_size,
            "restore_requested": case.restore_requested_at is not None,
        }
