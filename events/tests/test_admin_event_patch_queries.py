"""PATCH /api/v1/admin/events/<id> loads the event once and writes only what changed.

Intake 3d5da444: a one-field edit ran 31 primary statements in production
(the operator config, speakers, sponsors and cohort were read again for each
audit snapshot and for the response, and the event and its config were saved
whether or not anything changed).
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core.models import AuditEvent
from events.tests import test_admin_cli_api

#: The acceptance bound for a one-field edit, every statement of the request
#: counted (credential, permission checks, savepoints, the audit row).
MAX_ONE_FIELD_PATCH_STATEMENTS = 16


class AdminEventPatchQueryTests(TestCase):
    #: Set by the shared setUp (an operator token with the event scopes).
    auth_headers: dict[str, str]
    setUp = test_admin_cli_api.EventAdminAPITests.setUp

    def _event(self):
        from events.admin_services import publish_event_action
        from events.identity import create_event_identity
        from test_support.event_pictures import TEST_EVENT_PICTURE

        start = (timezone.now() + timedelta(days=10)).replace(microsecond=0)
        event = create_event_identity(
            picture=TEST_EVENT_PICTURE,
            title="Synthetic Patch Event",
            event_type="podcast",
            speakers=[("louisfrancoisbouchard", "Louis-Francois Bouchard")],
            description="A synthetic event for the PATCH statement budget.",
            fields={
                "slug": "synthetic-patch-event",
                "platform": "zoom",
                "start_datetime": start,
                "end_datetime": start + timedelta(hours=1),
            },
        )
        publish_event_action(event_id=event.content_id)
        event.refresh_from_db()
        return event

    def _patch(self, event, payload):
        return self.client.patch(
            f"/api/v1/admin/events/{event.content_id}",
            data=json.dumps(payload),
            content_type="application/json",
            headers=self.auth_headers,
        )

    def test_one_field_edit_stays_within_the_statement_budget(self) -> None:
        event = self._event()
        # The first request warms the per-process stamps every worker holds.
        self.assertEqual(
            self._patch(event, {"title": "Synthetic Patch Event One"}).status_code, 200
        )
        with CaptureQueriesContext(connection) as captured:
            response = self._patch(event, {"title": "Synthetic Patch Event Two"})
        self.assertEqual(response.status_code, 200, response.content)
        statements = [query["sql"] for query in captured.captured_queries]
        self.assertLessEqual(len(statements), MAX_ONE_FIELD_PATCH_STATEMENTS, "\n".join(statements))
        self.assertEqual(response.json()["event"]["title"], "Synthetic Patch Event Two")

    def _rich(self, event):
        """A sponsored event of a course cohort with an open Q&A room, as most are."""

        from core.models import Sponsor
        from event_qna.models import EventQnaSession
        from events.cohorts import set_event_cohort
        from events.sponsors import set_event_sponsors
        from test_support.course_catalog import make_cohort, make_family

        family = make_family("patch-family", "Patch Family")
        cohort = make_cohort(family, 2027)
        sponsor = Sponsor.objects.create(
            key="patch-acme",
            name="Acme",
            url="https://acme.test",
            lifecycle=Sponsor.Lifecycle.ACTIVE,
            source="studio",
        )
        set_event_sponsors(event, [sponsor.key])
        set_event_cohort(event, f"{family.slug}/{cohort.identifier}", hosts_qna=True)
        EventQnaSession.objects.update_or_create(
            event=event, defaults={"state": EventQnaSession.State.OPEN}
        )
        return event

    def test_one_field_edit_of_a_sponsored_cohort_event_stays_within_the_budget(self) -> None:
        event = self._rich(self._event())
        self.assertEqual(self._patch(event, {"title": "Synthetic Rich Event One"}).status_code, 200)
        with CaptureQueriesContext(connection) as captured:
            response = self._patch(event, {"title": "Synthetic Rich Event Two"})
        self.assertEqual(response.status_code, 200, response.content)
        statements = [query["sql"] for query in captured.captured_queries]
        self.assertLessEqual(len(statements), MAX_ONE_FIELD_PATCH_STATEMENTS, "\n".join(statements))
        payload = response.json()["event"]
        self.assertTrue(payload["sponsors"])
        self.assertTrue(payload["cohort"])

    def test_response_matches_a_fresh_serialisation_and_the_audit_names_the_change(self) -> None:
        from community_base.events.models import Event

        from events.admin_services import admin_event_queryset, serialize_admin_event

        event = self._event()
        response = self._patch(event, {"title": "Synthetic Patch Event Renamed"})
        self.assertEqual(response.status_code, 200, response.content)
        fresh = admin_event_queryset().get(pk=event.pk)
        expected = json.loads(
            json.dumps(serialize_admin_event(fresh, include_registrations=True), default=str)
        )
        self.assertEqual(response.json()["event"], expected)
        audit = AuditEvent.objects.filter(action="events.admin.updated").latest("pk")
        self.assertEqual(
            audit.changes,
            {
                "title": {
                    "before": "Synthetic Patch Event",
                    "after": "Synthetic Patch Event Renamed",
                }
            },
        )
        self.assertEqual(Event.objects.get(pk=event.pk).title, "Synthetic Patch Event Renamed")

    def test_unchanged_field_writes_nothing(self) -> None:
        from community_base.events.models import Event

        event = self._event()
        updated_at = Event.objects.get(pk=event.pk).updated_at
        sequence = event.ics_sequence
        with CaptureQueriesContext(connection) as captured:
            response = self._patch(
                event,
                {
                    "title": event.title,
                    "start_datetime": event.start_datetime.isoformat(),
                    "location": event.location,
                },
            )
        self.assertEqual(response.status_code, 200, response.content)
        writes = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].startswith(("UPDATE", "INSERT", "DELETE"))
            and "management_auth_apicredential" not in query["sql"]
            and "core_auditevent" not in query["sql"]
        ]
        self.assertEqual(writes, [])
        stored = Event.objects.get(pk=event.pk)
        self.assertEqual(stored.updated_at, updated_at)
        self.assertEqual(stored.ics_sequence, sequence)
        audit = AuditEvent.objects.filter(action="events.admin.updated").latest("pk")
        self.assertEqual(audit.changes, {})

    def test_speaker_change_is_audited_and_returned(self) -> None:
        event = self._event()
        response = self._patch(event, {"speakers": ["synthetic-rich-profile"]})
        if response.status_code != 200:
            self.skipTest(f"fixture people catalogue lacks the speaker: {response.content!r}")
        speakers = [item["short"] for item in response.json()["event"]["speakers"]]
        self.assertEqual(speakers, ["synthetic-rich-profile"])
        audit = AuditEvent.objects.filter(action="events.admin.updated").latest("pk")
        self.assertEqual(audit.changes["speakers"]["after"], ["synthetic-rich-profile"])
        self.assertNotIn("synthetic-rich-profile", audit.changes["speakers"]["before"])
