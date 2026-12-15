"""The DataOps livestream credential reaches only the livestream API."""

from __future__ import annotations

import io
import json

from django.core.management import call_command
from django.test import Client, TestCase

from accounts.studio_roles import synchronize_studio_roles
from events.tests.cohort_fixtures import make_event
from management_auth.models import APICredential, APIPrincipal


class DataOpsLivestreamCredentialTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()
        self.event = make_event("Synthetic credential event")
        self.url = f"/api/v1/admin/events/{self.event.content_id}/livestream"

    def _issue(self, *args: str) -> tuple[str, str]:
        out, err = io.StringIO(), io.StringIO()
        call_command("livestream_dataops_credential", *args, stdout=out, stderr=err)
        return out.getvalue(), err.getvalue()

    def test_token_is_printed_once_and_scoped_to_livestream_only(self) -> None:
        token, meta = self._issue()
        self.assertNotIn("\n", token)
        self.assertNotIn(token, meta)
        headers = {"Authorization": f"Bearer {token}"}
        client = Client()
        self.assertEqual(client.get(self.url, headers=headers).status_code, 200)
        response = client.put(
            self.url,
            data=json.dumps({"mode": "manual", "source_ref": "dataops:card:abc"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(client.get("/api/v1/admin/events", headers=headers).status_code, 403)
        # The same scoped credential reaches the isolated rehearsal API.
        import datetime

        start = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=2)).isoformat()
        created = client.post(
            "/api/v1/admin/livestream-rehearsals",
            data=json.dumps(
                {
                    "idempotency_key": "dataops-credential-check",
                    "scheduled_start": start,
                    "title": "Synthetic credential rehearsal test",
                }
            ),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(created.status_code, 200, created.content)
        rehearsal_id = created.json()["rehearsal"]["id"]
        self.assertEqual(
            client.get(
                f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}", headers=headers
            ).status_code,
            200,
        )
        # The same credential also reaches the supported local-only cleanup.
        cleaned = client.post(
            f"/api/v1/admin/livestream-rehearsals/{rehearsal_id}/cleanup",
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(cleaned.status_code, 200, cleaned.content)
        self.assertTrue(cleaned.json()["deleted"])
        credential = APICredential.objects.get()
        self.assertEqual(
            sorted(credential.scopes),
            [
                "events.livestream.read",
                "events.livestream.rehearsals.cleanup",
                "events.livestream.rehearsals.create",
                "events.livestream.rehearsals.finish",
                "events.livestream.rehearsals.read",
                "events.livestream.retry",
                "events.livestream.write",
            ],
        )
        self.assertEqual(credential.principal.kind, APIPrincipal.Kind.SERVICE)

    def test_rotation_reuses_the_principal_and_revokes_the_old_token(self) -> None:
        old, _ = self._issue()
        new, _ = self._issue("--revoke-previous")
        self.assertEqual(APIPrincipal.objects.filter(kind="service").count(), 1)
        client = Client()
        self.assertEqual(
            client.get(self.url, headers={"Authorization": f"Bearer {old}"}).status_code, 401
        )
        self.assertEqual(
            client.get(self.url, headers={"Authorization": f"Bearer {new}"}).status_code, 200
        )
