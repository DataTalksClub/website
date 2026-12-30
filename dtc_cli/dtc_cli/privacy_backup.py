"""Pre-erasure backup gate: fresh pg_dump, S3 copy, verified test restore.

Every production erasure writes to a database. Before it does, the operator
runs ``dtc privacy backup --database <name>``, which

1. streams a fresh ``pg_dump -Fc`` through the operator's configured command
   into a private local file and hashes it;
2. uploads it to S3 and downloads the S3 object back, requiring the same
   SHA-256;
3. restores the downloaded copy into a throwaway local ``postgres`` container
   with no network and checks the restored table count against the dump's
   table of contents;
4. writes a manifest (no row data) and deletes the local copies.

``apply`` commands require a manifest for the same database that is less than
``MAX_AGE`` old and whose S3 object still exists with the recorded size.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

DATABASES = ("cmp", "website")
DUMP_ENV = {"cmp": "DTC_PG_DUMP_CMP", "website": "DTC_PG_DUMP_WEBSITE"}
S3_PREFIX_ENV = "DTC_PRIVACY_BACKUP_S3_PREFIX"
MAX_AGE = timedelta(hours=6)
DEFAULT_RESTORE_IMAGE = "postgres:16"


class BackupError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def state_dir() -> Path:
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    path = base / "dtc" / "privacy-backups"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.chmod(0o700)
    return path


def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, **kwargs)  # noqa: S603 - operator tools


def _require(proc: subprocess.CompletedProcess, code: str, what: str) -> None:
    if proc.returncode != 0:
        err = proc.stderr if isinstance(proc.stderr, str) else (proc.stderr or b"").decode()
        tail = err.strip().splitlines()[-1:] or ["no stderr"]
        raise BackupError(code, f"{what} failed ({proc.returncode}): {tail[0][:300]}")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _split_s3(uri: str) -> tuple[str, str]:
    if not uri.startswith("s3://") or "/" not in uri[5:]:
        raise BackupError("invalid_s3_uri", f"Not an s3://bucket/key URI: {uri}")
    bucket, key = uri[5:].split("/", 1)
    return bucket, key


def _aws() -> list[str]:
    return shlex.split(os.environ.get("DTC_AWS", "aws"))


def dump_command(database: str, environ: dict[str, str] | None = None) -> list[str]:
    env = environ if environ is not None else os.environ
    raw = env.get(DUMP_ENV[database], "").strip()
    if not raw:
        raise BackupError(
            "transport_missing",
            f"Set {DUMP_ENV[database]} to a command that writes `pg_dump -Fc` of the"
            f" {database} database to stdout (see _docs/runbooks/privacy-erasure.md).",
        )
    return shlex.split(raw)


def _restore_check(dump: Path, image: str) -> dict[str, Any]:
    name = f"dtc-restore-check-{secrets.token_hex(4)}"
    password = secrets.token_hex(16)
    try:
        _require(
            _run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--rm",
                    "--name",
                    name,
                    "--network",
                    "none",
                    "-e",
                    f"POSTGRES_PASSWORD={password}",
                    "-e",
                    "POSTGRES_DB=restore_check",
                    image,
                ],
                capture_output=True,
                text=True,
            ),
            "restore_failed",
            "Starting the restore container",
        )
        for _ in range(90):
            ready = _run(
                [
                    "docker",
                    "exec",
                    name,
                    "pg_isready",
                    "-U",
                    "postgres",
                    "-d",
                    "restore_check",
                    "-q",
                ],
                capture_output=True,
            )
            if ready.returncode == 0:
                # The entrypoint restarts the server once after init.
                time.sleep(2)
                if (
                    _run(
                        ["docker", "exec", name, "pg_isready", "-U", "postgres", "-q"],
                        capture_output=True,
                    ).returncode
                    == 0
                ):
                    break
            time.sleep(1)
        else:
            raise BackupError("restore_failed", "The restore container did not become ready.")
        with dump.open("rb") as handle:
            listing = _run(
                ["docker", "exec", "-i", name, "pg_restore", "--list"],
                stdin=handle,
                capture_output=True,
            )
        _require(listing, "restore_failed", "Reading the dump table of contents")
        toc = listing.stdout.decode(errors="replace").splitlines()
        expected = sum(1 for line in toc if " TABLE public " in line)
        with dump.open("rb") as handle:
            restored = _run(
                [
                    "docker",
                    "exec",
                    "-i",
                    name,
                    "pg_restore",
                    "-U",
                    "postgres",
                    "-d",
                    "restore_check",
                    "--no-owner",
                    "--no-privileges",
                    "--exit-on-error",
                ],
                stdin=handle,
                capture_output=True,
            )
        _require(restored, "restore_failed", "pg_restore")
        count = _run(
            [
                "docker",
                "exec",
                name,
                "psql",
                "-U",
                "postgres",
                "-d",
                "restore_check",
                "-XAtc",
                "select count(*) from pg_tables where schemaname = 'public'",
            ],
            capture_output=True,
            text=True,
        )
        _require(count, "restore_failed", "Counting restored tables")
        tables = int(count.stdout.strip() or 0)
    finally:
        _run(["docker", "rm", "-f", "-v", name], capture_output=True)
    if not expected or tables != expected:
        raise BackupError("restore_failed", f"Restored {tables} tables, the dump lists {expected}.")
    return {"image": image, "tables_expected": expected, "tables_restored": tables, "ok": True}


def create_backup(
    database: str,
    *,
    s3_prefix: str | None = None,
    restore_image: str = DEFAULT_RESTORE_IMAGE,
    keep_local: bool = False,
    now: datetime | None = None,
) -> tuple[Path, dict[str, Any]]:
    if database not in DATABASES:
        raise BackupError("invalid_database", f"Unknown database {database}.")
    prefix = (s3_prefix or os.environ.get(S3_PREFIX_ENV, "")).strip().rstrip("/")
    if not prefix:
        raise BackupError("s3_prefix_missing", f"Set {S3_PREFIX_ENV} or pass --s3-prefix.")
    _split_s3(prefix + "/x")
    if shutil.which("docker") is None:
        raise BackupError("restore_failed", "docker is required for the test restore.")
    created = (now or datetime.now(UTC)).replace(microsecond=0)
    stamp = created.strftime("%Y%m%dT%H%M%SZ")
    uri = f"{prefix}/{database}/{created:%Y/%m/%d}/{database}-pre-erasure-{stamp}.dump"
    root = state_dir()
    work = Path(tempfile.mkdtemp(prefix=f"{database}-{stamp}-", dir=root))
    try:
        dump = work / "local.dump"
        with dump.open("wb") as out:
            dump.chmod(0o600)
            proc = _run(dump_command(database), stdout=out, stderr=subprocess.PIPE)
        _require(proc, "dump_failed", "pg_dump")
        size = dump.stat().st_size
        if size < 64 or dump.read_bytes()[:5] != b"PGDMP":
            raise BackupError("dump_failed", "The dump is not a pg_dump custom-format archive.")
        local_sha = _sha256(dump)
        _require(
            _run(
                [*_aws(), "s3", "cp", str(dump), uri, "--only-show-errors"],
                capture_output=True,
                text=True,
            ),
            "s3_failed",
            "Uploading to S3",
        )
        fetched = work / "s3.dump"
        _require(
            _run(
                [*_aws(), "s3", "cp", uri, str(fetched), "--only-show-errors"],
                capture_output=True,
                text=True,
            ),
            "s3_failed",
            "Downloading the S3 copy",
        )
        s3_sha = _sha256(fetched)
        if s3_sha != local_sha:
            raise BackupError("s3_failed", "The S3 copy does not match the local dump.")
        restore = _restore_check(fetched, restore_image)
        manifest = {
            "kind": "dtc.privacy.pre-erasure-backup.v1",
            "database": database,
            "created_at": created.isoformat(),
            "dump_bytes": size,
            "dump_sha256": local_sha,
            "s3_uri": uri,
            "s3_sha256_verified": True,
            "restore": restore,
        }
        path = root / f"{database}-{stamp}.manifest.json"
        path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
        path.chmod(0o600)
        if keep_local:
            kept = root / f"{database}-{stamp}.dump"
            dump.replace(kept)
            manifest["local_copy"] = str(kept)
        return path, manifest
    finally:
        shutil.rmtree(work, ignore_errors=True)


def check_manifest(
    path: str | Path, database: str, *, now: datetime | None = None
) -> dict[str, Any]:
    try:
        manifest = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        raise BackupError("backup_missing", f"Cannot read the backup manifest: {exc}") from None
    if manifest.get("kind") != "dtc.privacy.pre-erasure-backup.v1":
        raise BackupError("backup_invalid", "Not a pre-erasure backup manifest.")
    if manifest.get("database") != database:
        raise BackupError(
            "backup_invalid", f"The manifest is for {manifest.get('database')}, not {database}."
        )
    if not (manifest.get("s3_sha256_verified") and (manifest.get("restore") or {}).get("ok")):
        raise BackupError(
            "backup_invalid", "The manifest does not record a verified copy and restore."
        )
    try:
        created = datetime.fromisoformat(manifest["created_at"])
    except (KeyError, TypeError, ValueError):
        raise BackupError("backup_invalid", "The manifest has no valid creation time.") from None
    age = (now or datetime.now(UTC)) - created
    if age > MAX_AGE or age < timedelta(minutes=-5):
        raise BackupError(
            "backup_stale",
            f"The backup is {age} old; run `dtc privacy backup --database {database}` again.",
        )
    bucket, key = _split_s3(manifest["s3_uri"])
    head = _run(
        [*_aws(), "s3api", "head-object", "--bucket", bucket, "--key", key, "--output", "json"],
        capture_output=True,
        text=True,
    )
    _require(head, "backup_missing", "Checking the S3 backup object")
    try:
        length = int(json.loads(head.stdout or "{}").get("ContentLength", -1))
    except ValueError:
        length = -1
    if length != manifest.get("dump_bytes"):
        raise BackupError("backup_missing", "The S3 backup object does not match the manifest.")
    return {"s3_uri": manifest["s3_uri"], "created_at": manifest["created_at"]}
