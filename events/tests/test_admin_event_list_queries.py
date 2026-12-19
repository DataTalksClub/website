"""Event admin list and detail cost (intake cc786590, AC3).

``GET /api/v1/admin/events`` used to serialise every row with its own
operator-config, speaker, sponsor and Q&A-room statements (810 statements for
an unfiltered list).  The statement count must not grow with the number of
events, the default page is 20 rows with a ``limit`` parameter, the event
routes accept a public id or slug, and the detail's five registration counts
come from one statement.
"""

from __future__ import annotations

from time import monotonic
from unittest.mock import patch

from community_base.events.models import Event
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from core import runtime_config
from core.models import Sponsor, SponsorPlacementAssignment
from core.sponsors import SPONSOR_PLACEMENT_PUBLIC_DIRECTORY
from event_qna.models import EventQnaSession
from event_registrants.models import EventOperatorConfig
from events.admin_services import DEFAULT_EVENT_LIST_LIMIT, serialize_admin_event
from events.cohorts import public_qna_link, set_event_cohort
from events.sponsors import set_event_sponsors
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_counters import clear_all as clear_management_rate_counters
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.course_catalog import make_cohort, make_family

LIST = "/api/v1/admin/events"


class EventAdminListQueryTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        operator = get_user_model().objects.create_user(
            username="event-list-op", email="event-list-op@dtcdev.click", password="pw"
        )
        set_single_studio_role(operator, "event_operator")
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="Event List Operator",
            identity_snapshot="event-list-op",
            user=operator,
            created_by=operator,
        )
        group = operator.groups.first()
        assert group is not None
        principal.permissions.set(group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="event-list-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=["events.manage.list", "events.manage.detail", "events.manage.speakers.list"],
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=operator,
        )
        self.auth_headers = {"Authorization": f"Bearer {generated.raw}"}
        # Start from no events: the test database carries seeded ones.
        Event.objects.all().delete()

    def make_rich_events(self, count: int, *, start: int = 0) -> list:
        family = make_family(f"family-{start}", "Family")
        cohort = make_cohort(family, 2027 + start)
        sponsor = Sponsor.objects.create(
            key=f"acme-{start}",
            name="Acme",
            url="https://acme.test",
            lifecycle=Sponsor.Lifecycle.ACTIVE,
            source="studio",
        )
        SponsorPlacementAssignment.objects.create(
            sponsor=sponsor,
            placement_key=SPONSOR_PLACEMENT_PUBLIC_DIRECTORY,
            position=start + 1,
            enabled=True,
        )
        events = []
        for index in range(start, start + count):
            event = make_event(f"Rich Event {index}", days=3 + index)
            EventOperatorConfig.objects.get_or_create(event=event)
            set_event_sponsors(event, [sponsor.key])
            set_event_cohort(event, f"{family.slug}/{cohort.identifier}", hosts_qna=index == 1)
            EventQnaSession.objects.update_or_create(
                event=event, defaults={"state": EventQnaSession.State.OPEN}
            )
            events.append(event)
        return events

    def list_statements(self, **params) -> tuple[int, dict]:
        clear_management_rate_counters()
        # Compare warm requests at both list sizes. Keep the canonical-origin
        # settings stamp from expiring between the warm-up and the measured GET.
        with patch.object(runtime_config, "_monotonic", return_value=monotonic()):
            warmup = self.client.get(LIST, params, headers=self.auth_headers)
            self.assertEqual(warmup.status_code, 200, warmup.content)
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(LIST, params, headers=self.auth_headers)
        self.assertEqual(response.status_code, 200, response.content)
        return len(queries), response.json()

    def test_statement_count_does_not_grow_with_the_number_of_events(self) -> None:
        self.make_rich_events(1)
        one, body = self.list_statements(limit=200)
        self.assertEqual(len(body["items"]), 1)
        self.make_rich_events(49, start=1)
        fifty, body = self.list_statements(limit=200)
        self.assertEqual(len(body["items"]), 50)
        self.assertEqual(fifty, one)
        self.assertLessEqual(fifty, 8)

    def test_list_rows_match_the_single_event_serialisation(self) -> None:
        events = self.make_rich_events(3)
        _, body = self.list_statements()
        by_id = {item["id"]: item for item in body["items"]}
        for event in events:
            event.refresh_from_db()
            expected = serialize_admin_event(event)
            self.assertEqual(by_id[str(event.content_id)], expected)
            self.assertEqual(
                bool(expected["qna_url"]), public_qna_link(event) is not None, event.title
            )
        self.assertTrue(any(item["qna_shared"] for item in body["items"]))
        self.assertTrue(all(item["sponsors"] for item in body["items"]))
        self.assertTrue(all(item["speakers"] for item in body["items"]))

    def test_default_page_is_twenty_rows_with_a_limit_parameter(self) -> None:
        for index in range(DEFAULT_EVENT_LIST_LIMIT + 2):
            make_event(f"Plain Event {index}", days=2 + index)
        _, body = self.list_statements()
        self.assertEqual(len(body["items"]), DEFAULT_EVENT_LIST_LIMIT)
        self.assertEqual(body["limit"], DEFAULT_EVENT_LIST_LIMIT)
        self.assertTrue(body["has_more"])
        _, body = self.list_statements(limit=5, upcoming="true")
        self.assertEqual(len(body["items"]), 5)
        starts = [item["start_datetime"] for item in body["items"]]
        self.assertEqual(starts, sorted(starts))
        _, body = self.list_statements(limit=200)
        self.assertEqual(len(body["items"]), DEFAULT_EVENT_LIST_LIMIT + 2)
        self.assertFalse(body["has_more"])
        for bad in ("0", "201", "ten"):
            refused = self.client.get(LIST, {"limit": bad}, headers=self.auth_headers)
            self.assertEqual(refused.status_code, 400, bad)
            self.assertEqual(refused.json()["error"]["code"], "invalid_limit")

    def test_detail_accepts_uuid_public_id_or_slug(self) -> None:
        event = make_event("Addressable Event")
        for ref in (str(event.content_id), str(event.public_id), event.slug):
            response = Client().get(f"{LIST}/{ref}", headers=self.auth_headers)
            self.assertEqual(response.status_code, 200, ref)
            self.assertEqual(response.json()["event"]["id"], str(event.content_id))
        missing = self.client.get(f"{LIST}/no-such-event", headers=self.auth_headers)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.json()["error"]["code"], "event_not_found")

    def test_speaker_and_identity_routes_still_resolve_before_event_refs(self) -> None:
        speakers = self.client.get(f"{LIST}/speakers", headers=self.auth_headers)
        self.assertEqual(speakers.status_code, 200, speakers.content)
        self.assertIn("items", speakers.json())
        identities = self.client.get(f"{LIST}/identities", headers=self.auth_headers)
        self.assertNotEqual(identities.json().get("error", {}).get("code"), "event_not_found")

    def test_detail_registration_counts_come_from_one_statement(self) -> None:
        event = make_event("Counted Event")
        self.client.get(f"{LIST}/{event.public_id}", headers=self.auth_headers)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"{LIST}/{event.public_id}", headers=self.auth_headers)
        self.assertEqual(response.status_code, 200)
        counts = response.json()["event"]["registration_counts"]
        self.assertEqual(
            set(counts), {"total", "confirmed", "attended", "cancelled", "pending_verification"}
        )
        registration_reads = [
            q["sql"]
            for q in queries.captured_queries
            if "events_eventregistration" in q["sql"] and "COUNT" in q["sql"].upper()
        ]
        self.assertEqual(len(registration_reads), 1, registration_reads)
