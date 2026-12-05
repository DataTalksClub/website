"""The reviewed prod ingest ``scripts/prod/import_event_cohorts.py`` and its services.

``events.cohort_mapping`` (the reviewed event-to-cohort mapping), ``events.qna_links``
(removing the retired external Q&A links from stored descriptions) and opening the
still-draft rooms of upcoming events.
"""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from community_base.events.models import Event
from django.test import TestCase

from event_qna import services as qna_services
from event_qna.models import EventQnaSession
from event_registrants.models import EventCohort
from events.cohort_mapping import (
    CohortMappingError,
    apply_cohort_mapping,
    parse_cohort_mapping,
)
from events.cohorts import cohort_entry, set_event_cohort
from events.qna_links import (
    clean_event_qna_links,
    events_with_external_qna_links,
    strip_from_html,
    strip_from_text,
)
from events.tests.cohort_fixtures import CohortFixture, make_event


class CohortMappingTests(CohortFixture):
    def _entries(self, *items: dict[str, Any]) -> Any:
        return parse_cohort_mapping(list(items))

    def test_parse_accepts_every_documented_spelling(self) -> None:
        entries = parse_cohort_mapping(
            {
                "mappings": [
                    {
                        "event_public_id": 1,
                        "course_slug": "de-zoomcamp",
                        "cohort_identifier": "2027",
                        "confidence": "HIGH",
                        "evidence": "title",
                    },
                    {"id": 7, "cohort": "de-zoomcamp/2027", "confidence": 0.6},
                    {
                        "event_path": "/events/3/x",
                        "course": "c",
                        "identifier": 2026,
                        "confidence": 0.1,
                    },
                ]
            }
        )
        self.assertEqual([entry.confidence for entry in entries], ["high", "medium", "low"])
        self.assertEqual(entries[1].row_id, 7)
        self.assertEqual(entries[2].public_id, 3)
        self.assertEqual(entries[2].cohort_ref, "c/2026")

    def test_parse_refuses_malformed_entries(self) -> None:
        for bad in (
            {"course_slug": "c", "cohort_identifier": "1", "confidence": "high"},
            {"event_public_id": 1, "course_slug": "c", "confidence": "high"},
            {"event_public_id": 1, "cohort": "c/1", "confidence": "sure"},
            {"event_public_id": 1, "event_path": "/events/2/x", "cohort": "c/1", "confidence": 1},
            {"event_public_id": 1, "cohort": "c/1", "confidence": 1, "qna_host": "yes"},
        ):
            with self.subTest(bad=bad), self.assertRaises(CohortMappingError):
                parse_cohort_mapping([bad])

    def test_dry_run_writes_nothing_and_apply_matches_it(self) -> None:
        entries = self._entries(
            {
                "event_public_id": self.first.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "high",
            },
            {"event_id": self.second.pk, "cohort": "de-zoomcamp/2027", "confidence": "high"},
            {"event_public_id": 99999, "cohort": "de-zoomcamp/2027", "confidence": "high"},
            {"event_public_id": self.first.public_id, "cohort": "nope/1", "confidence": "high"},
            {
                "event_public_id": self.second.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "low",
            },
        )
        dry = apply_cohort_mapping(entries, assign_qna_hosts=True)
        self.assertFalse(EventCohort.objects.exists())
        self.assertEqual(
            dry["outcomes"],
            {"linked": 2, "skipped_low_confidence": 1, "unknown_cohort": 1, "unknown_event": 1},
        )
        self.assertEqual(dry["qna_hosts"][0]["event_row_id"], self.first.pk)
        applied = apply_cohort_mapping(entries, assign_qna_hosts=True, apply=True)
        self.assertEqual(applied["outcomes"], dry["outcomes"])
        self.assertEqual(EventCohort.objects.count(), 2)
        self.assertEqual(EventCohort.objects.get(hosts_cohort_qna=True).event_id, self.first.pk)
        replay = apply_cohort_mapping(entries, assign_qna_hosts=True, apply=True)
        self.assertEqual(replay["outcomes"]["unchanged"], 2)
        self.assertEqual(replay["qna_hosts"][0]["source"], "existing")

    def test_an_existing_link_to_another_cohort_is_refused_without_replace(self) -> None:
        set_event_cohort(self.first, "de-zoomcamp/2026")
        entries = self._entries(
            {
                "event_public_id": self.first.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "high",
            }
        )
        report = apply_cohort_mapping(entries, apply=True)
        self.assertEqual(report["outcomes"], {"conflict_existing_link": 1})
        self.assertEqual(cohort_entry(self.first)["ref"], "de-zoomcamp/2026")  # type: ignore[index]
        report = apply_cohort_mapping(entries, apply=True, replace=True)
        self.assertEqual(report["outcomes"], {"relinked": 1})
        moved = cohort_entry(Event.objects.get(pk=self.first.pk))
        assert moved is not None
        self.assertEqual(moved["ref"], "de-zoomcamp/2027")

    def test_one_event_mapped_to_two_cohorts_is_refused(self) -> None:
        entries = self._entries(
            {
                "event_public_id": self.first.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "high",
            },
            {
                "event_public_id": self.first.public_id,
                "cohort": "de-zoomcamp/2026",
                "confidence": "high",
            },
        )
        report = apply_cohort_mapping(entries, apply=True)
        self.assertEqual(report["outcomes"], {"conflicting_entries": 2})
        self.assertFalse(EventCohort.objects.exists())

    def test_mapping_can_name_the_host(self) -> None:
        entries = self._entries(
            {
                "event_public_id": self.first.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "high",
            },
            {
                "event_public_id": self.second.public_id,
                "cohort": "de-zoomcamp/2027",
                "confidence": "high",
                "qna_host": True,
            },
        )
        apply_cohort_mapping(entries, apply=True)
        self.assertEqual(EventCohort.objects.get(hosts_cohort_qna=True).event_id, self.second.pk)


