"""Apply a reviewed event-to-cohort mapping (``scripts/prod/import_event_cohorts.py``).

The mapping is a JSON file kept outside the repository (``~/prod/dtc-data/...``),
reviewed by a person before it is applied.  It is a list of entries -- or an
object whose ``mappings`` (or ``entries``/``items``) key holds that list:

.. code-block:: json

    [
      {
        "event_public_id": 547,
        "course_slug": "production-ai-agents-generative-media",
        "cohort_identifier": "2026",
        "confidence": "high",
        "evidence": "Title names the course; description links its platform page.",
        "qna_host": true
      }
    ]

The event is named by ``event_public_id``/``public_id`` (the number in
``/events/<public-id>/<slug>``), ``event_path``, ``event_id``/``id``/``row_id``
(the database row id; a UUID string there is read as the event's
``content_id``), or ``content_id``.  When several are given they must agree.
The cohort is ``course_slug`` (or ``course``) plus ``cohort_identifier`` (or
``cohort_id``/``identifier``), or ``cohort`` as ``"<course-slug>/<identifier>"``.
``confidence`` is ``high``/``medium``/``low`` or a number in ``[0, 1]`` (>= 0.8
is high, >= 0.5 medium).  ``evidence`` is free text kept in the report only.
``qna_host`` (optional) makes that event its cohort's shared Q&A room.
Unknown keys (``title``, ``notes``, ...) are ignored.

Nothing outside the mapping is unlinked.  An event already linked to a
different cohort is refused unless ``replace`` is set.  Every outcome is
counted per entry, and the dry run reports exactly what the apply would do.
"""

from __future__ import annotations

import json
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from community_base.events.models import Event
from django.db import transaction

from courses.models import Cohort
from event_registrants.models import EventCohort

from .cohorts import UnknownEventCohort, cohort_link, parse_cohort_ref, set_event_cohort
from .lifecycle import has_ended, is_published

CONFIDENCE_RANK = {"low": 1, "medium": 2, "high": 3}
_EVENT_PATH = re.compile(r"^/?events/([1-9][0-9]*)(?:/|$)")


class CohortMappingError(ValueError):
    """The mapping file is malformed; names the entry index, never a personal value."""


@dataclass(frozen=True, slots=True)
class CohortMappingEntry:
    index: int
    public_id: int | None
    row_id: int | None
    content_id: uuid.UUID | None
    course_slug: str
    cohort_identifier: str
    confidence: str
    evidence: str
    qna_host: bool | None

    @property
    def cohort_ref(self) -> str:
        return f"{self.course_slug}/{self.cohort_identifier}"

    def event_label(self) -> str:
        if self.public_id is not None:
            return f"public_id={self.public_id}"
        if self.row_id is not None:
            return f"row_id={self.row_id}"
        return f"content_id={self.content_id}"


def _confidence(raw: Any, index: int) -> str:
    if isinstance(raw, bool) or raw is None:
        raise CohortMappingError(f"entry {index}: confidence is required.")
    if isinstance(raw, int | float):
        if not 0 <= raw <= 1:
            raise CohortMappingError(f"entry {index}: a numeric confidence is in [0, 1].")
        return "high" if raw >= 0.8 else "medium" if raw >= 0.5 else "low"
    text = str(raw).strip().lower()
    if text not in CONFIDENCE_RANK:
        raise CohortMappingError(f"entry {index}: confidence is high, medium, low or a number.")
    return text


def _positive_int(raw: Any, *, index: int, field: str) -> int:
    if isinstance(raw, bool):
        raise CohortMappingError(f"entry {index}: {field} must be a positive integer.")
    try:
        value = int(str(raw).strip())
    except ValueError as exc:
        raise CohortMappingError(f"entry {index}: {field} must be a positive integer.") from exc
    if value < 1:
        raise CohortMappingError(f"entry {index}: {field} must be a positive integer.")
    return value


