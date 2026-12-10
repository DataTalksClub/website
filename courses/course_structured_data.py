"""The native course family page's public schema: its ``Course`` and its cohort.

A family page publishes what it draws, through the site's one page-schema
contract: a ``Course`` for the family, one ``CourseInstance`` for the live
cohort the page advertises, and the page's own ``BreadcrumbList``, all
serialised by ``content.public_views._json_ld`` from the same
``core.breadcrumbs.Trail`` the visible trail is drawn from.

Every value comes from a record: the family's title and its instructors, and
the cohort's canonical ``start_date`` and ``end_date`` -- the dates the page's
schedule shows, so the published instance can never promise others.  The
provider is the shell's ``Organization`` node, referred to by ``@id`` and never
repeated; the FAQ block writes its own ``FAQPage``.  No ``Offer`` or price
appears (``core/schema_ids.py``).
"""

from __future__ import annotations

from typing import Any

from core.breadcrumbs import trail
from core.schema_ids import CLUB_ID

#: Every zoomcamp cohort is attended online: pre-recorded lessons and deadlines.
COURSE_MODE = "Online"


def course_instance(cohort, family, *, url: str) -> dict[str, Any]:
    """The advertised cohort: when it runs and how it is attended, from its record."""

    instance: dict[str, Any] = {
        "@type": "CourseInstance",
        "courseMode": COURSE_MODE,
        "location": {"@type": "VirtualLocation", "url": url},
    }
    if cohort.start_date is not None:
        instance["startDate"] = cohort.start_date.isoformat()
    if cohort.end_date is not None:
        instance["endDate"] = cohort.end_date.isoformat()
    instructors = [
        person for record in family.instructors or () if (person := _person(record)) is not None
    ]
    if instructors:
        instance["instructor"] = instructors
    return instance


def _person(record: Any) -> dict[str, Any] | None:
    name = str((record or {}).get("name") or "").strip()
    if not name:
        return None
    person: dict[str, Any] = {"@type": "Person", "name": name}
    url = str(record.get("url") or "").strip()
    if url:
        person["url"] = url
    return person


def course_entity(family, cohort, *, url: str, description: str) -> dict[str, Any]:
    """The family as a ``Course``; ``cohort`` is the live cohort the page advertises."""

    entity: dict[str, Any] = {
        "@type": "Course",
        "name": family.title,
        "description": description,
        "url": url,
        "provider": {"@id": CLUB_ID},
    }
    if cohort is not None:
        entity["hasCourseInstance"] = [course_instance(cohort, family, url=url)]
    return entity


def family_page_trail(courses_url: str, heading: str, page_path: str):
    """The family page's trail: Courses, then the page (published, not drawn)."""

    return trail(("Courses", courses_url), (heading, page_path))
