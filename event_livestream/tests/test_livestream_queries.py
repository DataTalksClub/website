"""Query budget for the operator livestream read.

``GET /api/v1/admin/events/<event_id>/livestream`` used to resolve the event
and then read its automation row in two statements, and even after joining from
``EventLivestream`` still fell back to a second statement when no row existed
(most events).  Resolving ``Event`` with ``select_related("livestream")`` handles
configured rows, missing rows, and 404s in a single read-router statement.
"""

from __future__ import annotations

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.studio_roles import set_single_studio_role, synchronize_studio_roles
from event_livestream.models import EventLivestream
from events.tests.cohort_fixtures import make_event
from management_auth.constants import DEFAULT_CREDENTIAL_LIFETIME, DIGEST_ALGORITHM, DIGEST_VERSION
from management_auth.models import APICredential, APIPrincipal
from management_auth.rate_counters import clear_all as clear_management_rate_counters
from management_auth.services import create_principal
from management_auth.tokens import encode_secret, generate_token


class LivestreamReadBudgetTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        operator = get_user_model().objects.create_user(
            username="livestream-budget-op",
            email="livestream-budget-op@dtcdev.click",
            password="pw",
        )
        set_single_studio_role(operator, "event_operator")
        principal = create_principal(
            kind=APIPrincipal.Kind.HUMAN,
            name="livestream-budget-op",
            identity_snapshot="livestream-budget-op",
            user=operator,
            created_by=operator,
        )
        group = operator.groups.first()
        assert group is not None
        principal.permissions.set(group.permissions.all())
        generated = generate_token()
        APICredential.objects.create(
            principal=principal,
            name="livestream-budget-token",
            prefix=generated.prefix,
            digest_algorithm=DIGEST_ALGORITHM,
            digest_version=DIGEST_VERSION,
            secret_digest=encode_secret(generated.secret),
            scopes=["events.livestream.read"],
            expires_at=timezone.now() + DEFAULT_CREDENTIAL_LIFETIME,
            created_by=operator,
        )
        self.auth = {"Authorization": f"Bearer {generated.raw}"}
        self.event = make_event("Budget Livestream Event", days=3)
        self.url = f"/api/v1/admin/events/{self.event.content_id}/livestream"

    def measured_get(self) -> tuple[int, dict]:
        clear_management_rate_counters()
        self.client.get(self.url, headers=self.auth)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url, headers=self.auth)
        self.assertEqual(response.status_code, 200, response.content)
        body: dict = response.json()
        return len(queries), body

    def test_configured_row_is_one_service_statement(self) -> None:
        EventLivestream.objects.create(event=self.event, mode=EventLivestream.Mode.OFF)

        statements, body = self.measured_get()

        # Four auth reads plus the single joined row read.
        self.assertLessEqual(statements, 5)
        self.assertEqual(body["livestream"]["mode"], "off")
        self.assertEqual(body["livestream"]["event_id"], str(self.event.content_id))

    def test_missing_row_is_one_service_statement(self) -> None:
        statements, body = self.measured_get()

        # Four auth reads plus the single LEFT OUTER JOIN read.
        self.assertLessEqual(statements, 5)
        self.assertEqual(body["livestream"]["mode"], "off")
        self.assertEqual(body["livestream"]["event_id"], str(self.event.content_id))

    def test_unknown_event_is_not_found_in_one_service_statement(self) -> None:
        url = "/api/v1/admin/events/00000000-0000-0000-0000-000000000000/livestream"
        clear_management_rate_counters()
        self.client.get(url, headers=self.auth)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, headers=self.auth)
        self.assertEqual(response.status_code, 404)
        # Four auth reads plus the single LEFT OUTER JOIN read.
        self.assertLessEqual(len(queries), 5)


class LivestreamReconcileIdleBudgetTests(TestCase):
    """Pin zero primary writes on idle per-minute livestream reconcile ticks."""

    def test_waiting_row_before_prepare_window_does_no_writes_or_locks(self) -> None:
        from event_livestream.services import advance, reconcile_due

        event = make_event("Future Livestream Event", days=5)
        row = EventLivestream.objects.create(
            event=event,
            mode=EventLivestream.Mode.AUTO,
            state=EventLivestream.State.WAITING,
        )

        with CaptureQueriesContext(connection) as queries:
            advanced = reconcile_due()

        self.assertEqual(advanced, 0)
        self.assertEqual(len(queries), 1, [q["sql"] for q in queries])
        self.assertNotIn("UPDATE", queries[0]["sql"].upper())
        self.assertNotIn("FOR UPDATE", queries[0]["sql"].upper())

        # Direct advance() on an unchanged waiting row also performs zero writes.
        with CaptureQueriesContext(connection) as advance_queries:
            advance(row, timezone.now())
        self.assertEqual(len(advance_queries), 0, [q["sql"] for q in advance_queries])

    def test_precheck_db_routes_to_replica_after_job_ingress_write(self) -> None:
        from unittest.mock import patch

        from django.conf import settings
        from django.db import connections

        from core.db_router import _wrote_in_request
        from event_livestream.services import _precheck_db

        token = _wrote_in_request.set(True)
        try:
            with (
                patch.dict(settings.DATABASES, {"replica": settings.DATABASES["default"]}),
                patch.object(connections["default"], "in_atomic_block", False),
            ):
                self.assertEqual(_precheck_db(), "replica")
        finally:
            _wrote_in_request.reset(token)
