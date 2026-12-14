"""Query and cache budgets for the operator event admin reads.

``GET /api/v1/admin/events`` used to fan out per event (intake cc786590:
810 statements for 200 rows); the Q&A resolution additionally pinned every
list to the primary through ``using="default"``.  These tests pin the fixed
statement count, the ``EXISTS``-folded sponsor directory check, the standalone
fast-paths (0 sponsor / 0 Q&A queries when unneeded), and the read-router path.
"""

from __future__ import annotations

from unittest.mock import patch

from community_base.events.models import Event, EventHost, Host
from django.contrib.auth import get_user_model
from django.db import connection, router
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from content import catalogue
from content.models import SyncedDocument
from core.models import Sponsor
from event_qna.models import EventQnaSession
from event_registrants.models import EventOperatorConfig
from events import admin_services
from events import queries as event_queries
from events.queries import admin_qna_links
from events.sponsors import set_event_sponsors
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_counters import clear_all as clear_management_rate_counters
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token
from test_support.course_catalog import make_cohort, make_family


def _operator_headers(username: str, scopes: list[str]) -> dict[str, str]:
    operator = get_user_model().objects.create_user(
        username=username, email=f"{username}@dtcdev.click", password="pw"
    )
    set_single_studio_role(operator, "event_operator")
    principal = create_principal(
        kind=APIPrincipal.Kind.HUMAN,
        name=username,
        identity_snapshot=username,
        user=operator,
        created_by=operator,
    )
    group = operator.groups.first()
    assert group is not None
    principal.permissions.set(group.permissions.all())
    generated = generate_token()
    APICredential.objects.create(
        principal=principal,
        name="budget-token",
        prefix=generated.prefix,
        digest_algorithm=DIGEST_ALGORITHM,
        digest_version=DIGEST_VERSION,
        secret_digest=encode_secret(generated.secret),
        scopes=scopes,
        expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
        created_by=operator,
    )
    return {"Authorization": f"Bearer {generated.raw}"}


def make_rich_event(family, cohort, sponsor, index: int):
    from events.cohorts import set_event_cohort

    event = make_event(f"Rich Budget Event {index}", days=3 + index)
    EventOperatorConfig.objects.get_or_create(event=event)
    set_event_sponsors(event, [sponsor.key])
    set_event_cohort(event, f"{family.slug}/{cohort.identifier}", hosts_qna=index == 1)
    EventQnaSession.objects.update_or_create(
        event=event, defaults={"state": EventQnaSession.State.OPEN}
    )
    return event


class AdminEventListBudgetTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.auth = _operator_headers(
            "event-budget-op", ["events.manage.list", "events.manage.detail"]
        )
        Event.objects.all().delete()
        family = make_family("budget-family", "Family")
        cohort = make_cohort(family, 2027)
        sponsor = Sponsor.objects.create(
            key="budget-acme",
            name="Acme",
            url="https://acme.test",
            lifecycle=Sponsor.Lifecycle.ACTIVE,
            source="studio",
        )
        self.family, self.cohort, self.sponsor = family, cohort, sponsor

    def rich(self, count: int) -> None:
        for index in range(count):
            make_rich_event(self.family, self.cohort, self.sponsor, index)

    def measured_list(self, **params) -> tuple[int, dict]:
        clear_management_rate_counters()
        # Warm the credential stamp, the settings cache and the verified
        # marker so the measurement is the steady state.
        self.client.get("/api/v1/admin/events", params, headers=self.auth)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/v1/admin/events", params, headers=self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        return len(queries), response.json()

    def test_rich_list_stays_eight_statements(self) -> None:
        self.rich(3)

        statements, body = self.measured_list(limit=200)

        self.assertEqual(len(body["items"]), 3)
        # 1 primary auth SELECT + 1 single-query standby CTE/JSON list read
        # (speakers, sponsors + directory EXISTS, and Q&A candidates folded in).
        self.assertLessEqual(statements, 2)

    def test_rich_list_matches_admin_service_and_uses_one_redis_eval(self) -> None:
        from management_api.tests.test_auth_speed_budgets import stub_management_redis

        self.rich(3)
        expected = admin_services.list_events({"limit": "200"})
        with stub_management_redis() as redis_client:
            self.assertEqual(
                self.client.get(
                    "/api/v1/admin/events", {"limit": 200}, headers=self.auth
                ).status_code,
                200,
            )
            redis_client.reset_commands()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(
                    "/api/v1/admin/events", {"limit": 200}, headers=self.auth
                )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), expected)
        self.assertLessEqual(len(queries), 2, [q["sql"] for q in queries])
        self.assertEqual(redis_client.commands, ["EVAL"])

    def test_livestream_read_stays_two_statements_and_one_redis_eval(self) -> None:
        from management_api.tests.test_auth_speed_budgets import stub_management_redis

        event = make_event("Livestream Combined Budget Event", days=4)
        url = f"/api/v1/admin/events/{event.content_id}/livestream"
        auth = _operator_headers("livestream-combined-op", ["events.livestream.read"])
        with stub_management_redis() as redis_client:
            self.assertEqual(self.client.get(url, headers=auth).status_code, 200)
            redis_client.reset_commands()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(url, headers=auth)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["livestream"]["event_id"], str(event.content_id))
        # 1 primary auth SELECT + 1 standby LEFT OUTER JOIN read.
        self.assertLessEqual(len(queries), 2, [q["sql"] for q in queries])
        self.assertEqual(redis_client.commands, ["EVAL"])

    def test_standalone_unsponsored_list_stays_six_statements(self) -> None:
        for index in range(3):
            event = make_event(f"Standalone Budget Event {index}", days=3 + index)
            EventOperatorConfig.objects.get_or_create(event=event)
            EventQnaSession.objects.update_or_create(
                event=event, defaults={"state": EventQnaSession.State.OPEN}
            )

        clear_management_rate_counters()
        self.client.get("/api/v1/admin/events", {"limit": 200}, headers=self.auth)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/v1/admin/events", {"limit": 200}, headers=self.auth)

        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(len(body["items"]), 3)
        self.assertTrue(all(item["qna_url"] for item in body["items"]))
        # Four auth reads plus two service reads (events with qna_session +
        # _has_sponsors, speaker links); skips both sponsor and Q&A queries.
        self.assertLessEqual(len(queries), 6)
        self.assertFalse(
            any(
                "event_qna_eventqnasession" in q["sql"]
                and "FROM" in q["sql"]
                and 'FROM "event_qna_eventqnasession"' in q["sql"]
                for q in queries.captured_queries
            )
        )

    def test_filtered_list_resolves_current_speaker_paths_in_the_page_query(self) -> None:
        event = make_event("Filtered Speaker Path Budget")
        profile = (
            SyncedDocument.objects.filter(
                source__slug=catalogue.PEOPLE_SOURCE_SLUG,
                source__is_enabled=True,
                content_kind=catalogue.PEOPLE_KIND,
                is_published=True,
            )
            .exclude(slug="")
            .first()
        )
        assert profile is not None
        speaker = event.event_host_links.exclude(role="host").get().host
        speaker.external_ref = profile.slug
        speaker.save(update_fields=["external_ref"])
        guest = Host.objects.create(
            name="Unlisted Guest",
            slug="unlisted-guest",
            external_ref="unlisted-guest",
            kind="speaker",
        )
        EventHost.objects.create(event=event, host=guest, position=1, role="speaker")

        url = "/api/v1/admin/events"
        params = {"public_id": event.public_id, "limit": 200}
        self.assertEqual(self.client.get(url, params, headers=self.auth).status_code, 200)

        with (
            patch.object(
                admin_services,
                "person_paths_by_slug",
                side_effect=AssertionError("Event list must not resolve the people catalogue"),
            ) as paths,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.get(url, params, headers=self.auth)

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["total_count"], body["limit"], body["has_more"]), (1, 200, False))
        self.assertEqual(
            [speaker["public_path"] for speaker in body["items"][0]["speakers"]],
            [profile.public_path, ""],
        )
        paths.assert_not_called()
        profile_reads = [
            query["sql"] for query in queries if "content_synceddocument" in query["sql"]
        ]
        self.assertEqual(len(profile_reads), 1)
        self.assertIn("WITH page AS", profile_reads[0])
        self.assertTrue(profile_reads[0].endswith("LIMIT 1"))
        self.assertLessEqual(len(queries), 6)

        # A publish-state change becomes visible with the event row, even when
        # made without model save signals or a catalogue invalidation.
        SyncedDocument.objects.filter(pk=profile.pk).update(is_published=False)
        response = self.client.get(url, params, headers=self.auth)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [speaker["public_path"] for speaker in response.json()["items"][0]["speakers"]],
            ["", ""],
        )

    def test_detail_uses_fixed_statement_budget(self) -> None:
        event = make_event("Standalone Detail Budget Event", days=4)
        EventOperatorConfig.objects.get_or_create(event=event)
        EventQnaSession.objects.update_or_create(
            event=event, defaults={"state": EventQnaSession.State.OPEN}
        )

        clear_management_rate_counters()
        url = f"/api/v1/admin/events/{event.content_id}"
        self.client.get(url, headers=self.auth)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, headers=self.auth)

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["event"]["qna_url"])
        # Four auth reads plus four service reads (event, speakers, sponsors,
        # registration counts aggregate); standalone Q&A rides on select_related.
        self.assertLessEqual(len(queries), 8)

    def test_statement_count_does_not_grow_with_the_number_of_events(self) -> None:
        self.rich(1)
        one, _ = self.measured_list(limit=200)
        self.rich(2)
        three, _ = self.measured_list(limit=200)
        self.assertEqual(three, one)

    def test_qna_batch_reads_through_the_read_router(self) -> None:
        self.rich(2)
        events = list(Event.objects.order_by("pk")[:2])
        seen: dict[str, object] = {}

        real = event_queries.resolve_qna_rooms

        def spy(items, *, using):
            seen["using"] = using
            return real(items, using=using)

        with patch.object(event_queries, "resolve_qna_rooms", spy):
            links = admin_qna_links(events)
        self.assertEqual(seen["using"], router.db_for_read(Event))
        self.assertEqual(set(links), {event.pk for event in events})
