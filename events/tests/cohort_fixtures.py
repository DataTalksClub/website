"""Shared fixtures for the event-cohort tests: two cohorts and two upcoming events."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from community_base.events.models import Event
from django.test import TestCase
from django.utils import timezone

from events.identity import create_event_identity
from test_support.course_catalog import make_cohort, make_family
from test_support.event_pictures import TEST_EVENT_DESCRIPTION, TEST_EVENT_PICTURE

_COUNTER = {"n": 0}


def make_event(
    title: str,
    *,
    days: int = 7,
    description: str = TEST_EVENT_DESCRIPTION,
    fields: dict[str, Any] | None = None,
) -> Event:
    _COUNTER["n"] += 1
    starts = timezone.now() + timedelta(days=days)
    return create_event_identity(
        picture=TEST_EVENT_PICTURE,
        description=description,
        event_type="webinar",
        speakers=[("synthetic-speaker", "Synthetic Speaker")],
        title=title,
        starts_at=starts,
        ends_at=starts + timedelta(hours=1),
        source_repository="synthetic/events",
        source_revision="r1",
        source_key=f"cohort-test-{_COUNTER['n']}",
        fields=fields,
    )


class CohortFixture(TestCase):
    def setUp(self) -> None:
        family = make_family("de-zoomcamp", "Data Engineering Zoomcamp")
        self.cohort = make_cohort(family, 2027)
        self.other_cohort = make_cohort(family, 2026)
        self.first = make_event("DE Zoomcamp 2027 Pre-Course Q&A")
        self.second = make_event("DE Zoomcamp 2027 Second Pre-Course Q&A", days=9)