def _first(item: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if item.get(key) not in (None, ""):
            return item[key]
    return None


def _entry(item: Any, index: int) -> CohortMappingEntry:
    if not isinstance(item, dict):
        raise CohortMappingError(f"entry {index}: each entry is a JSON object.")
    public_ids: set[int] = set()
    raw_public = _first(item, "event_public_id", "public_id")
    if raw_public is not None:
        public_ids.add(_positive_int(raw_public, index=index, field="event_public_id"))
    raw_path = _first(item, "event_path", "public_path", "path")
    if raw_path is not None:
        match = _EVENT_PATH.match(str(raw_path).strip())
        if match is None:
            raise CohortMappingError(f"entry {index}: event_path is /events/<public-id>/<slug>.")
        public_ids.add(int(match.group(1)))
    if len(public_ids) > 1:
        raise CohortMappingError(f"entry {index}: event_public_id and event_path disagree.")
    row_id: int | None = None
    content_id: uuid.UUID | None = None
    raw_id = _first(item, "event_id", "id", "row_id", "event_row_id")
    if raw_id is not None:
        try:
            content_id = uuid.UUID(str(raw_id))
        except ValueError:
            row_id = _positive_int(raw_id, index=index, field="event_id")
    raw_content = _first(item, "content_id", "event_uuid")
    if raw_content is not None:
        try:
            parsed = uuid.UUID(str(raw_content))
        except ValueError as exc:
            raise CohortMappingError(f"entry {index}: content_id must be a UUID.") from exc
        if content_id is not None and parsed != content_id:
            raise CohortMappingError(f"entry {index}: event_id and content_id disagree.")
        content_id = parsed
    if not public_ids and row_id is None and content_id is None:
        raise CohortMappingError(
            f"entry {index}: name the event by event_public_id, event_path, event_id or content_id."
        )
    course_slug = _first(item, "course_slug", "course")
    identifier = _first(item, "cohort_identifier", "cohort_id", "identifier")
    raw_cohort = item.get("cohort")
    if isinstance(raw_cohort, str) and "/" in raw_cohort.strip("/"):
        try:
            ref_course, ref_identifier = parse_cohort_ref(raw_cohort)
        except UnknownEventCohort as exc:
            raise CohortMappingError(f"entry {index}: {exc}") from exc
        if (course_slug and course_slug != ref_course) or (
            identifier and str(identifier) != ref_identifier
        ):
            raise CohortMappingError(f"entry {index}: cohort and course_slug/identifier disagree.")
        course_slug, identifier = ref_course, ref_identifier
    elif raw_cohort not in (None, "") and identifier is None:
        identifier = raw_cohort
    if not course_slug or identifier in (None, ""):
        raise CohortMappingError(
            f"entry {index}: name the cohort by course_slug and cohort_identifier "
            "(or cohort as '<course-slug>/<identifier>')."
        )
    raw_host = item.get("qna_host", item.get("hosts_qna"))
    if raw_host is not None and not isinstance(raw_host, bool):
        raise CohortMappingError(f"entry {index}: qna_host is true or false.")
    return CohortMappingEntry(
        index=index,
        public_id=next(iter(public_ids)) if public_ids else None,
        row_id=row_id,
        content_id=content_id,
        course_slug=str(course_slug).strip(),
        cohort_identifier=str(identifier).strip(),
        confidence=_confidence(item.get("confidence"), index),
        evidence=str(item.get("evidence") or "").strip(),
        qna_host=raw_host,
    )


def parse_cohort_mapping(payload: Any) -> list[CohortMappingEntry]:
    if isinstance(payload, dict):
        payload = _first(payload, "mappings", "entries", "items", "events")
    if not isinstance(payload, list):
        raise CohortMappingError(
            "The mapping is a JSON list of entries, or an object whose 'mappings' key is one."
        )
    return [_entry(item, index) for index, item in enumerate(payload)]


def load_cohort_mapping(path: Path) -> list[CohortMappingEntry]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CohortMappingError(f"{path.name} is not valid JSON: line {exc.lineno}.") from exc
    return parse_cohort_mapping(payload)


def _find_event(entry: CohortMappingEntry) -> Event | None:
    candidates: list[Event] = []
    if entry.public_id is not None:
        candidates.append(Event.objects.filter(public_id=entry.public_id).first())  # type: ignore[arg-type]
    if entry.row_id is not None:
        candidates.append(Event.objects.filter(pk=entry.row_id).first())  # type: ignore[arg-type]
    if entry.content_id is not None:
        candidates.append(Event.objects.filter(content_id=entry.content_id).first())  # type: ignore[arg-type]
    if any(candidate is None for candidate in candidates):
        return None
    if len({candidate.pk for candidate in candidates}) != 1:
        raise CohortMappingError(
            f"entry {entry.index}: its event identifiers name different events."
        )
    return candidates[0]


def _find_cohort(entry: CohortMappingEntry) -> Cohort | None:
    return (
        Cohort.objects.select_related("course")
        .filter(course__slug=entry.course_slug, identifier=entry.cohort_identifier)
        .first()
    )


def _choose_host(event_ids: set[int]) -> Event | None:
    """The cohort's earliest linked event still ahead (or under way), if any."""

    linked = Event.objects.filter(pk__in=event_ids).order_by("start_datetime", "pk")
    for event in linked:
        if (
            is_published(event)
            and event.public_id is not None
            and not has_ended(event.start_datetime, event.end_datetime)
        ):
            return event
    return None


def apply_cohort_mapping(
    entries: list[CohortMappingEntry],
    *,
    min_confidence: str = "high",
    apply: bool = False,
    replace: bool = False,
    assign_qna_hosts: bool = False,
) -> dict[str, Any]:
    """Link each accepted entry's event to its cohort; report every outcome.

    ``apply=False`` writes nothing and reports what the apply would do.  The
    apply is one transaction: a failure leaves the database as it was.
    """

    if min_confidence not in CONFIDENCE_RANK:
        raise CohortMappingError("min_confidence is high, medium or low.")
    floor = CONFIDENCE_RANK[min_confidence]
    rows: list[dict[str, Any]] = []
    outcomes: Counter[str] = Counter()
    by_event: dict[int, set[str]] = defaultdict(set)
    accepted: list[tuple[dict[str, Any], CohortMappingEntry, Event, Cohort]] = []

    for entry in entries:
        row: dict[str, Any] = {
            "index": entry.index,
            "event": entry.event_label(),
            "cohort": entry.cohort_ref,
            "confidence": entry.confidence,
        }
        rows.append(row)
        if CONFIDENCE_RANK[entry.confidence] < floor:
            row["outcome"] = "skipped_low_confidence"
            continue
        event = _find_event(entry)
        if event is None:
            row["outcome"] = "unknown_event"
            continue
        row["event_row_id"] = event.pk
        row["event_public_id"] = event.public_id
        cohort = _find_cohort(entry)
        if cohort is None:
            row["outcome"] = "unknown_cohort"
            continue
        by_event[event.pk].add(entry.cohort_ref)
        row["outcome"] = "pending"
        accepted.append((row, entry, event, cohort))

    conflicted = {event_id for event_id, refs in by_event.items() if len(refs) > 1}
    hosts_requested: dict[int, list[tuple[CohortMappingEntry, Event]]] = defaultdict(list)
    cohort_events: dict[int, set[int]] = defaultdict(set)
    cohorts: dict[int, Cohort] = {}
    seen: set[int] = set()
    plan: list[tuple[dict[str, Any], CohortMappingEntry, Event, Cohort]] = []
    for row, entry, event, cohort in accepted:
        if event.pk in conflicted:
            row["outcome"] = "conflicting_entries"
            continue
        current = cohort_link(event)
        if current is not None and current.cohort_id != cohort.pk and not replace:
            row["outcome"] = "conflict_existing_link"
            row["existing_cohort"] = f"{current.cohort.course.slug}/{current.cohort.identifier}"
            continue
        if event.pk in seen:
            row["outcome"] = "duplicate_entry"
        elif current is None:
            row["outcome"] = "linked"
        elif current.cohort_id == cohort.pk:
            row["outcome"] = "unchanged"
        else:
            row["outcome"] = "relinked"
        seen.add(event.pk)
        cohorts[cohort.pk] = cohort
        cohort_events[cohort.pk].add(event.pk)
        if entry.qna_host:
            hosts_requested[cohort.pk].append((entry, event))
        if row["outcome"] != "duplicate_entry":
            plan.append((row, entry, event, cohort))

    for cohort_id, requested in hosts_requested.items():
        if len({event.pk for _entry, event in requested}) > 1:
            raise CohortMappingError(
                f"cohort {cohorts[cohort_id].course.slug}/{cohorts[cohort_id].identifier}: "
                "more than one entry sets qna_host."
            )

    hosts: list[dict[str, Any]] = []
    with transaction.atomic():
        for row, _entry, event, cohort in plan:
            if apply and row["outcome"] in {"linked", "relinked"}:
                set_event_cohort(event, f"{cohort.course.slug}/{cohort.identifier}")
        for cohort_id, cohort in cohorts.items():
            ref = f"{cohort.course.slug}/{cohort.identifier}"
            existing = EventCohort.objects.filter(
                cohort_id=cohort_id, hosts_cohort_qna=True
            ).first()
            chosen: Event | None = None
            source = ""
            if hosts_requested.get(cohort_id):
                chosen, source = hosts_requested[cohort_id][0][1], "mapping"
            elif assign_qna_hosts and existing is None:
                chosen, source = _choose_host(cohort_events[cohort_id]), "earliest_upcoming"
            if chosen is None:
                if existing is not None:
                    hosts.append(
                        {"cohort": ref, "event_row_id": existing.event_id, "source": "existing"}
                    )
                continue
            if existing is not None and existing.event_id == chosen.pk:
                hosts.append({"cohort": ref, "event_row_id": chosen.pk, "source": "existing"})
                continue
            hosts.append(
                {
                    "cohort": ref,
                    "event_row_id": chosen.pk,
                    "event_public_id": chosen.public_id,
                    "source": source,
                    "replaces_event_row_id": existing.event_id if existing else None,
                }
            )
            if apply:
                set_event_cohort(chosen, ref, hosts_qna=True)
    for row in rows:
        outcomes[row["outcome"]] += 1
    return {
        "mode": "apply" if apply else "dry-run",
        "min_confidence": min_confidence,
        "entries": len(entries),
        "outcomes": dict(sorted(outcomes.items())),
        "qna_hosts": hosts,
        "rows": rows,
    }