class ExternalQnaLinkTests(TestCase):
    LINE = "You can ask questions in advance here: https://qna.dtcdev.click/r/some-room"

    def test_text_drops_the_lead_in_line_only(self) -> None:
        text = f"Intro.\n\n{self.LINE}\n\nCourse platform: https://example.org/\n"
        cleaned, removed, remaining = strip_from_text(text)
        self.assertEqual((removed, remaining), (1, 0))
        self.assertEqual(cleaned, "Intro.\n\nCourse platform: https://example.org/\n")

    def test_html_drops_the_paragraph_only(self) -> None:
        html = f"<p>Intro.</p>\n<p>{self.LINE}</p>\n<p>Outro.</p>"
        cleaned, removed, remaining = strip_from_html(html)
        self.assertEqual((removed, remaining), (1, 0))
        self.assertEqual(cleaned, "<p>Intro.</p>\n<p>Outro.</p>")

    def test_a_link_inside_longer_copy_is_left_for_a_person(self) -> None:
        long_line = (
            "We will cover the syllabus and the projects. Ask here: https://qna.dtcdev.click/r/x"
        )
        _cleaned, removed, remaining = strip_from_text(long_line)
        self.assertEqual((removed, remaining), (0, 1))

    def test_clean_event_applies_once_and_audits(self) -> None:
        description = f"Intro paragraph.\n\n{self.LINE}\n"
        event = make_event(
            "Event With External QnA",
            description=description,
            fields={"description_html": f"<p>Intro paragraph.</p>\n<p>{self.LINE}</p>"},
        )
        self.assertEqual([item.pk for item in events_with_external_qna_links()], [event.pk])
        dry = clean_event_qna_links(event, apply=False)
        self.assertTrue(dry.changed)
        self.assertEqual(dry.rooms, ["some-room"])
        event.refresh_from_db()
        self.assertIn("qna.dtcdev.click", event.description)
        applied = clean_event_qna_links(event, apply=True)
        self.assertTrue(applied.changed)
        event.refresh_from_db()
        self.assertNotIn("qna.dtcdev.click", event.description + event.description_html)
        self.assertEqual(events_with_external_qna_links(), [])
        from core.models import AuditEvent

        self.assertTrue(AuditEvent.objects.filter(action="events.qna_links_cleaned").exists())

    def test_open_draft_rooms_of_upcoming_events_only(self) -> None:
        upcoming = make_event("Upcoming Draft Room")
        past = make_event("Past Draft Room", days=-5)
        EventQnaSession.objects.filter(event__in=[upcoming, past]).update(state="draft")
        dry = qna_services.open_draft_sessions_of_upcoming_events(apply=False)
        self.assertEqual(dry, {"draft_upcoming": 1, "opened": 0})
        applied = qna_services.open_draft_sessions_of_upcoming_events(apply=True)
        self.assertEqual(applied, {"draft_upcoming": 1, "opened": 1})
        self.assertEqual(EventQnaSession.objects.get(event=upcoming).state, "open")
        self.assertEqual(EventQnaSession.objects.get(event=past).state, "draft")


class IngestScriptTests(CohortFixture):
    def test_run_reports_every_step_without_writing_in_a_dry_run(self) -> None:
        from scripts.prod.import_event_cohorts import run

        with TemporaryDirectory() as tmp:
            mapping = Path(tmp) / "mapping.json"
            mapping.write_text(
                json.dumps(
                    [
                        {
                            "event_public_id": self.first.public_id,
                            "course_slug": "de-zoomcamp",
                            "cohort_identifier": "2027",
                            "confidence": "high",
                            "evidence": "title names the cohort",
                        }
                    ]
                ),
                encoding="utf-8",
            )
            kwargs: dict[str, Any] = {
                "mapping": mapping,
                "min_confidence": "high",
                "replace": False,
                "assign_qna_hosts": True,
                "clean_qna_links": True,
                "open_upcoming_qna": True,
            }
            dry = run(apply=False, **kwargs)
            self.assertFalse(EventCohort.objects.exists())
            self.assertEqual(dry["mapping"]["outcomes"], {"linked": 1})
            self.assertEqual(dry["qna_links"]["events_with_links"], 0)
            applied = run(apply=True, **kwargs)
            self.assertEqual(applied["mode"], "apply")
            self.assertTrue(EventCohort.objects.filter(hosts_cohort_qna=True).exists())
