"""Reading a scan of the retired Academy signup backend's DynamoDB table.

Shared by ``import_academy_sessions`` (the session registrations, §24) and
``import_academy_signups`` (the waitlist, syllabus and recording requests,
§24a).  An operator pulls the table with ``aws dynamodb scan`` into ``~/prod``;
this reads that file in place and never echoes a value back.  Accepted shapes:
the raw scan output (``{"Items": [...]}`` with typed attribute values, which
are flattened to plain JSON), a JSON array of plain objects, or JSON Lines.

Run this module as a script to archive a complete raw scan into PostgreSQL.
The archive includes page-view totals and PDF bytes that have no native
website record. Run it after verifying a restore of the pre-import S3 backup.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import shlex
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import Any


class BackendExportError(RuntimeError):
    """A refusal that carries a condition code, never a source value."""


def _plain(value: Any) -> Any:
    """A DynamoDB typed attribute value as plain JSON; plain values pass through."""

    if isinstance(value, dict) and len(value) == 1:
        (kind, inner), *_ = value.items()
        if kind in ("S", "B"):
            return inner
        if kind == "N":
            number = Decimal(str(inner))
            return int(number) if number == number.to_integral_value() else float(number)
        if kind == "BOOL":
            return bool(inner)
        if kind == "NULL":
            return None
        if kind in ("SS", "NS", "BS"):
            return [_plain({kind[0]: item}) for item in inner]
        if kind == "L":
            return [_plain(item) for item in inner]
        if kind == "M":
            return {key: _plain(item) for key, item in inner.items()}
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in value.items()}
    return value


def read_items(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as error:
        raise BackendExportError("signups_unreadable") from error
    stripped = text.lstrip()
    try:
        if stripped.startswith("{") and '"Items"' in stripped[:2000]:
            document = json.loads(stripped)
            rows = document.get("Items") if isinstance(document, dict) else None
        elif stripped.startswith("["):
            rows = json.loads(stripped)
        else:
            rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    except json.JSONDecodeError as error:
        raise BackendExportError("signups_not_json") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise BackendExportError("signups_not_a_list_of_objects")
    return [_plain(row) for row in rows]


# --- full source archive -----------------------------------------------------


def read_scan(path: Path) -> list[dict[str, Any]]:
    try:
        scan = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackendExportError("scan_unreadable") from None
    if not isinstance(scan, dict) or not isinstance(scan.get("Items"), list):
        raise BackendExportError("expected_typed_dynamodb_scan")
    items = scan["Items"]
    if (
        not items
        or scan.get("Count") != len(items)
        or scan.get("ScannedCount") != len(items)
        or scan.get("LastEvaluatedKey")
        or scan.get("NextToken")
    ):
        raise BackendExportError("scan_incomplete_or_filtered")
    keys: set[tuple[str, str]] = set()
    for item in items:
        try:
            pk, sk = item["pk"]["S"], item["sk"]["S"]
        except (KeyError, TypeError):
            raise BackendExportError("invalid_dynamodb_key") from None
        if not isinstance(pk, str) or not isinstance(sk, str) or not pk or not sk:
            raise BackendExportError("invalid_dynamodb_key")
        if (pk, sk) in keys:
            raise BackendExportError("duplicate_dynamodb_key")
        keys.add((pk, sk))
    return items


def sql_for_scan(items: list[dict[str, Any]], *, apply: bool) -> str:
    data = io.StringIO()
    writer = csv.writer(data, lineterminator="\n")
    for item in items:
        # PostgreSQL JSONB rejects escaped NULs, which DynamoDB strings allow.
        writer.writerow(
            [
                json.dumps(item["pk"]["S"], ensure_ascii=False),
                json.dumps(item["sk"]["S"], ensure_ascii=False),
                json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True),
            ]
        )
    return (
        r"""
\set ON_ERROR_STOP on
\set QUIET on
\pset tuples_only on
\pset format unaligned
BEGIN;
CREATE SCHEMA IF NOT EXISTS academy_cutover;
REVOKE ALL ON SCHEMA academy_cutover FROM PUBLIC;
CREATE TABLE IF NOT EXISTS academy_cutover.dynamodb_archive (
    pk text NOT NULL,
    sk text NOT NULL,
    item text NOT NULL,
    PRIMARY KEY (pk, sk)
);
REVOKE ALL ON academy_cutover.dynamodb_archive FROM PUBLIC;
DO $check$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'website_app') THEN
        IF has_schema_privilege('website_app', 'academy_cutover', 'USAGE')
           OR has_table_privilege('website_app', 'academy_cutover.dynamodb_archive', 'SELECT')
        THEN
            RAISE EXCEPTION 'archive_readable_by_website';
        END IF;
    END IF;
END
$check$;
CREATE TEMP TABLE academy_source_scan (pk text, sk text, item text NOT NULL) ON COMMIT DROP;
COPY academy_source_scan (pk, sk, item) FROM STDIN WITH (FORMAT csv);
"""
        + data.getvalue()
        + "\\.\n"
        + """
INSERT INTO academy_cutover.dynamodb_archive (pk, sk, item)
SELECT pk, sk, item FROM academy_source_scan
ON CONFLICT (pk, sk) DO UPDATE SET item = EXCLUDED.item
WHERE dynamodb_archive.item IS DISTINCT FROM EXCLUDED.item;

DO $check$
BEGIN
    IF (SELECT count(*) FROM academy_cutover.dynamodb_archive)
       <> (SELECT count(*) FROM academy_source_scan)
       OR EXISTS (
           SELECT 1 FROM academy_source_scan s
           LEFT JOIN academy_cutover.dynamodb_archive a
             ON a.pk = s.pk AND a.sk = s.sk
           WHERE a.item IS DISTINCT FROM s.item
       )
    THEN
        RAISE EXCEPTION 'archive_reconciliation_failed';
    END IF;
END
$check$;
SELECT json_build_object(
    'items', count(*),
    'signups', count(*) FILTER (WHERE pk LIKE '"SIGNUP#%'),
    'page_views', count(*) FILTER (WHERE pk LIKE '"PV#%'),
    'syllabus_files', count(*) FILTER (WHERE pk LIKE '"SYLLABUS_PDF#%')
) FROM academy_cutover.dynamodb_archive;
"""
        + ("COMMIT;\n" if apply else "ROLLBACK;\n")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan", type=Path, required=True)
    parser.add_argument(
        "--psql-command", required=True, help="Operator psql command reading stdin."
    )
    parser.add_argument("--apply", action="store_true", help="Commit the archive transaction.")
    args = parser.parse_args(argv)
    try:
        items = read_scan(args.scan.expanduser())
        result = subprocess.run(
            shlex.split(args.psql_command),
            input=sql_for_scan(items, apply=args.apply),
            capture_output=True,
            encoding="utf-8",
            check=False,
        )
        if result.returncode:
            # COPY failures may echo an offending row on stderr.
            raise BackendExportError(f"psql_failed_{result.returncode}")
        report = json.loads(result.stdout)
        if report["items"] != len(items):
            raise BackendExportError("unexpected_psql_count")
    except (BackendExportError, KeyError, OSError, TypeError, ValueError) as error:
        code = str(error) if isinstance(error, BackendExportError) else "archive_failed"
        print(json.dumps({"error": code}))
        return 1
    print(json.dumps({"applied": args.apply, **report}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
