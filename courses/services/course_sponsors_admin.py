"""Staff services for a course family's sponsors (``courses.CourseSponsor``).

The family landing page draws these links with the events' sponsor block; this
is how the management API, Studio and the ``dtc courses sponsors`` CLI read and
replace them.  Every value comes from the request: the sponsor itself lives in
the sponsor directory (``core.Sponsor``, managed through ``site.sponsors.*``),
and the per-course ``note`` is the one line on what that sponsor provides.
"""

from __future__ import annotations

from typing import Any

from django.db import transaction

from core.models import Sponsor
from courses.models import Course, CourseSponsor

NOTE_MAX_LENGTH = CourseSponsor._meta.get_field("note").max_length or 200


class CourseSponsorAdminError(Exception):
    """Domain error mapped to HTTP status codes by the adapters."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _course(course_slug: str) -> Course:
    course = Course.objects.filter(slug=course_slug).first()
    if course is None:
        raise CourseSponsorAdminError(404, "unknown_course", "Course was not found.")
    return course


def _state(course: Course) -> dict[str, Any]:
    links = (
        CourseSponsor.objects.filter(course=course)
        .select_related("sponsor")
        .order_by("position", "id")
    )
    return {
        "course": course.slug,
        "course_title": course.title,
        "sponsors": [
            {
                "sponsor": link.sponsor.key,
                "name": link.sponsor.name,
                "url": link.sponsor.url,
                "position": link.position,
                "note": link.note,
            }
            for link in links
        ],
    }


def read_course_sponsors(
    payload: dict[str, Any],
    *,
    course_slug: str,
    context: Any = None,
) -> dict[str, Any]:
    """The course family's sponsors in order, with each link's note."""

    del payload, context
    return _state(_course(course_slug))


def _wanted(payload: dict[str, Any]) -> list[tuple[str, str]]:
    raw = payload.get("sponsors")
    if not isinstance(raw, list):
        raise CourseSponsorAdminError(
            400, "invalid_sponsors", "sponsors must be a list of {sponsor, note} objects."
        )
    wanted: list[tuple[str, str]] = []
    for entry in raw:
        if isinstance(entry, str):
            entry = {"sponsor": entry}
        if not isinstance(entry, dict) or set(entry) - {"sponsor", "note"}:
            raise CourseSponsorAdminError(
                400, "invalid_sponsors", "Each sponsor is an object with sponsor and note."
            )
        key = str(entry.get("sponsor") or "").strip()
        note = str(entry.get("note") or "").strip()
        if not key:
            raise CourseSponsorAdminError(400, "invalid_sponsors", "A sponsor key is empty.")
        if key in {item[0] for item in wanted}:
            raise CourseSponsorAdminError(
                400, "invalid_sponsors", f"Sponsor {key} is listed twice."
            )
        if len(note) > NOTE_MAX_LENGTH:
            raise CourseSponsorAdminError(
                400, "invalid_note", f"The note is longer than {NOTE_MAX_LENGTH} characters."
            )
        wanted.append((key, note))
    return wanted


def set_course_sponsors(
    payload: dict[str, Any],
    *,
    course_slug: str,
    context: Any = None,
) -> dict[str, Any]:
    """Replace the course family's sponsors with ``payload["sponsors"]``, in order.

    Each entry names a sponsor-directory key and an optional note.  An unknown
    key is refused (create the sponsor in the directory first); an equal list
    writes nothing, so replaying is safe.
    """

    del context
    course = _course(course_slug)
    wanted = _wanted(payload)
    found = {
        sponsor.key: sponsor
        for sponsor in Sponsor.objects.filter(key__in=[key for key, _note in wanted])
    }
    missing = [key for key, _note in wanted if key not in found]
    if missing:
        raise CourseSponsorAdminError(
            404,
            "unknown_sponsor",
            f"Unknown sponsor key(s): {', '.join(missing)}. "
            "Add the sponsor to the sponsor directory first.",
        )
    current = [(item["sponsor"], item["note"]) for item in _state(course)["sponsors"]]
    changed = current != wanted
    if changed:
        with transaction.atomic():
            CourseSponsor.objects.filter(course=course).delete()
            for position, (key, note) in enumerate(wanted):
                CourseSponsor.objects.create(
                    course=course, sponsor=found[key], position=position, note=note
                )
    return {**_state(course), "changed": changed}
