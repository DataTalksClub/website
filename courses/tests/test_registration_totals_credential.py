"""The bots-management registration-totals credential reaches the totals APIs and health."""

from __future__ import annotations

import io
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import Client, TestCase

from accounts.studio_roles import synchronize_studio_roles
from management_auth.models import APICredential, APIPrincipal


class RegistrationTotalsCredentialTests(TestCase):
    def setUp(self) -> None:
        synchronize_studio_roles()

    def test_token_is_scoped_to_totals_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            token_file = str(Path(tmp) / "token")
            out, err = io.StringIO(), io.StringIO()
            call_command(
                "registration_totals_dataops_credential",
                "--token-file",
                token_file,
                stdout=out,
                stderr=err,
            )
            token = Path(token_file).read_text(encoding="utf-8")
            meta = err.getvalue()
            self.assertNotIn("\n", token)
            self.assertNotIn(token, meta)
            headers = {"Authorization": f"Bearer {token}"}
            client = Client()
            self.assertEqual(
                client.get(
                    "/api/v1/admin/courses/registrations/totals", headers=headers
                ).status_code,
                200,
            )
            self.assertEqual(
                client.get(
                    "/api/v1/admin/events/registrations/totals", headers=headers
                ).status_code,
                200,
            )
            self.assertEqual(client.get("/api/v1/admin/events", headers=headers).status_code, 403)
            self.assertEqual(client.get("/api/v1/admin/health", headers=headers).status_code, 200)
            credential = APICredential.objects.get()
            self.assertEqual(
                sorted(credential.scopes),
                [
                    "courses.registrations.totals",
                    "events.registrations.totals",
                    "studio.home.read",
                ],
            )
            self.assertEqual(credential.principal.kind, APIPrincipal.Kind.SERVICE)
            self.assertEqual(
                credential.principal.identity_snapshot,
                "service:bots-management-registration-totals",
            )

    def test_rotation_reuses_the_principal_and_revokes_the_old_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            first = str(Path(tmp) / "first")
            second = str(Path(tmp) / "second")
            out, err = io.StringIO(), io.StringIO()
            call_command(
                "registration_totals_dataops_credential",
                "--token-file",
                first,
                stdout=out,
                stderr=err,
            )
            old = Path(first).read_text(encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            call_command(
                "registration_totals_dataops_credential",
                "--token-file",
                second,
                "--revoke-previous",
                stdout=out,
                stderr=err,
            )
            new = Path(second).read_text(encoding="utf-8")
            self.assertEqual(APIPrincipal.objects.filter(kind="service").count(), 1)
            client = Client()
            self.assertEqual(
                client.get(
                    "/api/v1/admin/courses/registrations/totals",
                    headers={"Authorization": f"Bearer {old}"},
                ).status_code,
                401,
            )
            self.assertEqual(
                client.get(
                    "/api/v1/admin/courses/registrations/totals",
                    headers={"Authorization": f"Bearer {new}"},
                ).status_code,
                200,
            )
