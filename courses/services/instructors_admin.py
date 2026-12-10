"""Staff read and replace services for a course family's instructor list.

``Course.instructors`` is the ordered ``[{"name", "url"}]`` list the course
family page draws its Instructors chapter from; each name is matched to its
published person profile at render time.  The course repository's
``course.yaml`` writes the same field on every repository sync, so a change
made here should also be made there or the next sync restores the
repository's list.
"""

from __future__ import annotations

import json
from typing import Any

from courses.models.cohort import Course

MAX_INSTRUCTORS = 20
MAX_NAME_LENGTH = 200
MAX_URL_LENGTH = 500


class InstructorsAdminError(Exception):
    """Domain error mapped to HTTP status codes by management_api."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def _course(slug: str) -> Course:
    course = Course.objects.filter(slug=slug).first()
    if course is None:
        raise InstructorsAdminError(404, "unknown_course", "Course was not found.")
    return course


def _serialize(course: Course) -> dict[str, Any]:
    return {
        "course": course.slug,
        "course_title": course.title,
        "instructors": [
            {"name": str(item.get("name", "")), "url": str(item.get("url", "") or "")}
            for item in course.instructors or ()
            if isinstance(item, dict)
        ],
    }


def _instructors(raw: Any) -> list[dict[str, str]]:
    if isinstance(raw, str):
        # The Studio form posts the list as one JSON field.
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise InstructorsAdminError(
                400, "invalid_instructors", "instructors must be a JSON list."
            ) from exc
    if not isinstance(raw, list):
        raise InstructorsAdminError(400, "invalid_instructors", "instructors must be a list.")
    if len(raw) > MAX_INSTRUCTORS:
        raise InstructorsAdminError(
            400, "invalid_instructors", f"At most {MAX_INSTRUCTORS} instructors."
        )
    cleaned: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or not set(item) <= {"name", "url"}:
            raise InstructorsAdminError(
                400, "invalid_instructors", "Each instructor is an object with name and url."
            )
        name = item.get("name")
        url = item.get("url") or ""
        if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_LENGTH:
            raise InstructorsAdminError(400, "invalid_instructors", "Each instructor needs a name.")
        if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
            raise InstructorsAdminError(400, "invalid_instructors", "An instructor url is text.")
        url = url.strip()
        if url and not url.startswith("https://"):
            raise InstructorsAdminError(
                400, "invalid_instructors", "An instructor url must start with https://."
            )
        key = name.strip().casefold()
        if key in seen:
            raise InstructorsAdminError(
                400, "invalid_instructors", f"{name.strip()} is listed twice."
            )
        seen.add(key)
        cleaned.append({"name": name.strip(), "url": url})
    return cleaned


def read_course_instructors(
    payload: dict[str, Any], *, course_slug: str, context: Any = None
) -> dict[str, Any]:
    return _serialize(_course(course_slug))


def set_course_instructors(
    payload: dict[str, Any], *, course_slug: str, context: Any = None
) -> dict[str, Any]:
    if not isinstance(payload, dict) or set(payload) != {"instructors"}:
        raise InstructorsAdminError(
            400, "invalid_instructors", 'The body is exactly {"instructors": [...]}.'
        )
    course = _course(course_slug)
    course.instructors = _instructors(payload["instructors"])
    # A model save: the public page caches drop on this write.
    course.save(update_fields=["instructors"])
    return _serialize(course)
