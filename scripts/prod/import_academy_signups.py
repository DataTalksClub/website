#!/usr/bin/env python3
"""Move the retired Academy signup backend's confirmed requests into the site.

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
        --table-name academy-signups \\
        --filter-expression "begins_with(pk, :p)" \\
        --expression-attribute-values '{":p":{"S":"SIGNUP#"}}' \\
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
``layoff_proof`` item.  Only confirmed items move -- ``confirmed`` true and not
``unsubscribed`` -- because nothing but a confirmation email may ever go to an
unconfirmed address and an unconfirmed backend token cannot be confirmed here.
Test items (``is_test``), programs or sessions the synced Academy no longer
publishes, and invalid addresses are skipped and counted.  A request already
present here is left as it is, except that an unconfirmed one is marked
confirmed when the backend had confirmed the same address for the same request.
Nothing here sends mail.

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
from decimal import Decimal
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.prod.target import add_target_arguments, configure_target  # noqa: E402

SYNC_MODEL = "one-time"
# Reconciles: it reads the synced Academy (programs, sessions) and writes rows
# only for requests those still name.
BOOTSTRAPS_EMPTY_DATABASE = False

ORIGIN = "academy-backend"
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")


class AcademySignupsImportError(RuntimeError):
    """A refusal that carries a condition code, never a source value."""


# --- reading the export -----------------------------------------------------------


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
        raise AcademySignupsImportError("signups_unreadable") from error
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
        raise AcademySignupsImportError("signups_not_json") from error
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise AcademySignupsImportError("signups_not_a_list_of_objects")
    return [_plain(row) for row in rows]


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
    return value.strip()[:limit] if isinstance(value, str) else ""


def _attribution(item: dict[str, Any]) -> dict[str, Any]:
    first = item.get("first_utm")
    if not isinstance(first, dict):
        first = {key: item[key] for key in UTM_KEYS if _text(item.get(key), 200)}
    last = item.get("last_utm")
    if not isinstance(last, dict):
        last = {key: item[f"last_{key}"] for key in UTM_KEYS if _text(item.get(f"last_{key}"), 200)}
    held: dict[str, Any] = {
        "first_utm": {key: _text(value, 200) for key, value in first.items() if key in UTM_KEYS},
        "last_utm": {key: _text(value, 200) for key, value in last.items() if key in UTM_KEYS},
    }
    for key in ("referrer", "page", "source_tag"):
        value = _text(item.get(key), 200)
        if value:
            held[key] = value
    return held


# --- the run -----------------------------------------------------------------------


def _requests(
    item: dict[str, Any], programs: set[str], sessions: set[str], report: Counter
) -> list[dict[str, str]]:
    """The site requests one backend item stands for."""

    sort_key = str(item.get("sk") or "SOURCE#layoff_proof")
    if sort_key.startswith("TRACK#"):
        program = sort_key.removeprefix("TRACK#")
        if program not in programs:
            report["skipped_unknown_program"] += 1
            return []
        return [{"kind": "waitlist", "program": program, "session": ""}]
    if sort_key.startswith("SOURCE#syllabus-"):
        program = sort_key.removeprefix("SOURCE#syllabus-")
        if program not in programs:
            report["skipped_unknown_program"] += 1
            return []
        return [{"kind": "syllabus", "program": program, "session": ""}]
    if sort_key == "SOURCE#layoff_proof":
        chosen = item.get("sessions") or []
        if chosen:
            report["session_registrations_left_to_section_24"] += 1
        qr = item.get("qr_sessions") or []
        if isinstance(qr, str):
            qr = [qr]
        out = []
        for session in sorted({str(value) for value in qr}):
            if session in sessions:
                out.append({"kind": "recording", "program": "", "session": session})
            else:
                report["skipped_unknown_session"] += 1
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

    from academy import presentation
    from academy.models import AcademySignup
    from content import catalogue

    items = read_items(signups)
    pages = catalogue.academy_pages()
    programs = {str(item["slug"]) for item in presentation.programs(pages)}
    sessions_page = presentation.sessions_page_of(pages)
    if not programs or sessions_page is None:
        raise AcademySignupsImportError("academy_content_missing")
    sessions = {str(item["id"]) for item in sessions_page["data"]["sessions"]}
    report: Counter = Counter()
    created: Counter = Counter()
    with transaction.atomic():
        for item in items:
            report["items"] += 1
            if _flag(item.get("is_test")):
                report["skipped_test"] += 1
                continue
            if not _flag(item.get("confirmed")):
                report["skipped_unconfirmed"] += 1
                continue
            if _flag(item.get("unsubscribed")):
                report["skipped_unsubscribed"] += 1
                continue
            original = _text(item.get("email"), 254)
            normalized = original.lower()
            try:
                validate_email(normalized)
            except ValidationError:
                report["skipped_invalid_email"] += 1
                continue
            confirmed_at = _instant(item.get("confirmed_at")) or _instant(item.get("created_at"))
            for request in _requests(item, programs, sessions, report):
                held = AcademySignup.objects.filter(normalized_email=normalized, **request).first()
                if held is not None:
                    if held.confirmed_at is None:
                        held.confirmed_at = confirmed_at or timezone.now()
                        held.save(update_fields=["confirmed_at", "updated_at"])
                        report["already_present_now_confirmed"] += 1
                    else:
                        report["already_present"] += 1
                    continue
                answers = item.get("answers") if isinstance(item.get("answers"), dict) else {}
                lang = _text(item.get("lang"), 40)
                AcademySignup.objects.create(
                    **request,
                    original_email=original,
                    normalized_email=normalized,
                    name=_text(item.get("name"), 60),
                    payment_plan=_text(item.get("payment_plan"), 60),
                    status=_text(item.get("status"), 60),
                    academy_optin=_flag(item.get("academy_optin")),
                    pdf_lang=lang if request["kind"] == "syllabus" and lang in ("en", "de") else "",
                    browser_lang="" if request["kind"] == "syllabus" else lang,
                    answers={_text(k, 50): _text(v, 200) for k, v in answers.items()},
                    attribution=_attribution(item),
                    consent_version=_text(item.get("consent_version"), 40),
                    submissions=max(1, int(item.get("submissions") or 1)),
                    created_at=_instant(item.get("created_at")) or confirmed_at or timezone.now(),
                    confirmed_at=confirmed_at or timezone.now(),
                    origin=ORIGIN,
                )
                created[request["kind"]] += 1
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
