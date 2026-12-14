#!/usr/bin/env python3
"""Move the retired Academy signup backend's requests into the site.

Until December 2026 the Academy forms posted to a separate backend: the
``academy-signup-api`` AWS Lambda with the DynamoDB table ``academy-signups``
(eu-west-1, the main AWS account).  The forms post to the site now
(``academy.signups``); this one-time entry point moves what the backend holds
into ``academy.AcademySignup`` rows, so the waitlist, the syllabus requests and
the recording requests all live in this database.

Input: a scan of that table pulled by an operator into ``~/prod`` (outside the
repository, never copied into a worktree), read in place.  Accepted shapes:
the raw ``aws dynamodb scan`` output (``{"Items": [...]}`` with typed
attribute values, which are flattened here), a JSON array of plain objects, or
JSON Lines.  The read-only pull::

    aws --profile main --region eu-west-1 dynamodb scan \\
        --table-name academy-signups --consistent-read --output json \\
        > ~/prod/dtc-data/academy-signups/academy-signups-full-<date>.json

What each item becomes, by its sort key ``sk``:

``TRACK#<program>``             a waitlist row for that program, with the
                                payment plan, the quick-question answers, the
                                name and the attribution
``SOURCE#syllabus-<program>``   a syllabus row, with the PDF language
``SOURCE#layoff_proof``         one recording row per session in its
                                ``qr_sessions`` (the QR form); its ``sessions``
                                (the retired registration form) are seats on the
                                session events and move with
                                ``import_academy_sessions.py`` (data-ingest §24),
                                so they are only counted here

An item without ``sk`` (the earlier flattened sessions export) is read as a
``layoff_proof`` item. Historical requests can name retired programs or sessions.
Test requests retain their flag. Pending and unsubscribed requests are kept
ineligible for mail, and their old confirmation tokens are never imported.
A request already created by the website retains its live data, except that a
valid upstream confirmation can verify the same request. Nothing here sends mail.

Dry run by default: everything is computed in a transaction that is rolled
back, and the report says what ``--apply`` would write.  Replaying is safe.
The report holds counts only -- never an address, a name or an answer.

    uv run --frozen python scripts/prod/import_academy_signups.py \\
        --database .tmp/production-prep-dataset/dataset.sqlite3 \\
        --signups ~/prod/dtc-data/academy-signups/<export>.json [--apply]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.academy_backend_export import BackendExportError, read_items  # noqa: E402
from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
BOOTSTRAPS_EMPTY_DATABASE = False

ORIGIN = "academy-backend"
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")


class AcademySignupsImportError(RuntimeError):
    """A refusal that carries a condition code, never a source value."""


# --- reading the export -----------------------------------------------------------


def _flag(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"true", "yes", "1", "on"}


def _instant(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    if isinstance(value, int | float) and not isinstance(value, bool):
        seconds = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(seconds, tz=UTC)
    if isinstance(value, str):
        try:
            moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return None


def _text(value: object, limit: int) -> str:
    return value.replace("\0", "").strip()[:limit] if isinstance(value, str) else ""


def _attribution(item: dict[str, Any]) -> dict[str, Any]:
    first = _utm(item, "first_utm", "")
    last = _utm(item, "last_utm", "last_")
    held: dict[str, Any] = {
        "first_utm": first,
        "last_utm": last,
    }
    for key in ("referrer", "page", "source_tag"):
        value = _text(item.get(key), 200)
        if value:
            held[key] = value
    return held


def _utm(item: dict[str, Any], snapshot_key: str, prefix: str) -> dict[str, str]:
    # Older answer-only posts could clear the snapshot while leaving the
    # individual campaign fields in DynamoDB.
    snapshot = item.get(snapshot_key)
    if not isinstance(snapshot, dict):
        snapshot = {}
    return {
        key: value
        for key in UTM_KEYS
        if (value := _text(snapshot.get(key) or item.get(f"{prefix}{key}"), 200))
    }


# --- the run -----------------------------------------------------------------------


def _requests(item: dict[str, Any], report: Counter) -> list[dict[str, str]]:
    """The site requests one backend item stands for."""

    sort_key = str(item.get("sk") or "SOURCE#layoff_proof")
    if sort_key.startswith("TRACK#"):
        program = sort_key.removeprefix("TRACK#")
        if not program or len(program) > 80:
            raise AcademySignupsImportError("invalid_program_key")
        return [{"kind": "waitlist", "program": program, "session": ""}]
    if sort_key.startswith("SOURCE#syllabus-"):
        program = sort_key.removeprefix("SOURCE#syllabus-")
        if not program or len(program) > 80:
            raise AcademySignupsImportError("invalid_program_key")
        return [{"kind": "syllabus", "program": program, "session": ""}]
    if sort_key == "SOURCE#layoff_proof":
        chosen = item.get("sessions") or []
        if chosen:
            report["session_registrations_left_to_section_24"] += 1
        qr = item.get("qr_sessions") or []
        if isinstance(qr, str):
            qr = [qr]
        if not isinstance(qr, list) or not all(isinstance(value, str) for value in qr):
            raise AcademySignupsImportError("invalid_session_keys")
        out = [
            {"kind": "recording", "program": "", "session": session} for session in sorted(set(qr))
        ]
        if any(not entry["session"] or len(entry["session"]) > 40 for entry in out):
            raise AcademySignupsImportError("invalid_session_key")
        if not out and not chosen:
            report["skipped_without_request"] += 1
        return out
    report["skipped_other_item"] += 1
    return []


def run(*, signups: Path, apply: bool) -> dict[str, Any]:
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    from django.db import transaction
    from django.utils import timezone

    from academy.models import AcademySignup

    try:
        items = read_items(signups)
    except BackendExportError as error:
        raise AcademySignupsImportError(str(error)) from error
    report: Counter = Counter()
    created: Counter = Counter()
    with transaction.atomic():
        for item in items:
            report["items"] += 1
            requests = _requests(item, report)
            if not requests:
                continue
            original = _text(item.get("email"), 254)
            normalized = original.lower()
            try:
                validate_email(normalized)
            except ValidationError:
                report["skipped_invalid_email"] += 1
                continue
            was_confirmed = _flag(item.get("confirmed"))
            unsubscribed = _flag(item.get("unsubscribed"))
            is_test = _flag(item.get("is_test"))
            report["test_items"] += is_test
            report["unconfirmed_items"] += not was_confirmed
            report["unsubscribed_items"] += unsubscribed
            created_at = _instant(item.get("created_at")) or _instant(item.get("confirmed_at"))
            updated_at = _instant(item.get("updated_at")) or created_at
            confirmed_at = None
            if was_confirmed and not unsubscribed:
                confirmed_at = _instant(item.get("confirmed_at")) or created_at or timezone.now()
            raw_answers = item.get("answers")
            answers = (
                {
                    key.replace("\0", ""): value.replace("\0", "")
                    for key, value in raw_answers.items()
                    if isinstance(key, str) and isinstance(value, str)
                }
                if isinstance(raw_answers, dict)
                else {}
            )
            lang = _text(item.get("lang"), 40)
            for request in requests:
                row, was_created = AcademySignup.objects.select_for_update().get_or_create(
                    normalized_email=normalized,
                    **request,
                    defaults={
                        "original_email": original,
                        "name": _text(item.get("name"), 60),
                        "payment_plan": _text(item.get("payment_plan"), 60),
                        "status": _text(item.get("status"), 60),
                        "academy_optin": _flag(item.get("academy_optin")),
                        "pdf_lang": lang
                        if request["kind"] == "syllabus" and lang in ("en", "de")
                        else "",
                        "browser_lang": "" if request["kind"] == "syllabus" else lang,
                        "answers": answers,
                        "attribution": _attribution(item),
                        "consent_version": _text(item.get("consent_version"), 40),
                        "submissions": max(1, int(item.get("submissions") or 1)),
                        "created_at": created_at or timezone.now(),
                        "confirmed_at": confirmed_at,
                        "is_test": is_test,
                        "origin": ORIGIN,
                    },
                )
                if was_created:
                    if updated_at is not None:
                        AcademySignup.objects.filter(pk=row.pk).update(updated_at=updated_at)
                    created[request["kind"]] += 1
                elif (
                    unsubscribed
                    and row.origin == ORIGIN
                    and row.confirmation_sent_at is None
                    and row.confirmed_at is not None
                ):
                    row.confirmed_at = None
                    row.save(update_fields=["confirmed_at"])
                    report["already_present_now_unsubscribed"] += 1
                elif row.confirmed_at is None and confirmed_at is not None and not is_test:
                    row.confirmed_at = confirmed_at
                    row.save(update_fields=["confirmed_at"])
                    report["already_present_now_confirmed"] += 1
                else:
                    report["already_present"] += 1
        if not apply:
            transaction.set_rollback(True)
    return {
        "applied": apply,
        "created": dict(sorted(created.items())),
        **dict(sorted(report.items())),
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_target_arguments(parser)
    parser.add_argument(
        "--signups",
        type=Path,
        required=True,
        help="The backend table scan (DynamoDB JSON, JSON array or JSON Lines), read in place.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the rows. Without it the run is a dry run that writes nothing.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not args.signups.expanduser().is_file():
        print(json.dumps({"error": "signups_not_a_file"}, indent=2))
        return 1
    configure_target(parser, args)
    try:
        report = run(signups=args.signups.expanduser(), apply=args.apply)
    except AcademySignupsImportError as error:
        print(json.dumps({"error": str(error)}, indent=2))
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
