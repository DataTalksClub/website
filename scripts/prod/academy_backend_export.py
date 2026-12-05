"""Reading a scan of the retired Academy signup backend's DynamoDB table.

Shared by ``import_academy_sessions`` (the session registrations, §24) and
``import_academy_signups`` (the waitlist, syllabus and recording requests,
§24a).  An operator pulls the table with ``aws dynamodb scan`` into ``~/prod``;
this reads that file in place and never echoes a value back.  Accepted shapes:
the raw scan output (``{"Items": [...]}`` with typed attribute values, which
are flattened to plain JSON), a JSON array of plain objects, or JSON Lines.
"""

from __future__ import annotations

import json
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
