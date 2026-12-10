"""Shared on-disk tier for verified image originals and WebP variants.

Nearly every image request that reaches gunicorn is the first origin request
for its URL (cold CloudFront misses on the long tail), so a cache filled on
first request cannot help: the bytes have to be in place before the request.
The worker's ``content.media_variants.pregenerate_missing`` job writes every
published original and every variant width here, and a web replica reads them
before the shared Redis and the object store (intake fb007a68).

Files are named by the original's sha256 only -- never by a request path::

    <root>/<checksum[:2]>/<checksum>              the verified original
    <root>/<checksum[:2]>/<checksum>-w<width>.webp a WebP width variant
    <root>/<checksum[:2]>/<checksum>.width         the decoded pixel width

so a changed original has a new name and a stale entry can never be served for
it.  An original is re-hashed on read; a variant is written atomically (temp
file + rename), so a reader sees either the whole file or none.

The tier is optional.  ``settings.PUBLIC_MEDIA_DISK_TIER_ROOT`` of ``None`` or
a root whose parent directory (the shared mount) does not exist makes every
call here a no-op returning "miss", and the callers fall back to Redis and S3
exactly as before.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

_CHECKSUM_RE = re.compile(r"^[0-9a-f]{64}$")
#: How long a "tier absent" answer is trusted before the mount is looked at again.
_ABSENT_RECHECK_SECONDS = 60.0

_root_lock = threading.Lock()
_root_state: dict[str, object] = {}


def _configured_root() -> Path | None:
    value = getattr(settings, "PUBLIC_MEDIA_DISK_TIER_ROOT", None)
    if not value:
        return None
    return Path(value)


def tier_root() -> Path | None:
    """The tier directory when it is usable, else ``None``.

    The directory is created on first use when its parent (the shared mount)
    exists, so neither the web replicas nor the worker need an extra deploy
    step.  A missing mount is remembered for a minute, so a request pays one
    ``stat`` at most once a minute for it.
    """

    configured = _configured_root()
    if configured is None:
        return None
    now = time.monotonic()
    with _root_lock:
        if _root_state.get("path") == configured:
            if _root_state.get("ok"):
                return configured
            checked = _root_state.get("checked_at")
            if isinstance(checked, float) and now - checked < _ABSENT_RECHECK_SECONDS:
                return None
    usable = False
    try:
        if configured.is_dir():
            usable = True
        elif configured.parent.is_dir():
            configured.mkdir(exist_ok=True)
            usable = configured.is_dir()
    except OSError:
        usable = False
    with _root_lock:
        _root_state.update({"path": configured, "ok": usable, "checked_at": now})
    return configured if usable else None


def reset_state() -> None:
    """Forget the cached root answer (tests and settings overrides)."""

    with _root_lock:
        _root_state.clear()


def _valid(checksum: str) -> bool:
    return bool(_CHECKSUM_RE.match(checksum))


def original_name(checksum: str) -> str:
    return checksum


def variant_name(checksum: str, width: int) -> str:
    return f"{checksum}-w{int(width)}.webp"


def width_name(checksum: str) -> str:
    return f"{checksum}.width"


def _path(root: Path, name: str) -> Path:
    return root / name[:2] / name


def _read(name: str) -> bytes | None:
    root = tier_root()
    if root is None:
        return None
    try:
        with _path(root, name).open("rb") as handle:
            return handle.read()
    except OSError:
        return None


def _write(name: str, payload: bytes) -> bool:
    root = tier_root()
    if root is None:
        return False
    target = _path(root, name)
    try:
        target.parent.mkdir(exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".tmp-", delete=False) as handle:
            handle.write(payload)
        try:
            os.chmod(handle.name, 0o644)
            os.replace(handle.name, target)
        except OSError:
            os.unlink(handle.name)
            raise
    except OSError:
        logger.warning("media disk tier write failed", extra={"tier_name": name[:80]})
        return False
    return True


def read_original(checksum: str) -> bytes | None:
    """The verified original named ``checksum``, or ``None`` on any miss.

    The bytes are re-hashed: a file that does not match its name is a miss.
    """

    if not _valid(checksum):
        return None
    payload = _read(original_name(checksum))
    if payload is None:
        return None
    if hashlib.sha256(payload).hexdigest() != checksum:
        logger.warning("media disk tier original failed its checksum")
        return None
    return payload


def write_original(checksum: str, payload: bytes) -> bool:
    """Store already verified original bytes; refuse bytes that do not match."""

    if not _valid(checksum) or hashlib.sha256(payload).hexdigest() != checksum:
        return False
    return _write(original_name(checksum), payload)


def read_variant(checksum: str, width: int) -> bytes | None:
    if not _valid(checksum):
        return None
    payload = _read(variant_name(checksum, width))
    return payload or None


def write_variant(checksum: str, width: int, payload: bytes) -> bool:
    if not _valid(checksum) or not payload:
        return False
    return _write(variant_name(checksum, width), payload)


def read_width(checksum: str) -> int | None:
    """The decoded pixel width the worker recorded for ``checksum``, if any."""

    if not _valid(checksum):
        return None
    payload = _read(width_name(checksum))
    try:
        width = int((payload or b"").strip() or b"0")
    except ValueError:
        return None
    return width if width > 0 else None


def write_width(checksum: str, width: int) -> bool:
    if not _valid(checksum) or width <= 0:
        return False
    return _write(width_name(checksum), str(int(width)).encode())


def existing_names() -> set[str]:
    """Every file name currently in the tier (one directory scan per shard)."""

    root = tier_root()
    if root is None:
        return set()
    names: set[str] = set()
    try:
        shards = list(os.scandir(root))
    except OSError:
        return names
    for shard in shards:
        if not shard.is_dir(follow_symlinks=False):
            continue
        try:
            names.update(
                entry.name
                for entry in os.scandir(shard.path)
                if entry.is_file(follow_symlinks=False) and not entry.name.startswith(".tmp-")
            )
        except OSError:
            continue
    return names


def prune(keep_checksums: set[str], *, older_than_seconds: float) -> int:
    """Delete tier files whose original is no longer published.

    Only files older than ``older_than_seconds`` go, so a record that briefly
    disappears during a sync keeps its bytes.  Leftover temp files are removed
    under the same age rule.
    """

    root = tier_root()
    if root is None:
        return 0
    cutoff = time.time() - older_than_seconds
    removed = 0
    try:
        shards = list(os.scandir(root))
    except OSError:
        return 0
    for shard in shards:
        if not shard.is_dir(follow_symlinks=False):
            continue
        try:
            entries = list(os.scandir(shard.path))
        except OSError:
            continue
        for entry in entries:
            if not entry.is_file(follow_symlinks=False):
                continue
            if entry.name[:64] in keep_checksums and not entry.name.startswith(".tmp-"):
                continue
            try:
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                continue
    return removed
